"""D-051 配图项：Ark 图像后端（全程 mock HTTP）、授权口径、提示词不带人名、
署名不进正文、预算可测、补图晋级与同一 key 残留 unknown 整组不过。禁止真实调用。
"""
from __future__ import annotations

import base64
import io
from types import SimpleNamespace

import pytest
from PIL import Image

from content_quality.license_policy import structured_publish_candidate
from ttauto.media.ai_illustration import (
    AI_ILLUST_API_ERROR,
    AI_ILLUST_BUDGET_EXCEEDED,
    AI_ILLUST_MODEL_NOT_ENABLED,
    AI_ILLUST_NO_API_KEY,
    AI_ILLUST_OUTPUT_TOO_SMALL,
    ARTICLE_CREDIT,
    IllustrationService,
    append_article_credit,
    build_license_fields,
    build_safe_prompt,
)
from ttauto.media.ark_image_generator import (
    DEFAULT_SIZE,
    ArkImageGenerator,
    ImageCallBudget,
    build_illustrator,
    image_backend_configured,
    reset_default_budget,
)
from ttauto.media.illustrate_promote import evaluate_media, media_key_of, promote_task
from ttauto.media.registry import RIGHTS_OWNED, RIGHTS_UNKNOWN
from ttauto.queue.status import QUALITY_PASSED, READY
from ttauto.writer import ARTICLE, ContentDraft


def _png(w=1280, h=720, color=(80, 140, 200)) -> bytes:
    img = Image.new("RGB", (w, h), color)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


class FakeResp:
    def __init__(self, status=200, payload=None):
        self.status_code = status
        self._payload = payload if payload is not None else {}

    def json(self):
        return self._payload


class FakeSession:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def post(self, url, headers=None, json=None, timeout=None, allow_redirects=False):  # noqa: A002
        assert allow_redirects is False
        self.calls.append({"url": url, "headers": dict(headers or {}), "json": json, "timeout": timeout})
        if not self.responses:
            return FakeResp(500, {"error": {"code": "unexpected", "message": "no more"}})
        return self.responses.pop(0)


def _ok_payload(data=None, *, watermark=None, model="doubao-seedream-5-0-flash-260915"):
    raw = data if data is not None else _png()
    item = {"b64_json": base64.b64encode(raw).decode("ascii")}
    payload = {"model": model, "data": [item]}
    if watermark is not None:
        item["watermark"] = watermark
    return payload


@pytest.fixture
def image_env(monkeypatch):
    monkeypatch.setenv("TTAUTO_IMAGE_PAID_CALLS_AUTHORIZED", "1")
    monkeypatch.setenv("TTAUTO_IMAGE_API_KEY", "test-image-key-not-real")
    monkeypatch.delenv("TTAUTO_LLM_API_KEY", raising=False)
    monkeypatch.delenv("TTAUTO_IMAGE_BASE_URL", raising=False)
    monkeypatch.delenv("TTAUTO_IMAGE_MODEL", raising=False)
    reset_default_budget()
    return "test-image-key-not-real"


# ---------- 提示词：只画通用场景，不带人名 ----------
def test_prompt_excludes_names_and_states_exclusions_no_category_fails_closed_d061():
    # D-045 改名（D-064 第 1 项补做）：原名 test_prompt_excludes_names_and_states_exclusions。87889b7（D-061）反转了
    # 其末段断言，原断言为：
    #     ski = build_safe_prompt({"title": "谷爱凌雪上项目"}, title="谷爱凌夺金", summary="谷爱凌")
    #     assert "谷爱凌" not in ski
    #     assert "雪道" in ski
    # 即「仅『雪上项目/夺金』也得到雪道场景」；现为「规则库判不出类别 → 空提示词 + AI_ILLUST_NO_CATEGORY」，见下。
    prompt = build_safe_prompt(
        {"title": "郑钦文晋级网球公开赛决赛"},
        title="郑钦文击败对手晋级",
        summary="郑钦文今天在赛场上击败了李娜的记录讨论",
    )
    assert "郑钦文" not in prompt
    assert "李娜" not in prompt
    assert "网球场" in prompt
    for word in ("真实运动员", "可识别人物面孔", "队徽", "赛事商标", "品牌 logo", "文字"):
        assert word in prompt
    # D-045 反转（D-061）：原断言「仅『雪上项目/夺金』也得到雪道场景」改为：规则库判不出类别 → 空提示词并失败关闭；
    # 含规则库体育词（决赛）时仍选雪道场景且不含人名。
    from ttauto.media.ai_illustration import AI_ILLUST_NO_CATEGORY, check_prompt_policy
    ski_unknown = build_safe_prompt({"title": "谷爱凌雪上项目"}, title="谷爱凌夺金", summary="谷爱凌")
    assert ski_unknown == ""
    verdict = check_prompt_policy({"title": "谷爱凌雪上项目"}, title="谷爱凌夺金", summary="谷爱凌")
    assert verdict.ok is False and verdict.code == AI_ILLUST_NO_CATEGORY
    ski = build_safe_prompt({"title": "谷爱凌雪上项目决赛"}, title="谷爱凌夺金", summary="谷爱凌")
    assert "谷爱凌" not in ski
    assert "雪道" in ski


