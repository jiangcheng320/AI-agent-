"""D-051 第 1b 项（负责人 14:59，依据测试报告 qa-cloud-2d55d73-report.md 5c4caa33…）。

口径：审核记录 ``ai_label_explicit_ok`` 与闸门 ``explicit_ai_label`` 共用
``algorithm_boundary.canonical_ai_label_in_body``——只认**正文**（不含标题）最后一段单独成段、
逐字的「本文由AI生成。」（全角句号、大写 AI）。闸门 ``ai_label_applied`` 须记录 applied 与
explicit_ok 均严格为 True；无 explicit_ok 键的旧记录按拒。

反例覆盖报告第五节 6 类授权外放行写法（S15 标题、S16 否定、S17 提及、S20 人工智能生成、
S08/T06 半角句号、S11 小写）与伪造记录 2 例，cq review 与流水线两条路径都测。
正例用 ``apply_explicit_ai_label`` 实际注入的标准末段。全部离线。
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

import ttauto.cli as cli
from content_quality import ReleaseGate
import content_quality.algorithm_boundary as ab
from content_quality.algorithm_boundary import check_publish_ai_marking
from content_quality.models import ReviewContext
from content_quality.policy_checker import check as policy_check
from ttauto.pipeline import ContentPipeline
from ttauto.writer import ARTICLE, ContentDraft
from ttauto.writer.service import EXPLICIT_AI_LABEL, apply_explicit_ai_label

NOW = "2026-11-22T06:04:00+08:00"
BASE = "云顶滑雪公园发布新赛季赛程，多项国际赛事落户。"
TITLE = "新赛季赛程发布"


# ---------------- 稿件变体 ----------------
def _std_draft():
    """正例：apply_explicit_ai_label 实际注入（不手写）。"""
    d = ContentDraft(ARTICLE, title=TITLE, body=BASE, extra={})
    assert apply_explicit_ai_label(d) is True
    return d


NEGATIVE_VARIANTS = {
    "S15_title_only": dict(title="本文由AI生成。" + TITLE, body=BASE),
    "S16_negation": dict(title=TITLE, body=BASE + "\n\n本文并非AI生成。"),
    "S17_mention": dict(title=TITLE, body=BASE + "\n\n业内正讨论AI生成内容的监管。"),
    "S20_rengongzhineng": dict(title=TITLE, body=BASE + "\n\n本文内容为人工智能生成。"),
    "S08_halfwidth_period": dict(title=TITLE, body=BASE + "\n\n本文由AI生成."),
    "S11_lowercase": dict(title=TITLE, body=BASE + "\n\n本文由ai生成。"),
    "fullwidth_AI": dict(title=TITLE, body=BASE + "\n\n本文由ＡＩ生成。"),
    "spaces": dict(title=TITLE, body=BASE + "\n\n本文由 AI 生成。"),
    "label_at_start": dict(title=TITLE, body="本文由AI生成。\n\n" + BASE),
    "label_inline_not_own_paragraph": dict(title=TITLE, body=BASE + "本文由AI生成。"),
    "label_in_quote": dict(title=TITLE, body=BASE + "\n\n> 本文由AI生成。"),
    "label_in_code_block": dict(title=TITLE, body=BASE + "\n\n```\n本文由AI生成。\n```"),
    "label_then_more_text": dict(title=TITLE, body=BASE + "\n\n本文由AI生成。\n\n补充说明。"),
}


def _neg_draft(name):
    v = NEGATIVE_VARIANTS[name]
    return ContentDraft(ARTICLE, title=v["title"], body=v["body"],
                        extra={"ai_label_applied": True, "platform_cite_ai": True})


# ---------------- 两条路径 ----------------
def _ctx_cq(draft):
    return ReviewContext(content_id="t", content_type=ARTICLE, version=1, draft=draft,
                         topic={"title": draft.title}, generation={"is_ai": True},
                         extra=cli._cq_review_extra(draft), now=NOW)


class _Capture:
    def __init__(self):
        self.ctx = None

    def review(self, ctx):
        self.ctx = ctx
        return "outcome"


def _ctx_pipeline(draft):
    cap = _Capture()
    fake = SimpleNamespace(task_budget=None, review=cap, config=SimpleNamespace(app=SimpleNamespace(mode="dry_run")),
                           timezone="Asia/Shanghai", now=NOW)
    ContentPipeline._run_review(fake, task_id="t", content_type=ARTICLE, draft=draft,
                                topic={"title": draft.title}, gen_meta={"is_ai": True},
                                readiness=None, requires_media=False)
    return cap.ctx


PATHS = {"cq_review": _ctx_cq, "pipeline": _ctx_pipeline}


class _Queue:
    def __init__(self, draft):
        self.task = SimpleNamespace(
            task_id="t-d051b", status="READY", trend_id=None, content_type="micro_post",
            payload={"content": {"title": draft.title, "body": draft.body,
                                 "content_type": "micro_post"}})

    def get_task(self, tid):  # noqa: ARG002
        return self.task


class _Recorder:
    def __init__(self, comp):
        self.comp = comp

    def latest_matching(self, content_id, sha):  # noqa: ARG002
        return {"compliance_results": dict(self.comp), "reviewer_results": {},
                "decision": "PASS", "content_sha256": sha}


def _gate_checks(draft, comp):
    gate = ReleaseGate(_Recorder(comp), timezone="Asia/Shanghai", task_queue=_Queue(draft))
    return {c.name: c for c in gate.check_by_task_id("t-d051b").checks}


# ---------------- 先核实：注入文本就是单独成段的标准原文 ----------------
def test_apply_explicit_ai_label_injects_canonical_last_paragraph():
    assert EXPLICIT_AI_LABEL == ab.CANONICAL_AI_LABEL == "本文由AI生成。"
    d = _std_draft()
    assert d.body == BASE + "\n\n" + "本文由AI生成。"
    assert ab.canonical_ai_label_in_body(d.body) == "本文由AI生成。"
    assert d.extra["ai_label_applied"] is True


# ---------------- 正例：两条路径，记录与闸门两项都为 true ----------------
@pytest.mark.parametrize("path", sorted(PATHS))
def test_standard_last_paragraph_record_and_gate_true(path):
    d = _std_draft()
    data = policy_check(PATHS[path](d)).data
    assert data["ai_label_applied"] is True
    assert data["ai_label_in_text"] == "本文由AI生成。"
    assert data["ai_label_explicit_ok"] is True
    checks = _gate_checks(d, data)
    assert checks["ai_label_applied"].ok is True
    assert checks["explicit_ai_label"].ok is True


# ---------------- 反例：6 类授权外写法 + 其他非标准写法，两条路径都拦 ----------------
@pytest.mark.parametrize("path", sorted(PATHS))
@pytest.mark.parametrize("variant", sorted(NEGATIVE_VARIANTS))
def test_non_canonical_label_blocked_both_paths(path, variant):
    d = _neg_draft(variant)
    data = policy_check(PATHS[path](d)).data
    assert data["ai_label_applied"] is True            # extra 严格 True 已透传
    assert data["ai_label_in_text"] == ""
    assert data["ai_label_explicit_ok"] is False
    assert data["platform_cite_ai"] is False
    checks = _gate_checks(d, data)
    assert checks["ai_label_applied"].ok is False
    assert checks["explicit_ai_label"].ok is False


@pytest.mark.parametrize("variant", sorted(NEGATIVE_VARIANTS))
def test_gate_explicit_label_check_uses_same_judgement(variant):
    v = NEGATIVE_VARIANTS[variant]
    res = check_publish_ai_marking({"title": v["title"], "body": v["body"]},
                                   trusted_record={"platform_cite_ai": True})
    assert res.ok is False
    assert ab.canonical_ai_label_in_body(v["body"]) == ""


def test_revised_to_halfwidth_and_rereviewed_blocked():
    """T06：审核通过后改成半角标识并重审 → 记录 explicit_ok=false，闸门拒。"""
    d = _std_draft()
    d.body = d.body.replace("本文由AI生成。", "本文由AI生成.")
    data = policy_check(_ctx_cq(d)).data
    assert data["ai_label_explicit_ok"] is False
    assert _gate_checks(d, data)["ai_label_applied"].ok is False


# ---------------- 伪造记录 2 例 + 非严格布尔 ----------------
@pytest.mark.parametrize("comp", [
    {"ai_label_required": True, "ai_label_applied": False, "ai_label_explicit_ok": True},   # 伪造 1
    {"ai_label_required": True, "ai_label_applied": True, "ai_label_explicit_ok": "false"},  # 伪造 2
    {"ai_label_required": True, "ai_label_applied": True, "ai_label_explicit_ok": "true"},
    {"ai_label_required": True, "ai_label_applied": "true", "ai_label_explicit_ok": True},
    {"ai_label_required": True, "ai_label_applied": 1, "ai_label_explicit_ok": 1},
    {"ai_label_required": True, "ai_label_applied": True},                                  # 旧记录
])
def test_forged_or_non_strict_record_rejected(comp):
    d = _std_draft()
    assert _gate_checks(d, comp)["ai_label_applied"].ok is False


def test_strict_true_record_accepted():
    d = _std_draft()
    comp = {"ai_label_required": True, "ai_label_applied": True, "ai_label_explicit_ok": True}
    assert _gate_checks(d, comp)["ai_label_applied"].ok is True
