"""图文配图优先级与 AI 自有配图、去 logo：失败关闭，不改授权标记，不放宽既有断言。"""
from __future__ import annotations

import io
from pathlib import Path

import pytest
from PIL import Image

from content_quality.license_policy import structured_publish_candidate
from ttauto.media.ai_illustration import (
    AI_ILLUST_CAMERA_PHOTO,
    AI_ILLUST_LICENSE_REJECTED,
    AI_ILLUST_GENERATE_FAILED,
    AI_ILLUST_NEWS_SCENE_REFUSED,
    AI_ILLUST_NOT_CONFIGURED,
    AI_ILLUST_PORTRAIT_REFUSED,
    ARTICLE_CREDIT,
    ATTRIBUTION_TEXT,
    GenerationRaw,
    IllustrationService,
    NullImageGenerator,
    VISIBLE_LABEL,
    check_prompt_policy,
    visible_label_present,
)
from ttauto.media.article_art import (
    SOURCE_AI,
    SOURCE_DOUYIN,
    SOURCE_NONE,
    SOURCE_OTHER_OWNED,
    apply_article_art_priority,
)
from ttauto.media.logo_strip import (
    LOGO_STRIP_NOT_CONFIGURED,
    LogoStripService,
    FailClosedStripper,
    StripRaw,
    logo_cleared,
    needs_logo_clear,
)
from ttauto.media.registry import RIGHTS_LICENSED, RIGHTS_OWNED, RIGHTS_UNKNOWN
from ttauto.writer import ContentDraft


def _png(w=640, h=400, color=(80, 140, 200), exif=None) -> bytes:
    img = Image.new("RGB", (w, h), color)
    buf = io.BytesIO()
    if exif:
        img.save(buf, format="JPEG", exif=exif)
    else:
        img.save(buf, format="PNG")
    return buf.getvalue()


class FakeGen:
    def __init__(self, data=None, ok=True, model="test-fake-v1", code=""):
        self.calls = 0
        self._data = data if data is not None else _png()
        self._ok = ok
        self._model = model
        self._code = code

    def generate(self, prompt, *, context):
        self.calls += 1
        if not self._ok:
            return GenerationRaw(ok=False, code=self._code or AI_ILLUST_GENERATE_FAILED,
                                 reason="fake generate fail", prompt_used=prompt)
        return GenerationRaw(ok=True, data=self._data, model=self._model, prompt_used=prompt)


class FakeStripper:
    def __init__(self, ok=True):
        self.calls = 0
        self._ok = ok

    def strip(self, data, *, asset):
        self.calls += 1
        if not self._ok:
            return StripRaw(ok=False, code="LOGO_STRIP_FAILED", reason="fake strip fail")
        # 轻微改像素，产生新文件
        img = Image.open(io.BytesIO(data)).convert("RGB")
        pix = img.load()
        pix[0, 0] = (1, 2, 3)
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        return StripRaw(ok=True, data=buf.getvalue())


def _license_kw(**over):
    import json
    base = dict(
        rights_holder="测试权利人",
        license_type="exclusive",
        license_source="written_contract",
        license_valid_from="2026-01-01",
        license_valid_until="perpetual",
        license_territory="cn",
        allowed_uses=json.dumps(["editorial", "publish", "commercial", "adapt"]),
        attribution_required=1,
        attribution_text="测试署名",
        portrait_rights_status="none_applicable",
        license_evidence="测试授权说明，书面合同编号 TEST-001",
    )
    base.update(over)
    return base


# ---------- 政策 ----------
def test_policy_refuses_news_scene_demand():
    v = check_prompt_policy({"title": "请生成事发现场照片"}, title="请生成事发现场照片")
    assert v.ok is False
    assert v.code == AI_ILLUST_NEWS_SCENE_REFUSED


def test_policy_refuses_portrait_demand():
    v = check_prompt_policy({"title": "请画一张名人肖像照片"}, title="请画一张名人肖像照片")
    assert v.ok is False
    assert v.code == AI_ILLUST_PORTRAIT_REFUSED


def test_policy_allows_news_topic_as_illustration():
    """主题是新闻事件不拒绝，只允许示意图。"""
    v = check_prompt_policy({"title": "欧冠决赛回顾"}, title="欧冠决赛回顾")
    assert v.ok is True
    assert "非写实" in v.safe_prompt or "示意图" in v.safe_prompt
    assert "肖像" in v.safe_prompt or "面孔" in v.safe_prompt


# ---------- AI 配图登记 ----------
def test_null_generator_fail_closed(media_service):
    out = IllustrationService(NullImageGenerator()).ensure_for_topic(
        media_service, {"title": "周末家常菜", "trend_id": "t-null"},
    )
    assert out.ok is False
    assert out.code == AI_ILLUST_NOT_CONFIGURED
    assert out.asset_id == ""
    ready = media_service.readiness("t-null")
    assert ready.has_candidate is False


