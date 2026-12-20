"""D-048 第 2 项：AI 显式标识由代码在成稿后处理阶段确定性注入。"""
from __future__ import annotations

from content_quality.algorithm_boundary import (
    ALG_AI_LABEL_MISSING,
    ALG_AI_LABEL_NEGATED,
    ALG_PLATFORM_CITE_AI_MISSING,
    check_publish_ai_marking,
    explicit_ai_label_in_text,
    gate_checks_for_publish,
)
from content_quality.policy_checker import check as policy_check
from content_quality.models import ReviewContext
from ttauto.writer import ARTICLE, ContentDraft
from ttauto.writer.model_client import MockModelClient
from ttauto.writer.service import (
    EXPLICIT_AI_LABEL,
    ContentGenerationService,
    apply_explicit_ai_label,
    draft_from_payload,
)
from _br_helpers import passing_queue_for


def _article_payload():
    return {
        "title": "测试稿件标题足够清楚",
        "summary": "这是摘要。",
        "body": "这是一段不含任何 AI 标识的正文，只陈述公开赛况。\n\n第二段继续说明赛事安排。",
        "tags": ["测试"],
        "subheadings": [{"heading": "要点", "points": ["要点一"]}],
        "facts": [{"claim": "该话题来自公开报道", "evidence": "来源为公开报道"}],
    }


def test_canonical_label_hits_gate_rule():
    assert "本文由ai生成" in EXPLICIT_AI_LABEL.lower()
    assert explicit_ai_label_in_text(EXPLICIT_AI_LABEL)
    assert EXPLICIT_AI_LABEL.endswith("。")


# D-052 第 1 项（D-045 方式反转，改名、注释、不删）：原名
# ``test_injects_when_model_output_has_no_label_and_gate_passes``，原断言 marking.ok is True、
# explicit_ai_label ok is True。夹具正文「这是一段不含任何 AI 标识的正文」在归一化后
# 「不」位于「ai」前 8 字以内，按 1c 重做规则判为否定表述（中性句误拦，负责人认可），
# 现断言注入照常、但闸门拒。注入后放行的原意由 ``…_neutral_body_d052`` 覆盖。
def test_injects_label_but_fixture_negation_blocks_gate_d052():
    draft = draft_from_payload(ARTICLE, _article_payload(), topic={}, model_label="llm:mock")
    assert explicit_ai_label_in_text(draft.text_for_review()) == ""
    appended = apply_explicit_ai_label(draft)
    assert appended is True
    assert draft.body.endswith(EXPLICIT_AI_LABEL)
    assert draft.extra["ai_label_applied"] is True
    assert draft.extra["platform_cite_ai"] is True
    assert draft.extra["ai_label_source"] == "postprocess:explicit"
    marking = check_publish_ai_marking(
        draft, trusted_record={"platform_cite_ai": True}, require_platform_cite=True)
    assert marking.ok is False
    assert ALG_AI_LABEL_NEGATED in marking.codes
    checks = {c["name"]: c for c in gate_checks_for_publish(
        content=draft, trusted_record={"platform_cite_ai": True})}
    assert checks["explicit_ai_label"]["ok"] is False
    assert checks["platform_cite_ai"]["ok"] is True


def _neutral_payload():
    payload = _article_payload()
    payload["body"] = "这是一段只陈述公开赛况的正文。\n\n第二段继续说明赛事安排。"
    return payload


def test_injects_when_model_output_has_no_label_and_gate_passes_neutral_body_d052():
    draft = draft_from_payload(ARTICLE, _neutral_payload(), topic={}, model_label="llm:mock")
    assert explicit_ai_label_in_text(draft.text_for_review()) == ""
    assert apply_explicit_ai_label(draft) is True
    assert draft.body.endswith(EXPLICIT_AI_LABEL)
    marking = check_publish_ai_marking(
        draft, trusted_record={"platform_cite_ai": True}, require_platform_cite=True)
    assert marking.ok is True
    checks = {c["name"]: c for c in gate_checks_for_publish(
        content=draft, trusted_record={"platform_cite_ai": True})}
    assert checks["explicit_ai_label"]["ok"] is True
    assert checks["platform_cite_ai"]["ok"] is True


def test_gate_still_blocks_if_injection_is_bypassed():
    draft = draft_from_payload(ARTICLE, _article_payload(), topic={}, model_label="llm:mock")
    # 故意不调用 apply_explicit_ai_label
    marking = check_publish_ai_marking(
        draft, trusted_record={"platform_cite_ai": True}, require_platform_cite=True)
    assert marking.ok is False
    assert ALG_AI_LABEL_MISSING in marking.codes
    # 标识未注入时，即使调用方在 payload 里自报 platform_cite_ai，闸门也不采信
    marking2 = check_publish_ai_marking(
        {"title": draft.title, "body": draft.body,
         "extra": {"ai_label_applied": True, "platform_cite_ai": True}},
        trusted_record=None, require_platform_cite=True)
    assert marking2.ok is False
    assert ALG_AI_LABEL_MISSING in marking2.codes
    assert ALG_PLATFORM_CITE_AI_MISSING in marking2.codes


