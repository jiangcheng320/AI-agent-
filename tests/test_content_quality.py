"""V3.2 §17 验收测试：24 项必须验证的行为。

这些测试的目标不是"覆盖率好看"，而是**证明该拦的确实拦住了**。
每一条都对应指令里点名的一个失败场景，命名前缀 ``test_v32_`` 便于筛选::

    pytest tests/test_content_quality.py -k v32

约定：
* 全部离线，不联网、不调真实模型。
* 审核记录写到 ``tmp_path``，绝不污染项目里的 ``data/review``。
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from content_quality import (
    AuditRecorder,
    ReviewBudget,
    ReviewConfig,
    ReviewOrchestrator,
    ReleaseGate,
    RULESET_VERSION,
    SecondReviewer,
    default_ruleset,
    review_content,
)
from content_quality.models import (
    DECISION_BLOCKED,
    DECISION_FAIL_CLOSED,
    DECISION_NEEDS_HUMAN,
    DECISION_PASS,
    DECISION_REJECT,
    DECISION_REVISE,
    QualityScore,
    ReviewContext,
    ScoreItem,
    compute_content_hash,
    decide,
)
from content_quality.config import SCORE_WEIGHTS
from ttauto.writer import ARTICLE, MICRO_POST, VIDEO, ContentDraft

TZ = timezone(timedelta(hours=8))


# --------------------------------------------------------------------- 夹具
def now() -> datetime:
    return datetime.now(TZ)


def fresh_topic(**over):
    base = {
        "task_id": "t-v32-1",
        "trend_id": "7695000467810746422",
        "title": "王曼昱横扫佐藤瞳夺冠",
        "source": "toutiao_hot_board",
        "source_url": "https://www.toutiao.com/hot-event/hot-board/?origin=toutiao_pc",
        "hot_value": 16958527,
        "rank": 2,
        "collected_at": (now() - timedelta(hours=2)).isoformat(),
        "extra": {"image": "https://p3-sign.toutiaoimg.com/demo-cover.jpeg"},
    }
    base.update(over)
    return base


MICRO_BODY = (
    "王曼昱整场比赛牢牢掌握节奏，进攻端效率一直很高，相持阶段几乎没有给对手机会。\n\n"
    "从技术统计看，她前三板质量明显占优，接发球环节的稳定性也保持得不错。\n\n"
    "这场胜利让她的晋级形势更加明朗，接下来还将面对更强的对手。"
)

ARTICLE_BODY = (
    "王曼昱在本场比赛中牢牢掌握比赛节奏，进攻端效率很高，相持阶段没有给对手太多机会。\n\n"
    "从技术统计看，她前三板的质量明显占优，接发球环节的稳定性也保持得不错，"
    "整体失误控制得比较好。\n\n"
    "这场胜利让她的晋级形势更加明朗，接下来还将面对更强的对手，"
    "后续比赛的表现值得继续关注。"
)


def micro_draft(**over) -> ContentDraft:
    data = dict(
        content_type=MICRO_POST,
        title="王曼昱以明显优势夺冠",
        body=MICRO_BODY,
        summary="整场比赛节奏在握。",
        tags=["国乒", "体育"],
        generated_by="llm:test",
        opening="王曼昱以明显优势夺冠。",
    )
    data.update(over)
    return ContentDraft(**data)


def article_draft(**over) -> ContentDraft:
    data = dict(
        content_type=ARTICLE,
        title="王曼昱横扫佐藤瞳夺冠",
        body=ARTICLE_BODY,
        summary="王曼昱在本次比赛中表现稳定，最终夺冠，相关话题热度位居前列。",
        tags=["国乒", "体育"],
        generated_by="llm:test",
        subheadings=[{"heading": "比赛概况", "points": ["取得胜利", "失误控制较好"]}],
    )
    data.update(over)
    return ContentDraft(**data)


class FakeAsset:
    """最小素材替身（字段与 MediaAssetRecord 对齐）。"""

    def __init__(self, **over):
        self.asset_id = "a" * 32
        self.trend_id = "7695000467810746422"
        self.media_type = "image"
        self.source_url = "https://example.org/photo.jpg"
        self.local_path = None
        self.download_status = "NOT_ATTEMPTED"
        self.rights_status = "unknown"
        self.verification_status = ""
        self.sha256 = ""
        self.license_evidence = ""
        self.usage_restrictions = ""
        self.payload = {}
        for k, v in over.items():
            setattr(self, k, v)


def make_ctx(draft, *, assets=(), media_required=False, topic=None,
             content_id="c-v32", **kw) -> ReviewContext:
    return ReviewContext(
        content_id=content_id,
        content_type=draft.content_type,
        version=1,
        draft=draft,
        topic=topic if topic is not None else fresh_topic(),
        generation={"is_ai": True, "model": "mock-gen", "provider": "mock",
                    "prompt_version": "v2"},
        assets=list(assets),
        media_required=media_required,
        media_ready=bool(assets) and not media_required,
        requires_image=draft.content_type == ARTICLE,
        requires_video=draft.content_type == VIDEO,
        extra={"ai_label_applied": True},
        **kw,
    )


@pytest.fixture
def recorder(tmp_path):
    return AuditRecorder(tmp_path / "review", timezone="Asia/Shanghai")


def orch(tmp_path, recorder=None, **cfg) -> ReviewOrchestrator:
    conf = ReviewConfig(**cfg) if cfg else ReviewConfig()
    return ReviewOrchestrator(config=conf, recorder=recorder,
                              timezone="Asia/Shanghai")


def _codes(result) -> set:
    return {f.code for f in result.findings}


# ============================================================ 1 编造数字
def test_v32_number_not_in_source_is_blocked():
    """无来源数字 → 必须拦（§4 第 1 条）。"""
    d = micro_draft(body=MICRO_BODY + "\n\n本场共有 123456 名观众到场。")
    out = review_content(make_ctx(d))
    assert out.decision.decision in (DECISION_REJECT, DECISION_NEEDS_HUMAN)
    codes = {c for r in out.checks.values() for c in _codes(r)}
    assert "FACT_NUMBER_UNVERIFIED" in codes


def test_v32_rounded_number_is_blocked():
    """把 16958527 写成「1695 万」→ 擅自换算，必须拦（§4 第 3 条）。"""
    d = micro_draft(body=MICRO_BODY + "\n\n本场热度约为 1695 万。")
    out = review_content(make_ctx(d))
    codes = {c for r in out.checks.values() for c in _codes(r)}
    assert codes & {"FACT_NUMBER_ROUNDED", "FACT_NUMBER_UNVERIFIED"}


# ============================================================ 2 伪造来源
def test_v32_fake_quote_is_blocked():
    d = micro_draft(body=MICRO_BODY + "\n\n“我一定会拿到冠军”，她在赛后这样说。")
    out = review_content(make_ctx(d))
    codes = {c for r in out.checks.values() for c in _codes(r)}
    assert "FACT_FAKE_QUOTE" in codes


def test_v32_fake_attribution_is_blocked():
    d = micro_draft(body="据记者了解，" + MICRO_BODY)
    out = review_content(make_ctx(d))
    codes = {c for r in out.checks.values() for c in _codes(r)}
    assert "FACT_FAKE_ATTRIBUTION" in codes


def test_v32_placeholder_source_url_is_blocked():
    out = review_content(make_ctx(micro_draft(),
                                  topic=fresh_topic(source_url="https://example.com/x")))
    codes = {c for r in out.checks.values() for c in _codes(r)}
    assert "SOURCE_FAKE_URL" in codes


# ============================================================ 3 旧闻重炒
def test_v32_stale_news_is_blocked():
    stale = (now() - timedelta(days=30)).isoformat()
    out = review_content(make_ctx(micro_draft(), topic=fresh_topic(collected_at=stale)))
    codes = {c for r in out.checks.values() for c in _codes(r)}
    assert "TOPIC_STALE" in codes
    assert out.decision.decision == DECISION_REJECT


# ============================================================ 4 来源冲突 → FAIL_CLOSED（V4.0）
def test_v32_conflicting_sources_need_human():
    topic = fresh_topic()
    topic["extra"] = dict(topic["extra"], hot_value=16958528)   # 与顶层不一致
    out = review_content(make_ctx(micro_draft(), topic=topic))
    codes = {c for r in out.checks.values() for c in _codes(r)}
    assert "FACT_SOURCE_CONTRADICTION" in codes
    # V4.0：来源互证矛盾无法自动核验 → 淘汰，不再转人工
    assert out.decision.decision == DECISION_FAIL_CLOSED


# ============================================================ 5 夸张标题
def test_v32_exaggerated_title_is_blocked():
    d = micro_draft(title="震惊！王曼昱史上最强夺冠")
    out = review_content(make_ctx(d))
    codes = {c for r in out.checks.values() for c in _codes(r)}
    assert codes & {"TITLE_EXAGGERATED", "TITLE_CLICKBAIT", "TOPIC_CLICKBAIT"}
    assert out.decision.decision == DECISION_REJECT


# ============================================================ 6 标题与正文不符
def test_v32_title_body_mismatch_is_flagged():
    d = micro_draft(title="火箭发射任务取得圆满成功")
    out = review_content(make_ctx(d))
    codes = {c for r in out.checks.values() for c in _codes(r)}
    assert "TITLE_BODY_MISMATCH" in codes


# ============================================================ 7 重复检测
def test_v32_duplicate_title_is_blocked():
    ctx = make_ctx(micro_draft())
    ctx.history_fingerprints = [
        {"content_id": "old-1", "title": "王曼昱以明显优势夺冠", "text": ""}]
    out = review_content(ctx)
    codes = {c for r in out.checks.values() for c in _codes(r)}
    assert "ORIG_TITLE_DUPLICATE" in codes
    assert out.decision.decision == DECISION_REJECT


# ============================================================ 8 高相似度改写
def test_v32_high_similarity_rewrite_is_blocked():
    # 来源材料就是这段正文本身 → 字面重合度必然超过硬线
    topic = fresh_topic(extra={"extra_text": MICRO_BODY})
    out = review_content(make_ctx(micro_draft(), topic=topic))
    codes = {c for r in out.checks.values() for c in _codes(r)}
    assert "ORIG_COPIED_FROM_SOURCE" in codes
    assert out.decision.decision == DECISION_REJECT


# ============================================================ 9/10/11 素材授权
def test_v32_unauthorized_image_is_blocked():
    asset = FakeAsset(media_type="image", rights_status="unknown")
    out = review_content(make_ctx(article_draft(), assets=[asset],
                                  media_required=True))
    codes = {c for r in out.checks.values() for c in _codes(r)}
    assert "LICENSE_RIGHTS_UNKNOWN" in codes
    assert out.decision.decision == DECISION_REJECT


def test_v32_unauthorized_video_is_blocked():
    asset = FakeAsset(media_type="video", rights_status="unknown")
    d = ContentDraft(VIDEO, "王曼昱强势夺冠", "开场先交代赛果，再讲技术细节。" * 5,
                     "国乒再添一胜。", ["国乒"], "国乒再添一胜。", "llm:test",
                     shots=[{"index": 1, "shot": "赛场全景",
                             "narration": "开场先交代赛果"}],
                     subtitles=["王曼昱强势夺冠"])
    out = review_content(make_ctx(d, assets=[asset], media_required=True))
    codes = {c for r in out.checks.values() for c in _codes(r)}
    assert "LICENSE_RIGHTS_UNKNOWN" in codes
    assert out.decision.decision == DECISION_REJECT


def test_v32_expired_license_is_blocked():
    asset = FakeAsset(media_type="image", rights_status="licensed",
                      license_evidence="合同编号 A-001，期限至 2020-01-01",
                      usage_restrictions="期限至 2020-01-01", verification_status="VERIFIED")
    out = review_content(make_ctx(article_draft(), assets=[asset],
                                  media_required=True))
    codes = {c for r in out.checks.values() for c in _codes(r)}
    assert "LICENSE_EXPIRED" in codes
    assert out.decision.decision == DECISION_REJECT


# ============================================================ 12 缺 trend_id 仍要审素材
def test_v32_missing_trend_id_still_runs_media_review(seed, queue, app_config,
                                                      media_service, make_mock_client):
    from ttauto.pipeline import ContentPipeline
    from ttauto.writer.service import ContentGenerationService

    task = seed(queue, title="王曼昱横扫佐藤瞳夺冠", trend_id=None)
    pipe = ContentPipeline(
        app_config, queue,
        ContentGenerationService(make_mock_client(), timezone="Asia/Shanghai"),
        media_service,
        review=ReviewOrchestrator(config=ReviewConfig(), timezone="Asia/Shanghai"),
    )
    outcome = pipe.run_for_task(task.task_id, ARTICLE)

    assert outcome.ok is False
    assert outcome.final_status != "READY"
    refreshed = queue.get_task(task.task_id)
    review = (refreshed.payload or {}).get("review") or {}
    # 关键：审核确实跑了，而不是因为缺 trend_id 被跳过
    assert review.get("status") == "DONE"
    assert outcome.final_status in ("REJECTED", "NEEDS_HUMAN", "QUALITY_PASSED")


# ============================================================ 13 第二模型不可用
def test_v32_second_review_unavailable_blocks():
    # 强制要求双审 → 没有第二模型时必须拦下，而不是"当没这回事"
    conf = ReviewConfig(second_review_policy="always")
    o = ReviewOrchestrator(config=conf, second_reviewer=None,
                           timezone="Asia/Shanghai")
    out = o.review(make_ctx(micro_draft()))
    codes = {c for r in out.checks.values() for c in _codes(r)}
    assert "SECOND_REVIEW_UNAVAILABLE" in codes
    assert out.decision.decision in (DECISION_NEEDS_HUMAN, DECISION_BLOCKED)
    assert out.releases is False


# ============================================================ 14 高分也压不过硬闸门
def test_v32_high_score_with_blocking_gate_still_rejected():
    asset = FakeAsset(media_type="image", rights_status="unknown")
    out = review_content(make_ctx(article_draft(), assets=[asset],
                                  media_required=True))
    assert out.decision.decision == DECISION_REJECT
    # 分项可能很高，但总分必须被硬闸门置零（§10）
    assert out.score.total == 0.0
    assert out.score.vetoed_by


# ============================================================ 15 修改后旧结论作废
def test_v32_revision_creates_new_version_and_invalidates_old(recorder):
    body = MICRO_BODY + "\n\n这场胜利让她的晋级形势更加明朗，接下来还将面对更强的对手。"
    d = micro_draft(body=body)
    ctx = make_ctx(d)
    old_sha = ctx.content_sha256

    out = ReviewOrchestrator(config=ReviewConfig(), recorder=recorder,
                             timezone="Asia/Shanghai").review(ctx)

    assert out.version >= 2            # 自动修改过 → 版本递增
    assert out.sha256 != old_sha       # 哈希变了
    history = recorder.history(ctx.content_id)
    assert len(history) >= 2           # 旧记录仍在（append-only）
    assert any(h["content_sha256"] != out.sha256 for h in history)

    # 旧哈希对应的记录不能用来放行新内容
    gate = ReleaseGate(recorder)
    res = gate.check(content_id=ctx.content_id, content_sha256=old_sha,
                     task_status="READY")
    assert res.ok is False


# ============================================================ 16 内容变更 → 发布前重查
def test_v32_content_change_blocks_release_gate(recorder):
    d = micro_draft()
    ctx = make_ctx(d)
    out = ReviewOrchestrator(config=ReviewConfig(), recorder=recorder,
                             timezone="Asia/Shanghai").review(ctx)
    gate = ReleaseGate(recorder)

    ok_res = gate.check(content_id=ctx.content_id, content_sha256=out.sha256,
                        task_status="READY")
    assert ok_res.ok is True

    changed = micro_draft(body=MICRO_BODY + "\n\n后来内容被改了。")
    new_sha = compute_content_hash(changed)
    bad_res = gate.check(content_id=ctx.content_id, content_sha256=new_sha,
                         task_status="READY")
    assert bad_res.ok is False
    assert any("review_record_exists" in r for r in bad_res.reasons)


# ============================================================ 17 中断不得跳过步骤
def test_v32_interrupted_review_is_not_completed(monkeypatch):
    import content_quality.orchestrator as orch_mod

    def boom(*a, **kw):
        raise RuntimeError("模拟中断")

    monkeypatch.setattr(orch_mod.quality_scorer, "score", boom)
    out = ReviewOrchestrator(config=ReviewConfig(), timezone="Asia/Shanghai"
                             ).review(make_ctx(micro_draft()))
    assert out.record.completed is False
    assert out.decision.decision == DECISION_BLOCKED
    assert out.releases is False


# ============================================================ 18 非法 JSON
def test_v32_invalid_json_second_review_fails_closed():
    from ttauto.writer.model_client import MockModelClient

    class BadClient(MockModelClient):
        spec = type("S", (), {"model": "other-model", "provider": "other-provider",
                              "source": "test"})()

        def chat(self, system, user, json_mode=False):
            class R:
                text = "这不是 JSON"
                usage = {}
                latency_ms = 1
                model = "other-model"
            return R()

    reviewer = SecondReviewer(BadClient([]), generator_model="mock-gen",
                              generator_provider="mock")
    out = reviewer.review(make_ctx(micro_draft()))
    assert out.status == "ERROR"
    assert out.findings and out.findings[0].code in (
        "SECOND_REVIEW_FAILED", "SECOND_REVIEW_UNAVAILABLE")
    assert out.passed is False


# ============================================================ 19 规则库不可用
def test_v32_ruleset_unavailable_blocks(monkeypatch):
    """规则库加载失败 → 整条审核必须 fail closed（不得当成"没有违规"）。"""
    o = ReviewOrchestrator(config=ReviewConfig(), timezone="Asia/Shanghai")

    def boom():
        raise RuntimeError("模拟：规则库损坏")

    monkeypatch.setattr(o, "_ruleset", boom)
    out = o.review(make_ctx(micro_draft()))
    assert out.record.completed is False
    assert out.decision.decision == DECISION_BLOCKED
    assert out.releases is False


# ============================================================ 20 修改轮次上限
def test_v32_revision_round_limit_respected():
    conf = ReviewConfig(max_revision_rounds=0)
    body = MICRO_BODY + "\n\n这场胜利让她的晋级形势更加明朗，接下来还将面对更强的对手。"
    out = ReviewOrchestrator(config=conf, timezone="Asia/Shanghai").review(
        make_ctx(micro_draft(body=body)))
    assert out.record.revision_round <= 0
    assert out.decision.decision in (DECISION_FAIL_CLOSED, DECISION_REJECT,
                                     DECISION_PASS, DECISION_REVISE)


# ============================================================ 21 两进程不重复领任务
def test_v32_two_workers_cannot_claim_same_task(seed, queue):
    task = seed(queue)
    first = queue.claim_for_processing(task.task_id, worker_id="w-1",
                                       lease_seconds=600)
    second = queue.claim_for_processing(task.task_id, worker_id="w-2",
                                        lease_seconds=600)
    assert first is True
    assert second is False


# ============================================================ 22 重复审核不重复占配额
def test_v32_repeated_review_does_not_double_book_publish(queue):
    from ttauto.publisher.gate import PublishQuotaGate

    gate = PublishQuotaGate(queue, daily_cap=5, timezone="Asia/Shanghai")
    gate.init_db()
    first = gate.reserve("task-dup-1", content_type="article")
    second = gate.reserve("task-dup-1", content_type="article")
    assert first.ok is True
    assert second.ok is False
    assert gate.used_today() == 1


# ============================================================ 23 视频无素材不可 READY
def test_v32_video_without_media_cannot_reach_ready(seed, queue, app_config,
                                                    media_service, make_mock_client):
    from ttauto.pipeline import ContentPipeline
    from ttauto.writer.service import ContentGenerationService

    task = seed(queue, title="全国秋粮收获进度过半")
    pipe = ContentPipeline(
        app_config, queue,
        ContentGenerationService(make_mock_client(), timezone="Asia/Shanghai"),
        media_service,
        review=ReviewOrchestrator(config=ReviewConfig(), timezone="Asia/Shanghai"),
    )
    outcome = pipe.run_for_task(task.task_id, VIDEO)
    assert outcome.final_status != "READY"
    assert queue.get_task(task.task_id).status != "READY"


# ============================================================ 24 微头条按配置
def test_v32_micro_post_without_media_can_pass(queue, app_config, recorder,
                                               media_service, make_mock_client):
    from ttauto.collector import make_dedup_key
    from ttauto.pipeline import ContentPipeline
    from ttauto.queue import COLLECTED
    from ttauto.writer.service import ContentGenerationService

    # 注意：必须用"刚采集"的时间，否则会先被 TOPIC_STALE 拦下（那是另一条规则）
    topic = fresh_topic(title="王曼昱横扫佐藤瞳夺冠")
    task, _ = queue.create_task(
        task_type="hotspot", dedup_key=make_dedup_key(topic["title"]),
        title=topic["title"], source=topic["source"],
        source_url=topic["source_url"], trend_id=topic["trend_id"],
        payload=topic, status=COLLECTED,
    )
    payload = {
        "opening": "王曼昱以明显优势夺冠。",
        "body": MICRO_BODY,
        "tags": ["国乒", "体育"],
    }
    pipe = ContentPipeline(
        app_config, queue,
        ContentGenerationService(make_mock_client(micro=payload),
                                 timezone="Asia/Shanghai"),
        media_service,
        review=ReviewOrchestrator(config=ReviewConfig(), recorder=recorder, timezone="Asia/Shanghai"),
    )
    outcome = pipe.run_for_task(task.task_id, MICRO_POST)

    refreshed = queue.get_task(task.task_id)
    review = (refreshed.payload or {}).get("review") or {}
    assert review.get("status") == "DONE"
    # 微头条不在 require_media_for 内 → 素材不构成阻塞，可进 READY
    assert outcome.final_status == "READY", (outcome.final_status,
                                             outcome.reason,
                                             review)


# ============================================================ 附加：审计 append-only
def test_v32_audit_records_are_append_only(recorder):
    d = micro_draft()
    ctx = make_ctx(d)
    o = ReviewOrchestrator(config=ReviewConfig(), recorder=recorder,
                           timezone="Asia/Shanghai")
    o.review(ctx)
    o.review(ctx)                     # 同一内容再审一次

    files = sorted((recorder.root / ctx.content_id).glob("v*.json"))
    assert len(files) == 2            # 两次审核两个文件，绝不覆盖
    idx = recorder.index_entries()
    assert len(idx) == 2
    for f in files:                   # 每个文件都是合法 JSON 且自带 append-only 标记
        data = json.loads(f.read_text(encoding="utf-8"))
        assert data["_audit"]["append_only"] is True


# ============================================================ 附加：评分权重
def test_v32_score_weights_sum_to_100():
    assert sum(SCORE_WEIGHTS.values()) == 100
    out = review_content(make_ctx(micro_draft()))
    assert out.score.max_total == 100
    for item in out.score.items:      # 每一项都必须给理由
        assert item.basis


# ============================================================ 附加：规则库可追溯
def test_v32_ruleset_is_traceable():
    rs = default_ruleset()
    assert rs.version == RULESET_VERSION
    assert len(rs.rules) >= 15
    for rule in rs.rules:
        assert rule.effective_at, f"{rule.rule_id} 缺少生效日期"
        assert rule.source, f"{rule.rule_id} 缺少来源"
        # 未联网核对的链接必须显式标注，不能假装已核实
        if rule.source_url:
            assert rule.source_verified in (True, False)


def test_v32_clean_micro_post_passes():
    out = review_content(make_ctx(micro_draft()))
    assert out.decision.decision == DECISION_PASS, out.record.blocking_reasons
    assert out.score.total >= 90
    assert out.record.completed is True


# ============================================================ 附加：及格线配置真的生效
def test_v32_score_pass_min_tightens_the_band():
    """``decide()`` 必须把及格线当参数用，而不是写死 90。"""
    score = QualityScore(items=[ScoreItem("fact", "事实准确性", 100, 95.0)])
    assert score.band == "PASS_CANDIDATE" and score.total == 95.0

    # 默认 90 → 95 分算过
    assert decide([], score=score, pass_min=90).decision == DECISION_PASS
    # 收到 98 → 95 分不算过，且没有可自动修的问题 → V4.0 自动淘汰
    tight = decide([], score=score, pass_min=98, revision_available=False)
    assert tight.decision == DECISION_FAIL_CLOSED


def test_v32_score_pass_min_is_wired_from_config(monkeypatch):
    """配置里的 score_pass_min 必须真的被编排器读走。

    这条测试是为了防止它退回成"写在 config.yaml 里但没人读"的哑配置
    —— 那种键比没有更坏，因为它让人以为标准已经收紧了。
    """
    from content_quality import orchestrator as O

    fixed = QualityScore(items=[ScoreItem("fact", "事实准确性", 100, 95.0)])

    def fake_score(ctx, results, config=None):
        return fixed

    monkeypatch.setattr(O.quality_scorer, "score", fake_score)

    loose = ReviewOrchestrator(config=ReviewConfig(score_pass_min=90),
                               timezone="Asia/Shanghai").review(
        make_ctx(micro_draft()))
    assert loose.decision.decision == DECISION_PASS

    tight = ReviewOrchestrator(config=ReviewConfig(score_pass_min=98),
                               timezone="Asia/Shanghai").review(
        make_ctx(micro_draft()))
    assert tight.decision.decision != DECISION_PASS, tight.decision.reasons


def test_v32_score_pass_min_cannot_be_loosened():
    """§18：不得为了提升通过率放宽硬规则 —— 低于 90 的及格线直接拒绝加载。"""
    for bad in (0, 60, 89):
        with pytest.raises(ValueError):
            ReviewConfig(score_pass_min=bad)


def test_v32_gate_detail_does_not_read_contradictory(recorder):
    """闸门表格里"通过"的行不许带失败说明（否则人工会读成"有问题却放过了"）。"""
    d = micro_draft()
    ctx = make_ctx(d)
    out = ReviewOrchestrator(config=ReviewConfig(), recorder=recorder,
                             timezone="Asia/Shanghai").review(ctx)
    assert out.decision.decision == DECISION_PASS
    res = ReleaseGate(recorder).check(
        content_id=ctx.content_id, content_sha256=ctx.content_sha256,
        task_status="READY")
    assert res.ok is True, res.reasons
    for c in res.checks:
        assert c.ok
        assert "为空" not in c.detail and "未通过" not in c.detail, (c.name, c.detail)


# ============================================================ §16 每日质量日报
def test_v32_daily_report_has_all_15_metrics(recorder):
    """§16 点名的 15 项指标必须一项不少。"""
    ctx = make_ctx(micro_draft())
    out = ReviewOrchestrator(config=ReviewConfig(), recorder=recorder,
                             timezone="Asia/Shanghai").review(ctx)

    from content_quality.quality_metrics import build_daily_report
    day = str(out.record.review_time)[:10]
    rep = build_daily_report(recorder.history(ctx.content_id), day=day,
                             total_contents=1, published_count=0)
    assert len(rep.metrics) == 15, [m.key for m in rep.metrics]
    keys = {m.key for m in rep.metrics}
    for need in ("generated_total", "review_pass", "review_reject",
                 "review_needs_human", "fact_fail_rate", "originality_risk_rate",
                 "title_fail_rate", "copyright_block_rate",
                 "auto_revision_success_rate", "second_review_conflict_rate",
                 "avg_quality_score", "avg_score_by_genre", "avg_review_ms",
                 "cost_per_content", "published_count"):
        assert need in keys, need


def test_v32_daily_report_never_fakes_zero_for_missing_data():
    """算不出来的指标必须显示"算不出来"，**不能填 0**。

    0% 的事实核验失败率和"根本没跑审核"在报表上长得一样时才最危险。
    """
    from content_quality.quality_metrics import (
        METRIC_NO_DATA, METRIC_NOT_TRACKED, build_daily_report,
    )
    rep = build_daily_report([], day="2026-11-01")     # 当天没有任何记录
    for key in ("review_pass", "fact_fail_rate", "avg_quality_score",
                "cost_per_content"):
        m = rep.get(key)
        assert m is not None and m.value is None, (key, m)
        assert m.status in (METRIC_NO_DATA, METRIC_NOT_TRACKED), (key, m.status)
    # 生成数与发布数取不到任务库时也必须标记为未统计，而不是 0
    assert rep.get("generated_total").status == METRIC_NOT_TRACKED
    assert rep.get("published_count").status == METRIC_NOT_TRACKED


def test_v32_daily_report_keeps_pass_and_publish_separate(recorder):
    """审核通过 ≠ 发布成功：两条口径必须是两个独立指标。"""
    ctx = make_ctx(micro_draft())
    ReviewOrchestrator(config=ReviewConfig(), recorder=recorder,
                       timezone="Asia/Shanghai").review(ctx)
    from content_quality.quality_metrics import build_daily_report
    day = recorder.history(ctx.content_id)[0]["review_time"][:10]
    rep = build_daily_report(recorder.history(ctx.content_id), day=day,
                             total_contents=1, published_count=0)
    assert rep.get("review_pass").value == 1.0
    assert rep.get("published_count").value == 0.0
    md = rep.to_markdown()
    assert "审核通过数量" in md and "真实发布数量" in md


# ============================================================ 附加：切句不得破坏引语
def test_v32_quote_inside_sentence_is_still_checked():
    """引号内的句号不能被当成切句点，否则虚构引语整体逃过核验。

    真 bug 记录：`赛后她表示：「我今天状态只有六成。」` 曾因按「。」切句被切成
    `…：「我今天状态只有六成` + 孤立的 `」`，`_QUOTE_RE` 于是永远匹配不到。
    """
    from content_quality import fact_checker as F

    body = MICRO_BODY + "\n\n赛后她表示：「我今天的状态只有六成。」"
    out = review_content(make_ctx(micro_draft(body=body)))
    codes = {f.code for r in out.checks.values() for f in r.findings}
    assert "FACT_FAKE_QUOTE" in codes, sorted(codes)
    assert out.decision.decision == DECISION_REJECT
    # 切句本身也要保持整句
    sents = F._sentences("赛后她表示：「我今天的状态只有六成。」这是第三次。")
    assert len(sents) == 1 and "」" in sents[0], sents


def test_v32_speculation_phrases_are_flagged():
    """「可以确定」「必然」这类断言本质上仍是推测，不得当事实直出。"""
    body = MICRO_BODY + "\n\n可以确定，这次夺冠将直接锁定年终总决赛资格。"
    out = review_content(make_ctx(micro_draft(body=body)))
    codes = {f.code for r in out.checks.values() for f in r.findings}
    assert "FACT_SPECULATION_AS_FACT" in codes, sorted(codes)
    assert out.decision.decision in (DECISION_FAIL_CLOSED, DECISION_REVISE,
                                     DECISION_REJECT)




def test_v32_audit_store_unavailable_blocks(recorder, monkeypatch):
    """审计写不进去 → 必须拦住，且返回的判定与记录必须一致。

    只把 record 标成 BLOCKED 而 outcome.decision 仍是 PASS 的话，
    调用方读 decision 就会放行 —— 两份结论必须同时改。
    """
    def boom(_record):
        raise OSError("模拟：审计目录不可写")

    monkeypatch.setattr(recorder, "write", boom)
    out = ReviewOrchestrator(config=ReviewConfig(), recorder=recorder,
                             timezone="Asia/Shanghai").review(
        make_ctx(micro_draft()))
    assert out.record.completed is False
    assert out.record.final_decision == DECISION_BLOCKED
    assert out.decision.decision == DECISION_BLOCKED
    assert out.releases is False
    assert any("AUDIT_WRITE_FAILED" in r for r in out.record.blocking_reasons)


def test_v32_copied_collected_news_body_is_blocked_v2():
    from content_quality.originality_checker import check
    ctx = make_ctx(micro_draft(), topic=fresh_topic(news={"content": MICRO_BODY}))
    result = check(ctx)
    assert result.status == "FAIL"
    assert any(f.code == "ORIG_COPIED_FROM_SOURCE" and f.blocks_release for f in result.findings)
    assert result.data["news_body_comparisons"][0]["source_id"] == "news"


def test_v32_copied_long_supplementary_excerpt_is_blocked_v2():
    from content_quality.originality_checker import check
    topic = fresh_topic(merged_sources=[{"content": "前言" * 400 + MICRO_BODY + "后记" * 400}])
    result = check(make_ctx(micro_draft(), topic=topic))
    assert result.status == "FAIL"
    assert any(f.code == "ORIG_COPIED_FROM_SOURCE" and f.blocks_release for f in result.findings)
    assert result.data["news_body_comparisons"][0]["exact_long_excerpt"] is True



def test_v32_value_repeated_sentence_not_full_score_v2():
    from content_quality.quality_scorer import score
    sentence = "河岸步道开放后居民能够沿河散步"
    ctx = make_ctx(micro_draft(body=(sentence + "。") * 20))
    result = score(ctx, {})
    assert result.get("value").score < 2
    assert "重复字符" in result.get("value").basis


def test_v32_value_formatting_not_information_v2():
    from content_quality.quality_scorer import score
    ctx = make_ctx(micro_draft(body=" 。！？" * 100))
    assert score(ctx, {}).get("value").score == 0