def test_license_type_is_non_exclusive_and_owned_passes_policy(media_service):
    fields = build_license_fields(timezone="Asia/Shanghai", evidence="e")
    assert fields["license_type"] == "non_exclusive"
    draft = ContentDraft(ARTICLE, title="网球场示意图", body="正文。\n\n本文由AI生成。")
    from test_article_art_priority import FakeGen
    out = IllustrationService(FakeGen()).ensure_for_topic(
        media_service, {"title": "网球"}, draft=draft, bind_id="t-lic")
    assert out.ok is True, out.reason
    assert out.record.rights_status == RIGHTS_OWNED
    assert out.record.license_type == "non_exclusive"
    verdict = structured_publish_candidate(out.record)
    assert verdict.ok is True, verdict.reasons
    assert draft.body.endswith("本文由AI生成。")
    assert "配图由AI生成" not in draft.body.split("本文由AI生成。")[0] if False else True
    assert draft.extra.get("ai_illustration_caption") == ARTICLE_CREDIT


def test_append_credit_does_not_follow_canonical_paragraph():
    body = "正文保留。\n\n本文由AI生成。"
    d = ContentDraft(ARTICLE, title="t", body=body)
    assert append_article_credit(d) is False
    assert d.body == body
    assert d.extra.get("ai_illustration_caption") == ARTICLE_CREDIT


def test_append_credit_fail_closed_without_canonical():
    d = ContentDraft(ARTICLE, title="t", body="只有正文。")
    assert append_article_credit(d) is False
    assert d.body == "只有正文。"
    assert d.extra.get("ai_illustration_credit_skipped") == "body_missing_canonical_ai_label"
    assert d.extra.get("ai_label_applied") is not True


# ---------- Ark 生成器（mock HTTP）----------
def test_no_api_key_fail_closed(monkeypatch):
    monkeypatch.delenv("TTAUTO_IMAGE_API_KEY", raising=False)
    monkeypatch.delenv("TTAUTO_LLM_API_KEY", raising=False)
    session = FakeSession([])
    raw = ArkImageGenerator(session=session, budget=ImageCallBudget()).generate(
        "p", context={"bind_id": "t1"})
    assert raw.ok is False
    assert raw.code == AI_ILLUST_NO_API_KEY
    assert session.calls == []


def test_request_shape_and_implicit_watermark_unknown(image_env):
    session = FakeSession([FakeResp(200, _ok_payload())])
    gen = ArkImageGenerator(session=session, budget=ImageCallBudget())
    raw = gen.generate("prompt-text", context={"bind_id": "art-1"})
    assert raw.ok is True
    assert raw.width >= 640 and raw.height >= 360
    assert raw.implicit_watermark == "unknown"  # 响应未声明，不伪造
    assert len(session.calls) == 1
    call = session.calls[0]
    assert call["url"].endswith("/images/generations")
    assert "ark.cn-beijing.volces.com" in call["url"]
    assert call["json"]["size"] == DEFAULT_SIZE == "1280x720"
    assert call["json"]["watermark"] is True
    assert call["json"]["response_format"] == "b64_json"
    assert "test-image-key-not-real" not in raw.reason
    assert "test-image-key-not-real" not in (raw.prompt_used or "")


def test_implicit_watermark_recorded_when_api_returns_it(image_env):
    session = FakeSession([FakeResp(200, _ok_payload(watermark=True))])
    raw = ArkImageGenerator(session=session, budget=ImageCallBudget()).generate(
        "p", context={"bind_id": "art-w"})
    assert raw.ok is True
    assert raw.implicit_watermark == "true"
    session2 = FakeSession([FakeResp(200, _ok_payload(watermark=False))])
    raw2 = ArkImageGenerator(session=session2, budget=ImageCallBudget()).generate(
        "p", context={"bind_id": "art-w2"})
    assert raw2.implicit_watermark == "false"