def test_generate_failure_fail_closed(media_service):
    out = IllustrationService(FakeGen(ok=False)).ensure_for_topic(
        media_service, {"title": "周末家常菜", "trend_id": "t-fail"},
    )
    assert out.ok is False
    assert out.code == AI_ILLUST_GENERATE_FAILED
    assert media_service.readiness("t-fail").has_candidate is False


def test_camera_exif_is_unqualified(media_service):
    # 带 Make/Model 的 JPEG 视为可能真实照片
    from PIL.ExifTags import TAGS
    img = Image.new("RGB", (640, 400), (10, 10, 10))
    # Pillow 需要 exif bytes；用 Image.Exif
    exif = img.getexif()
    # 271 = Make, 272 = Model
    exif[271] = "Canon"
    exif[272] = "EOS"
    buf = io.BytesIO()
    img.save(buf, format="JPEG", exif=exif)
    out = IllustrationService(FakeGen(data=buf.getvalue())).ensure_for_topic(
        media_service, {"title": "周末家常菜", "trend_id": "t-exif"},
    )
    assert out.ok is False
    assert out.code == AI_ILLUST_CAMERA_PHOTO
    assert media_service.readiness("t-exif").has_candidate is False


# D-051 配图项（D-045 方式反转，改名、注释、不删）：原名
# ``test_success_is_owned_with_provenance_and_visible_label`` 断言正文含「AI生成」且
# ai_label_applied 被设为 True；现署名只进图注，正文不改，ai_label_applied 不再由配图设置。
def test_success_is_owned_with_provenance_and_visible_label_credit_in_caption_d051(media_service):
    draft = ContentDraft(content_type="article", title="周末家常菜", body="介绍一道家常菜。")
    svc = IllustrationService(FakeGen())
    out = svc.ensure_for_topic(
        media_service, {"title": "周末家常菜", "trend_id": "t-ok"},
        draft=draft,
    )
    assert out.ok is True
    assert out.asset_id
    rec = out.record
    assert rec.rights_status == RIGHTS_OWNED
    assert rec.publish_candidate is True
    assert out.provenance.get("prompt")
    assert out.provenance.get("prompt_sha256")
    assert out.provenance.get("model") == "test-fake-v1"
    assert out.provenance.get("generated_at")
    assert out.provenance.get("visible_label") == VISIBLE_LABEL
    assert out.provenance.get("policy_version")
    data = Path(rec.local_path).read_bytes()
    assert visible_label_present(data) is True
    verdict = structured_publish_candidate(rec)
    assert verdict.ok is True, verdict.reasons
    assert rec.attribution_text == ATTRIBUTION_TEXT
    assert int(rec.attribution_required) == 1
    assert rec.license_type == "non_exclusive"
    # D-051：署名改放图注/授权台账，不得追加在正文标准末段之后；
    # 本夹具正文尚无标准末段，append_article_credit 失败关闭、不改正文、
    # 不再把 ai_label_applied 设为 True（保持闸门拦截）。
    assert draft.body == "介绍一道家常菜。"
    assert draft.extra.get("ai_illustration_caption") == ARTICLE_CREDIT
    assert draft.extra.get("ai_illustration_credited") is True
    assert draft.extra.get("ai_label_applied") is not True
    assert draft.extra.get("ai_illustration_credit_skipped")


def test_ai_does_not_change_unknown_rights(media_service):
    """自有配图不得把既有转载图的 unknown 改成 authorized。"""
    plat = media_service.register_platform_media(
        source_url="https://www.douyin.com/video/123",
        media_type="image",
        trend_id="t-mix",
        source_platform="douyin",
    )
    unknown_id = plat.record.asset_id
    assert plat.record.rights_status == RIGHTS_UNKNOWN
    out = IllustrationService(FakeGen()).ensure_for_topic(
        media_service, {"title": "周末家常菜", "trend_id": "t-mix"},
    )
    assert out.ok is True
    refreshed = media_service.registry.get(unknown_id)
    assert refreshed.rights_status == RIGHTS_UNKNOWN
    assert refreshed.publish_candidate is False
    ai = media_service.registry.get(out.asset_id)
    assert ai.rights_status == RIGHTS_OWNED
    assert ai.asset_id != unknown_id


# ---------- 去 logo ----------
def test_needs_logo_clear_for_douyin_only():
    class A:
        def __init__(self, platform="", url="", payload=None, rights="owned"):
            self.source_platform = platform
            self.source_url = url
            self.payload = payload or {}
            self.rights_status = rights
            self.rights_allowed = rights in ("owned", "licensed", "public_domain", "cc0")
            self.asset_id = "x"

    assert needs_logo_clear(A(platform="douyin")) is True
    assert needs_logo_clear(A(url="https://www.douyin.com/v/1")) is True
    assert needs_logo_clear(A(platform="ai_illustration")) is False
    assert needs_logo_clear(A(platform="")) is False