def test_does_not_duplicate_existing_valid_label():
    payload = _article_payload()
    payload["body"] = payload["body"] + "\n\n本文由AI生成。"
    draft = draft_from_payload(ARTICLE, payload, topic={}, model_label="llm:mock")
    apply_explicit_ai_label(draft)
    assert draft.body.count("本文由AI生成") == 1
    assert draft.extra["ai_label_applied"] is True
    assert draft.extra["platform_cite_ai"] is True


# D-052 第 1 项（D-045 方式反转）：原名 ``test_generate_injects_label_via_mock_client``，
# 原断言 marking.ok is True；夹具正文含「不含任何 AI 标识」，按 1c 重做判否定，现断言闸门拒。
# 中性正文仍放行由 ``…_neutral_body_d052`` 覆盖。
def test_generate_injects_label_via_mock_client_fixture_negation_blocked_d052(real_topic, tmp_path):
    q = passing_queue_for(tmp_path, real_topic)
    try:
        client = MockModelClient([_article_payload()])
        gen = ContentGenerationService(client=client, timezone="Asia/Shanghai")
        res = gen.generate(real_topic, ARTICLE, queue=q)
        assert res.ok and res.draft is not None
        assert res.draft.body.endswith(EXPLICIT_AI_LABEL)
        assert explicit_ai_label_in_text(res.draft.text_for_review())
        marking = check_publish_ai_marking(
            res.draft, trusted_record={"platform_cite_ai": True})
        assert marking.ok is False
        assert ALG_AI_LABEL_NEGATED in marking.codes
    finally:
        q.close()


def test_generate_injects_label_via_mock_client_neutral_body_d052(real_topic, tmp_path):
    q = passing_queue_for(tmp_path, real_topic)
    try:
        client = MockModelClient([_neutral_payload()])
        gen = ContentGenerationService(client=client, timezone="Asia/Shanghai")
        res = gen.generate(real_topic, ARTICLE, queue=q)
        assert res.ok and res.draft is not None
        assert res.draft.body.endswith(EXPLICIT_AI_LABEL)
        marking = check_publish_ai_marking(
            res.draft, trusted_record={"platform_cite_ai": True})
        assert marking.ok is True
    finally:
        q.close()


def _policy_before_after(payload):
    draft = draft_from_payload(ARTICLE, payload, topic={}, model_label="llm:mock")
    ctx = ReviewContext(
        content_id="t", content_type=ARTICLE, version=1, draft=draft,
        topic={"title": draft.title}, generation={"is_ai": True},
        extra={"ai_label_applied": False}, now="2026-11-22T06:04:00+08:00")
    before = policy_check(ctx)
    apply_explicit_ai_label(draft)
    ctx2 = ReviewContext(
        content_id="t", content_type=ARTICLE, version=1, draft=draft,
        topic={"title": draft.title}, generation={"is_ai": True},
        extra=draft.extra, now="2026-11-22T06:04:00+08:00")
    return before, policy_check(ctx2)


def test_policy_writes_platform_cite_ai_only_when_label_in_text_neutral_body_d052():
    before, after = _policy_before_after(_neutral_payload())
    assert before.data["platform_cite_ai"] is False
    assert after.data["ai_label_in_text"]
    assert after.data["platform_cite_ai"] is True
    assert after.data["ai_label_applied"] is True


# D-052 第 1 项（D-045 方式反转）：原名 ``test_policy_writes_platform_cite_ai_only_when_label_in_text``，
# 原断言注入后 ai_label_in_text 非空、platform_cite_ai is True；夹具正文含「不含任何 AI 标识」，
# 按 1c 重做判否定，现断言注入后记录侧仍拒（in_text 为空、platform_cite_ai False）。
def test_policy_fixture_negation_still_rejected_after_inject_d052():
    draft = draft_from_payload(ARTICLE, _article_payload(), topic={}, model_label="llm:mock")
    ctx = ReviewContext(
        content_id="t", content_type=ARTICLE, version=1, draft=draft,
        topic={"title": draft.title}, generation={"is_ai": True},
        extra={"ai_label_applied": False}, now="2026-11-22T06:04:00+08:00")
    before = policy_check(ctx)
    assert before.data["platform_cite_ai"] is False
    apply_explicit_ai_label(draft)
    ctx2 = ReviewContext(
        content_id="t", content_type=ARTICLE, version=1, draft=draft,
        topic={"title": draft.title}, generation={"is_ai": True},
        extra=draft.extra, now="2026-11-22T06:04:00+08:00")
    after = policy_check(ctx2)
    assert after.data["ai_label_in_text"] == ""
    assert after.data["platform_cite_ai"] is False
    assert after.data["ai_label_explicit_ok"] is False