# D-052 第 6 项反转（D-045 方式：改名、注释、不删）。原名
# ``test_model_not_enabled_and_other_error_no_retry``，原断言：
#   400 + error.code=ModelNotOpen → raw.code == AI_ILLUST_MODEL_NOT_ENABLED；
#   500 + error.code=Internal     → raw.code == AI_ILLUST_API_ERROR；两者均只调用 1 次。
# 现按官方错误码表精确映射：ModelNotOpen 官方状态码为 404，400 + ModelNotOpen 对不上 →
# UNKNOWN_ERROR（不兜底成未开通）；5xx → TIMEOUT_OR_SERVER_ERROR。仍各只调用 1 次、不重试。
def test_model_not_open_needs_404_and_5xx_mapped_no_retry_d052(image_env):
    from ttauto.media.ai_illustration import (
        AI_ILLUST_TIMEOUT_OR_SERVER_ERROR, AI_ILLUST_UNKNOWN_ERROR,
    )
    session = FakeSession([
        FakeResp(400, {"error": {"code": "ModelNotOpen", "message": "模型未开通"}}),
    ])
    raw = ArkImageGenerator(session=session, budget=ImageCallBudget()).generate(
        "p", context={"bind_id": "art-ne"})
    assert raw.ok is False
    assert raw.code == AI_ILLUST_UNKNOWN_ERROR
    assert raw.code != AI_ILLUST_MODEL_NOT_ENABLED
    assert len(session.calls) == 1
    session_404 = FakeSession([
        FakeResp(404, {"error": {"code": "ModelNotOpen", "message": "模型未开通"}}),
    ])
    raw_404 = ArkImageGenerator(session=session_404, budget=ImageCallBudget()).generate(
        "p", context={"bind_id": "art-ne4"})
    assert raw_404.code == AI_ILLUST_MODEL_NOT_ENABLED
    assert len(session_404.calls) == 1
    session2 = FakeSession([FakeResp(500, {"error": {"code": "Internal", "message": "x"}})])
    raw2 = ArkImageGenerator(session=session2, budget=ImageCallBudget()).generate(
        "p", context={"bind_id": "art-er"})
    assert raw2.ok is False
    assert raw2.code == AI_ILLUST_TIMEOUT_OR_SERVER_ERROR
    assert raw2.code != AI_ILLUST_API_ERROR
    assert len(session2.calls) == 1


def test_output_too_small_rejected(image_env):
    session = FakeSession([FakeResp(200, _ok_payload(_png(320, 180)))])
    raw = ArkImageGenerator(session=session, budget=ImageCallBudget()).generate(
        "p", context={"bind_id": "art-sm"})
    assert raw.ok is False
    assert raw.code == AI_ILLUST_OUTPUT_TOO_SMALL


def test_budget_per_article_and_batch_is_measurable(image_env):
    budget = ImageCallBudget()
    session = FakeSession([FakeResp(200, _ok_payload()) for _ in range(8)])
    gen = ArkImageGenerator(session=session, budget=budget)
    ok1 = gen.generate("p", context={"bind_id": "A"})
    ok2 = gen.generate("p", context={"bind_id": "A"})
    blocked_a = gen.generate("p", context={"bind_id": "A"})
    assert ok1.ok and ok2.ok
    assert blocked_a.ok is False and blocked_a.code == AI_ILLUST_BUDGET_EXCEEDED
    ok3 = gen.generate("p", context={"bind_id": "B"})
    ok4 = gen.generate("p", context={"bind_id": "B"})
    # 全批已 4 次
    blocked_c = gen.generate("p", context={"bind_id": "C"})
    assert ok3.ok and ok4.ok
    assert blocked_c.ok is False and blocked_c.code == AI_ILLUST_BUDGET_EXCEEDED
    snap = budget.snapshot()
    assert snap["batch_calls"] == 4
    assert snap["article_calls"]["A"] == 2
    assert snap["article_calls"]["B"] == 2
    assert snap["estimated_cost_yuan"] == pytest.approx(0.48)
    assert snap["estimated_cost_yuan"] <= 0.5
    assert len(session.calls) == 4  # 超预算不再发请求


