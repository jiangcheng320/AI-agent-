"""V4.0 内容全自动合规机制测试。

覆盖四层（对应 Task #77/#78）：
1. 决策层：FAIL_CLOSED 替代 NEEDS_HUMAN 成为"不确定即淘汰"的自动处置。
2. 规则层：政治类规则命中时政内容、不误伤生活化表述。
3. 编排层：时政内容全链路自动淘汰，不转人工。
4. 状态机 + 发布闸门：FAIL_CLOSED 为终态、高风险无条件拒绝。
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from content_quality import ReviewOrchestrator, ReviewConfig, review_content
from content_quality.models import (
    DECISION_BLOCKED,
    DECISION_FAIL_CLOSED,
    DECISION_PASS,
    DECISION_REJECT,
    CheckResult,
    Finding,
    QualityScore,
    ReviewContext,
    ScoreItem,
    SEVERITY_BLOCKING,
    SEVERITY_MAJOR,
    decide,
)
from content_quality.ruleset import (
    CAT_POLITICS,
    HIGH_RISK_CATEGORIES,
    default_ruleset,
)
from content_quality.release_gate import GateResult
from ttauto.queue import status as st
from ttauto.writer import MICRO_POST, ContentDraft

from _seed_helpers import write_topic_pass

TZ = timezone(timedelta(hours=8))


def _now() -> datetime:
    return datetime.now(TZ)


def _topic(**over):
    base = {
        "trend_id": "t-1",
        "title": "二十届四中全会决定全文发布",
        "source": "toutiao_hot_board",
        "source_url": "https://www.toutiao.com/hot-event/x/",
        "hot_value": 99999999,
        "rank": 1,
        "collected_at": (_now() - timedelta(hours=1)).isoformat(),
        "extra": {},
    }
    base.update(over)
    return base


def _politics_draft(**over) -> ContentDraft:
    data = dict(
        content_type=MICRO_POST,
        title="二十届四中全会《决定》全文发布",
        body="党的二十届四中全会审议通过了进一步全面深化改革的决定。\n\n"
             "全会强调要坚持和完善中国特色社会主义制度，推进国家治理现代化。",
        tags=["时政"],
        opening="二十届四中全会决定全文发布。",
    )
    data.update(over)
    return ContentDraft(**data)


def _ctx(draft, topic=None) -> ReviewContext:
    return ReviewContext(
        content_id="c-v400",
        content_type=draft.content_type,
        version=1,
        draft=draft,
        topic=topic if topic is not None else _topic(),
        generation={"is_ai": True, "model": "mock-gen", "provider": "mock"},
        extra={"ai_label_applied": True},
    )


# ============================================================ 1 决策层
def test_fail_closed_for_high_risk():
    """高风险领域 → FAIL_CLOSED（不再转人工）。"""
    d = decide([CheckResult.ok("x")], score=QualityScore(), high_risk=True)
    assert d.decision == DECISION_FAIL_CLOSED
    assert not d.releases


def test_fail_closed_for_needs_review():
    """无法自动核验（NEEDS_REVIEW）→ FAIL_CLOSED。"""
    cr = CheckResult(
        checker="fact_checker", status="NEEDS_REVIEW",
        findings=[Finding("FACT_CLAIM_UNSUPPORTED", "无来源支持",
                          severity=SEVERITY_MAJOR)])
    d = decide([cr], score=QualityScore(), high_risk=False)
    assert d.decision == DECISION_FAIL_CLOSED


def test_reject_and_blocked_unchanged():
    """blocking → REJECT；ERROR → BLOCKED，二者不回归为 FAIL_CLOSED。"""
    cr = CheckResult("x", status="FAIL", findings=[
        Finding("FACT_FAKE_QUOTE", "伪造引语", severity=SEVERITY_BLOCKING)])
    assert decide([cr], score=QualityScore(), high_risk=False).decision == DECISION_REJECT
    assert decide([CheckResult.errored("x", "boom")],
                  score=QualityScore(), high_risk=False).decision == DECISION_BLOCKED


def test_pass_still_passes():
    score = QualityScore(items=[ScoreItem("fact", "事实准确性", 100, 95.0)])
    assert decide([CheckResult.ok("x")], score=score,
                  high_risk=False).decision == DECISION_PASS


# ============================================================ 2 规则层
def test_politics_in_high_risk_categories():
    assert CAT_POLITICS in HIGH_RISK_CATEGORIES


def test_politics_rules_exist():
    rs = default_ruleset()
    ids = {r.rule_id for r in rs.by_category(CAT_POLITICS)}
    assert {"POLITICS-001", "POLITICS-002", "POLITICS-003",
            "POLITICS-004", "POLITICS-005"} <= ids


def test_politics_hits_party_plenum():
    rs = default_ruleset()
    hits = rs.high_risk_hits("党的二十届四中全会《决定》全文发布")
    assert any(h.rule.category == CAT_POLITICS for h in hits)


def test_politics_does_not_overblock_lifestyle():
    """「台湾美食」这类生活化表述不应命中政治规则（context_confirm 生效）。"""
    rs = default_ruleset()
    assert rs.high_risk_hits("台湾夜市小吃推荐，地道美食攻略") == []


def test_politics_hits_sovereignty_phrase():
    rs = default_ruleset()
    hits = rs.high_risk_hits("台湾问题涉及国家主权和领土完整")
    assert any(h.rule.rule_id == "POLITICS-003" for h in hits)


# ============================================================ 3 编排层
def test_politics_content_auto_rejected_end_to_end():
    """时政内容走完整审核链 → FAIL_CLOSED，绝不转人工。"""
    out = review_content(_ctx(_politics_draft()))
    assert out.decision.decision == DECISION_FAIL_CLOSED
    assert out.releases is False
    # 报告里必须出现政治规则命中，且不得出现 NEEDS_HUMAN 判定
    codes = {f.code for r in out.checks.values() for f in r.findings}
    assert "POLICY_NEEDS_HUMAN" in codes, sorted(codes)


# ============================================================ 3b 选题进入前硬审核（screen_topic）
def test_screen_topic_rejects_politics():
    from content_quality.hot_selector import screen_topic
    ok, res = screen_topic(_topic(), now=_now())
    assert ok is False
    assert "TOPIC_HIGH_RISK" in {f.code for f in res.findings}


def test_screen_topic_rejects_finance():
    from content_quality.hot_selector import screen_topic
    ok, res = screen_topic(_topic(title="推荐这只牛股必涨翻倍"), now=_now())
    assert ok is False
    assert "TOPIC_HIGH_RISK" in {f.code for f in res.findings}


def test_screen_topic_allows_safe_sport():
    from content_quality.hot_selector import screen_topic
    ok, res = screen_topic(_topic(title="王曼昱横扫佐藤瞳夺冠"), now=_now())
    assert ok is True


def test_screen_topic_does_not_overblock_neutral_word():
    """「销量翻倍」这类中性词不应命中金融规则。"""
    from content_quality.hot_selector import screen_topic
    ok, _ = screen_topic(_topic(title="销量翻倍创新高"), now=_now())
    assert ok is True


def test_screen_and_rank_partitions_blocked():
    from content_quality.hot_selector import screen_and_rank
    topics = [_topic(title="二十届四中全会决定全文发布"),
              _topic(title="王曼昱横扫佐藤瞳夺冠")]
    ranked, blocked = screen_and_rank(topics, now=_now(), top_n=5)
    assert len(blocked) == 1
    assert len(ranked) == 1
    assert ranked[0].title == "王曼昱横扫佐藤瞳夺冠"


# ============================================================ 3c 完整流水线端到端
def test_pipeline_maps_fail_closed_decision_to_state(
        queue, media_registry, media_service, make_mock_client,
        make_config, load_cfg, tmp_path):
    """时政内容走完整流水线 → FAIL_CLOSED 状态（决策→状态映射打通）。"""
    from ttauto.pipeline import ContentPipeline
    from ttauto.writer.service import ContentGenerationService
    from content_quality import ReviewOrchestrator, AuditRecorder
    from ttauto.collector import make_dedup_key

    cfg = load_cfg(make_config())
    # 让 mock 生成的内容与时政标题一致（opening 会作为 micro_post 的 title），
    # 这样标题-正文不会因"跑题"先触发 REJECT，从而真实走到政策合规 → FAIL_CLOSED。
    generator = ContentGenerationService(
        make_mock_client(micro={
            "opening": "二十届四中全会决定全文发布。",
            "body": "党的二十届四中全会审议通过了进一步全面深化改革的决定。",
            "tags": ["时政"],
        }), timezone="Asia/Shanghai")
    recorder = AuditRecorder(tmp_path / "review", timezone="Asia/Shanghai")
    review = ReviewOrchestrator(config=ReviewConfig(), recorder=recorder,
                                timezone="Asia/Shanghai")
    pipeline = ContentPipeline(cfg, queue, generator, media_service, review=review)

    # V4.1.2：选题闸门会先把这条政治选题拦掉。本用例验证的是
    # "FAIL_CLOSED 决策如何映射到任务状态"，因此用测试辅助预置一条
    # 已通过选题审核的记录，让流程能走到生成之后的合规审核。
    topic_title = "二十届四中全会决定全文发布"
    task, _ = queue.create_task(
        task_type="hotspot", dedup_key=make_dedup_key(topic_title),
        title=topic_title,
        source="toutiao_hot_board",
        source_url="https://www.toutiao.com/hot-event/x/",
        trend_id="t-politics-1",
        payload={"title": topic_title,
                 "source": "toutiao_hot_board",
                 "source_url": "https://www.toutiao.com/hot-event/x/",
                 "trend_id": "t-politics-1", "hot_value": 99999999, "rank": 1,
                 "collected_at": _now().isoformat(), "extra": {}},
        status="COLLECTED",
    )
    write_topic_pass(queue, task)

    outcome = pipeline.run_for_task(task.task_id, MICRO_POST)
    assert outcome.ok is False
    assert outcome.final_status == "FAIL_CLOSED"
    assert queue.get_task(task.task_id).status == "FAIL_CLOSED"


# ============================================================ 4 状态机 + 发布闸门
def test_fail_closed_is_terminal_state():
    assert st.FAIL_CLOSED in st.TERMINAL_STATUSES
    assert st.ALLOWED_TRANSITIONS[st.FAIL_CLOSED] == frozenset()


def test_content_generated_can_transition_to_fail_closed():
    assert st.can_transition(st.CONTENT_GENERATED, st.FAIL_CLOSED)


def test_release_gate_rejects_high_risk():
    """高风险内容即使出现在 READY，发布闸门也必须无条件拒绝。"""
    from content_quality.release_gate import ReleaseGate

    class _Recorder:
        def latest_matching(self, content_id, content_sha256):
            return {"completed": True, "final_decision": "PASS",
                    "blocking_reasons": [], "checks": [],
                    "fact_check_results": []}

    gate = ReleaseGate(_Recorder())
    result = gate.check(
        content_id="c1", content_sha256="a" * 64, task_status="READY",
        high_risk=True, high_risk_confirmed=True,
    )
    assert result.ok is False
    names = [c.name for c in result.checks]
    assert "high_risk_rejected" in names
    assert not any(c.name == "high_risk_confirmed" for c in result.checks)