def test_unauthorized_douyin_not_stripped_rights_unchanged(media_service):
    plat = media_service.register_platform_media(
        source_url="https://www.douyin.com/video/999",
        media_type="image",
        trend_id="t-unauth",
        source_platform="douyin",
    )
    assert plat.record.rights_status == RIGHTS_UNKNOWN
    readiness = media_service.readiness("t-unauth")
    decision = apply_article_art_priority(
        media_service, {"title": "周末家常菜", "trend_id": "t-unauth"},
        readiness=readiness, requires_media=True, content_type="article",
        logo_service=LogoStripService(FakeStripper()),
        illustrator=None,
    )
    assert decision.source == SOURCE_NONE
    again = media_service.registry.get(plat.record.asset_id)
    assert again.rights_status == RIGHTS_UNKNOWN
    # 成功替身也不该被调用去把未授权图变成可发布
    # （evaluate 在未授权时直接排除）


def test_logo_fail_excludes_authorized_douyin(media_service):
    result = media_service.import_asset(
        source_url="https://www.douyin.com/video/lic",
        media_type="image",
        trend_id="t-lic-fail",
        rights_status=RIGHTS_LICENSED,
        source_platform="douyin",
        data=_png(),
        filename="d.png",
        content_type="image/png",
        **_license_kw(),
    )
    assert result.record.publish_candidate is True
    original_rights = result.record.rights_status
    readiness = media_service.readiness("t-lic-fail")
    decision = apply_article_art_priority(
        media_service, {"title": "周末家常菜", "trend_id": "t-lic-fail"},
        readiness=readiness, requires_media=True, content_type="article",
        logo_service=LogoStripService(FakeStripper(ok=False)),
        illustrator=None,
    )
    assert decision.source == SOURCE_NONE
    assert decision.publish_asset_ids == []
    again = media_service.registry.get(result.record.asset_id)
    assert again.rights_status == original_rights


def test_authorized_stripped_douyin_preferred_over_ai(media_service, tmp_path):
    import hashlib
    document = tmp_path / "synthetic-license.txt"
    document.write_text("Synthetic test permission: commercial adaptation", encoding="utf-8")
    result = media_service.import_asset(
        source_url="https://www.douyin.com/video/lic2",
        media_type="image",
        trend_id="t-lic-ok",
        rights_status=RIGHTS_LICENSED,
        source_platform="douyin",
        data=_png(color=(200, 80, 80)),
        filename="d2.png",
        content_type="image/png",
        **_license_kw(license_document_path=str(document),
                      license_document_sha256=hashlib.sha256(document.read_bytes()).hexdigest()),
    )
    assert result.record.publish_candidate is True
    original_id = result.record.asset_id
    original_rights = result.record.rights_status
    gen = FakeGen()
    stripper = FakeStripper(ok=True)
    readiness = media_service.readiness("t-lic-ok")
    decision = apply_article_art_priority(
        media_service, {"title": "周末家常菜", "trend_id": "t-lic-ok"},
        readiness=readiness, requires_media=True, content_type="article",
        logo_service=LogoStripService(stripper),
        illustrator=IllustrationService(gen),
    )
    assert decision.source == SOURCE_DOUYIN
    assert gen.calls == 0  # 合格抖音图优先，不调用 AI
    assert stripper.calls >= 1
    assert decision.publish_asset_ids
    assert original_id not in decision.publish_asset_ids  # 原图不发布
    again = media_service.registry.get(original_id)
    assert again.rights_status == original_rights  # 授权标记不变
    derived = media_service.registry.get(decision.publish_asset_ids[0])
    assert derived.rights_status == original_rights
    assert logo_cleared(derived) is True


def test_unknown_douyin_falls_back_to_ai_without_changing_rights(media_service):
    plat = media_service.register_platform_media(
        source_url="https://www.douyin.com/video/fb",
        media_type="image",
        trend_id="t-fb",
        source_platform="douyin",
    )
    unknown_id = plat.record.asset_id
    gen = FakeGen()
    readiness = media_service.readiness("t-fb")
    decision = apply_article_art_priority(
        media_service, {"title": "周末家常菜", "trend_id": "t-fb"},
        readiness=readiness, requires_media=True, content_type="article",
        logo_service=LogoStripService(FakeStripper()),
        illustrator=IllustrationService(gen),
    )
    assert decision.source == SOURCE_AI
    assert gen.calls == 1
    assert unknown_id not in decision.publish_asset_ids
    assert media_service.registry.get(unknown_id).rights_status == RIGHTS_UNKNOWN
    ai = media_service.registry.get(decision.publish_asset_ids[0])
    assert ai.rights_status == RIGHTS_OWNED
    assert structured_publish_candidate(ai).ok is True