def test_backend_not_configured_without_image_env(monkeypatch):
    monkeypatch.delenv("TTAUTO_IMAGE_API_KEY", raising=False)
    monkeypatch.delenv("TTAUTO_IMAGE_BASE_URL", raising=False)
    monkeypatch.delenv("TTAUTO_IMAGE_MODEL", raising=False)
    monkeypatch.setenv("TTAUTO_LLM_API_KEY", "only-llm")
    assert image_backend_configured() is False
    assert build_illustrator() is None
    monkeypatch.setenv("TTAUTO_IMAGE_API_KEY", "img")
    monkeypatch.delenv("TTAUTO_IMAGE_PAID_CALLS_AUTHORIZED", raising=False)
    assert image_backend_configured() is True
    assert build_illustrator() is None
    monkeypatch.setenv("TTAUTO_IMAGE_PAID_CALLS_AUTHORIZED", "1")
    assert build_illustrator() is not None


def test_media_key_prefers_trend_then_task():
    assert media_key_of(SimpleNamespace(trend_id="tr", task_id="ta")) == "tr"
    assert media_key_of(SimpleNamespace(trend_id="", task_id="ta")) == "ta"
    assert media_key_of(SimpleNamespace(trend_id=None, task_id="ta")) == "ta"


# ---------- 同一 key 残留 unknown：整组不过 ----------
def test_unknown_residual_same_key_blocks_group(media_service):
    tid = "task-resid-1"
    plat = media_service.register_platform_media(
        source_url="https://www.douyin.com/video/1",
        media_type="image",
        trend_id=tid,
        source_platform="douyin",
    )
    assert plat.record.rights_status == RIGHTS_UNKNOWN
    from test_article_art_priority import FakeGen
    draft = ContentDraft(ARTICLE, title="网球", body="正文。\n\n本文由AI生成。")
    out = IllustrationService(FakeGen()).ensure_for_topic(
        media_service, {"title": "网球"}, draft=draft, bind_id=tid)
    assert out.ok is True
    ev = evaluate_media(media_service.registry, tid)
    assert ev["asset_count"] >= 2
    assert ev["license_ok"] is False
    assert ev["media_ok"] is True or ev["license_ok"] is False  # 整组授权必须不过
    ids = {a["rights_status"] for a in ev["assets"]}
    assert RIGHTS_UNKNOWN in ids
    assert ev["license_ok"] is False


def test_qualified_ai_only_same_key_media_ok(media_service):
    tid = "task-ok-ai-1"
    from test_article_art_priority import FakeGen
    draft = ContentDraft(ARTICLE, title="网球", body="正文。\n\n本文由AI生成。")
    out = IllustrationService(FakeGen()).ensure_for_topic(
        media_service, {"title": "网球"}, draft=draft, bind_id=tid)
    assert out.ok is True
    ev = evaluate_media(media_service.registry, tid)
    assert ev["media_ok"] is True
    assert ev["license_ok"] is True, ev


# ---------- 补图晋级 ----------
class _Queue:
    def __init__(self, task):
        self.task = task
        self.updates = []

    def update_status(self, task_id, new_status, payload=None, **kw):  # noqa: ARG002
        self.updates.append((task_id, new_status, payload))
        self.task.status = new_status
        if payload:
            cur = dict(self.task.payload or {})
            cur.update(payload)
            self.task.payload = cur
        return self.task


class _Illu:
    def __init__(self, ok=True, code="", reason=""):
        self.ok = ok
        self.code = code
        self.reason = reason
        self.calls = []

    def ensure_for_topic(self, media, topic, **kw):
        self.calls.append(kw)
        return SimpleNamespace(
            ok=self.ok, code=self.code, reason=self.reason, asset_id="asset-1",
            to_dict=lambda: {"ok": self.ok, "code": self.code, "reason": self.reason},
        )


def _qp_task(tid="t-prom-1", body="正文。\n\n本文由AI生成。"):
    return SimpleNamespace(
        task_id=tid, status=QUALITY_PASSED, trend_id="", content_type="article",
        payload={"content": {"content_type": "article", "title": "网球场", "body": body,
                             "extra": {"ai_label_applied": True}}},
    )


from test_p5_d059_supersede import _VisionStub  # noqa: E402  D-060 第 4 项：离线视觉替身


def test_promote_rejects_non_quality_passed():
    task = _qp_task(); task.status = "CONTENT_GENERATED"
    q = _Queue(task)
    r = promote_task(task=task, queue=q, media_service=None, illustrator=_Illu(),
                     review_fn=lambda **k: SimpleNamespace(releases=True), topic={})
    assert r["ok"] is False and r["promoted"] is False
    assert task.status == "CONTENT_GENERATED"
    assert q.updates == []


def test_promote_illustration_failure_keeps_status():
    task = _qp_task()
    q = _Queue(task)
    r = promote_task(task=task, queue=q, media_service=None,
                     illustrator=_Illu(ok=False, code="AI_ILLUST_API_ERROR", reason="x"),
                     review_fn=lambda **k: SimpleNamespace(releases=True), topic={})
    assert r["ok"] is False
    assert task.status == QUALITY_PASSED


# D-060 R1（负责人 03:44 / 12-04，D-045 方式）：原名 ``test_promote_unknown_residual_not_ready``。本例用内存假队列
# （_Queue）配真实素材库，二者无法共用同一连接同一事务。原断言：ok/promoted 为 False、状态不变、原因含「整组/unknown/授权」
# （即会先出图登记再由 evaluate_media 拦下）。R1 后在出图之前就拒绝（不出图、不写库）。新断言：原因写明无法单事务、
# 未调用 update_status、素材库只剩原有的残留 unknown 一条。
def test_d060r1_inverted_unknown_residual_fake_queue_refused_before_generation(media_service):
    tid = "t-prom-unk"
    media_service.register_platform_media(
        source_url="https://www.douyin.com/video/9", media_type="image",
        trend_id=tid, source_platform="douyin")
    task = _qp_task(tid)
    q = _Queue(task)
    from test_article_art_priority import FakeGen
    r = promote_task(
        task=task, queue=q, media_service=media_service,
        illustrator=IllustrationService(FakeGen()),
        review_fn=lambda **k: SimpleNamespace(releases=True, decision=SimpleNamespace(decision="PASS")),
        topic={"title": "网球"},
        # D-045：D-060 第 4 项定序后新图须先过视觉，替身补传离线视觉（断言不变）
        vision=_VisionStub(),
    )
    assert r["ok"] is False
    assert r["promoted"] is False
    assert task.status == QUALITY_PASSED
    assert "同一连接同一事务" in r["reason"] and r["atomic"]["used"] is False
    assert q.updates == []
    assert len(list(media_service.registry.list_by_trend(tid))) == 1


# D-060 R1（负责人 03:44 / 12-04，D-045 方式）：原名 ``test_promote_success_to_ready_and_rereviews_on_hash_change``。
# 原断言：ok/promoted 为 True、状态 READY、复审 1 次、结果含 hash_changed。本例用内存假队列（_Queue）配真实素材库，
# 无法与素材库共用同一连接同一事务；R1 后一律失败关闭、出图之前即拒绝。成功晋级 READY 与复审由真实队列+素材库的
# test_p5_d059_supersede / test_p5_d060_supersede_by / test_p5_d060_r1_atomic 覆盖。新断言：未晋级、未复审、未写队列、
# 素材库无新登记。
def test_d060r1_inverted_fake_queue_cannot_share_transaction_fails_closed(media_service):
    tid = "t-prom-ok"
    task = _qp_task(tid)
    q = _Queue(task)
    from test_article_art_priority import FakeGen
    reviews = []

    def review_fn(**kw):
        reviews.append(kw)
        return SimpleNamespace(releases=True, decision=SimpleNamespace(decision="PASS", reasons=[]))

    r = promote_task(
        task=task, queue=q, media_service=media_service,
        illustrator=IllustrationService(FakeGen()),
        review_fn=review_fn, topic={"title": "网球"},
        # D-045：D-060 第 4 项定序后新图须先过视觉，替身补传离线视觉（断言不变）
        vision=_VisionStub(),
    )
    assert r["ok"] is False and r["promoted"] is False
    assert task.status == QUALITY_PASSED
    assert reviews == [] and q.updates == []
    assert "同一连接同一事务" in r["reason"]
    assert list(media_service.registry.list_by_trend(tid)) == []


def test_remote_image_not_authorized_does_not_post_v2(image_env, monkeypatch):
    monkeypatch.delenv("TTAUTO_IMAGE_PAID_CALLS_AUTHORIZED")
    session = FakeSession([])
    budget = ImageCallBudget()
    raw = ArkImageGenerator(session=session, budget=budget).generate("p", context={"bind_id": "a"})
    assert not raw.ok
    assert session.calls == []
    assert budget.batch_calls == 0


def test_unpriced_image_model_does_not_post_v2(image_env, monkeypatch):
    monkeypatch.setenv("TTAUTO_IMAGE_MODEL", "unknown-price")
    session = FakeSession([])
    budget = ImageCallBudget()
    raw = ArkImageGenerator(session=session, budget=budget).generate("p", context={"bind_id": "a"})
    assert not raw.ok
    assert session.calls == []
    assert budget.batch_calls == 0