def test_no_illustrator_keeps_prior_fail_closed(media_service):
    """不注入 illustrator 时行为与接入前一致：无合格候选即不放行。"""
    media_service.register_platform_media(
        source_url="https://www.douyin.com/video/old",
        media_type="image",
        trend_id="t-old",
        source_platform="douyin",
    )
    readiness = media_service.readiness("t-old")
    decision = apply_article_art_priority(
        media_service, {"title": "周末家常菜", "trend_id": "t-old"},
        readiness=readiness, requires_media=True, content_type="article",
        illustrator=None,
    )
    assert decision.source == SOURCE_NONE
    assert decision.publish_asset_ids == []
    assert readiness.has_candidate is False

# ---------- 结构化授权失败必须取消核验资格（不得残留为发布候选）----------
def test_license_rejected_disqualifies_and_is_not_reused(media_service, monkeypatch):
    """AI 图 import_asset 成功后若结构化授权失败，必须充分取消核验资格。

    失败关闭：记录不得再被 readiness() 收为候选，后续 apply_article_art_priority
    不得把它当成已授权素材（SOURCE_OTHER_OWNED）放行。授权标记 rights_status
    保持 owned，不得被改写。
    """
    from types import SimpleNamespace

    from content_quality import license_policy as lp

    from ttauto.media.ai_illustration import AI_ILLUST_LICENSE_REJECTED
    from ttauto.media.article_art import SOURCE_NONE, SOURCE_OTHER_OWNED

    real = lp.structured_publish_candidate

    def _reject(record):
        # 仍调用真实策略，再用失败结果覆盖 —— 不放宽策略本身
        _ = real(record)
        return SimpleNamespace(ok=False, reasons=["test: structured license rejected"])

    monkeypatch.setattr(lp, "structured_publish_candidate", _reject)

    trend = "t-lic-reject"
    topic = {"title": "周末家常菜", "trend_id": trend}
    out = IllustrationService(FakeGen()).ensure_for_topic(media_service, topic)
    assert out.ok is False
    assert out.code == AI_ILLUST_LICENSE_REJECTED
    assert out.record is not None
    rec = media_service.registry.get(out.record.asset_id)
    assert rec is not None
    # 不改授权标记
    assert rec.rights_status == RIGHTS_OWNED
    # 充分取消核验资格
    assert rec.verification_status not in ("VERIFIED", "DEFERRED")
    assert rec.publish_candidate is False
    ready = media_service.readiness(trend)
    assert ready.has_candidate is False
    cand_ids = [getattr(c, "asset_id", None) for c in (ready.candidates or [])]
    assert rec.asset_id not in cand_ids

    # 后续轮次：无新的 illustrator，残留不得被当已授权素材放行
    decision = apply_article_art_priority(
        media_service, topic,
        readiness=media_service.readiness(trend),
        requires_media=True, content_type="article",
        logo_service=LogoStripService(FailClosedStripper()),
        illustrator=None,
    )
    assert decision.source != SOURCE_OTHER_OWNED
    assert decision.source == SOURCE_NONE
    assert rec.asset_id not in list(getattr(decision, "publish_asset_ids", None) or [])
    # 再确认授权标记仍未被改
    again = media_service.registry.get(rec.asset_id)
    assert again.rights_status == RIGHTS_OWNED
    assert again.publish_candidate is False


def test_base_candidate_without_license_document_not_transformed_v2(media_service):
    result = media_service.import_asset(
        source_url="https://www.douyin.com/video/missing-doc",
        media_type="image", trend_id="missing-doc", rights_status=RIGHTS_LICENSED,
        source_platform="douyin", data=_png(), filename="missing.png",
        content_type="image/png", **_license_kw())
    assert result.record.publish_candidate is True
    stripper = FakeStripper()
    decision = apply_article_art_priority(
        media_service, {"trend_id": "missing-doc"},
        readiness=media_service.readiness("missing-doc"), requires_media=True,
        content_type="article", logo_service=LogoStripService(stripper))
    assert stripper.calls == 0
    assert decision.publish_asset_ids == []
    assert decision.readiness.has_candidate is False


def test_ai_reported_success_without_candidate_refused_v2(media_service):
    from types import SimpleNamespace

    class MissingAsset:
        def ensure_for_topic(self, *args, **kwargs):
            return SimpleNamespace(ok=True, asset_id="not-registered")

    decision = apply_article_art_priority(
        media_service, {"trend_id": "missing-ai"},
        readiness=media_service.readiness("missing-ai"), requires_media=True,
        content_type="article", illustrator=MissingAsset())
    assert decision.source == SOURCE_NONE
    assert decision.publish_asset_ids == []
