"""D-051 第 1 项：ai_label_applied 接线（cq review / 流水线 → policy_checker → 审核记录 → 闸门）。

根因（试写 /workspace/rehearsal/d050b 两篇）：审核记录与当前哈希是匹配上的（闸门「命中 v1 审核记录」），
但 cq review 与流水线构造 ReviewContext 时都没把稿件 extra.ai_label_applied 传进 ctx.extra，
而 policy_checker 只读 ctx.extra → 记录恒为 ai_label_applied=false，闸门该项拒绝。

口径（policy_checker 162–205 不变）：
* 正文有固定标识 + extra 严格 True → 记录 ai_label_applied=true、ai_label_explicit_ok=true，闸门该项通过；
* 只有 extra（正文无固定标识）→ 记录 explicit_ok=false + POLICY_AI_LABEL_NOT_IN_CONTENT，闸门该项拒绝；
* 只有正文（extra 无标记）→ 记录 ai_label_applied=false + POLICY_AI_LABEL_PENDING，闸门该项拒绝；
* extra 不是严格 True（"true"/1）→ 不透传。
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from content_quality import ReleaseGate
from content_quality.models import ReviewContext
from content_quality.policy_checker import check as policy_check
import ttauto.cli as cli
from ttauto.pipeline import ContentPipeline
from ttauto.writer import ARTICLE, ContentDraft

LABEL = "本文由AI生成。"
NOW = "2026-11-22T06:04:00+08:00"


def _draft(*, label: bool, extra_flag):
    body = "云顶滑雪公园发布新赛季赛程，多项国际赛事落户。"
    if label:
        body += "\n\n" + LABEL
    extra = {} if extra_flag is None else {"ai_label_applied": extra_flag}
    return ContentDraft(ARTICLE, title="新赛季赛程发布", body=body, extra=extra)


def _policy_data(draft, extra=None):
    """``extra`` 缺省时走 cq review 的真实构造（cli._cq_review_extra）。"""
    if extra is None:
        extra = cli._cq_review_extra(draft)
    ctx = ReviewContext(
        content_id="t", content_type=ARTICLE, version=1, draft=draft,
        topic={"title": draft.title}, generation={"is_ai": True},
        extra=extra, now=NOW)
    res = policy_check(ctx)
    codes = {f.code for f in list(res.findings) + list(getattr(res, "minors", []) or [])}
    return res.data, codes


class _Queue:
    def __init__(self, draft):
        self.task = SimpleNamespace(
            task_id="t-d051", status="READY", trend_id=None, content_type="micro_post",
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


def _gate_item(draft, comp):
    gate = ReleaseGate(_Recorder(comp), timezone="Asia/Shanghai", task_queue=_Queue(draft))
    res = gate.check_by_task_id("t-d051")
    return {c.name: c for c in res.checks}.get("ai_label_applied")


# ---------------- cq review 构造的 extra ----------------
def test_cq_review_extra_passes_strict_true_only():
    f = cli._cq_review_extra
    assert f(_draft(label=True, extra_flag=True)) == {"ai_label_applied": True}
    assert f(_draft(label=True, extra_flag=None)) == {}
    assert f(_draft(label=True, extra_flag="true")) == {}
    assert f(_draft(label=True, extra_flag=1)) == {}
    assert f(_draft(label=True, extra_flag=False)) == {}
    assert f(_draft(label=False, extra_flag=None), "IOError: x") == {
        "asset_load_error": "IOError: x"}


# ---------------- 正例：正文标识 + extra → 记录与闸门都为 true ----------------
def test_label_in_body_and_extra_record_and_gate_true():
    d = _draft(label=True, extra_flag=True)
    data, codes = _policy_data(d)
    assert data["ai_label_applied"] is True
    assert data["ai_label_in_text"]
    assert data["ai_label_explicit_ok"] is True
    assert data["platform_cite_ai"] is True
    assert "POLICY_AI_LABEL_PENDING" not in codes
    assert "POLICY_AI_LABEL_NOT_IN_CONTENT" not in codes
    item = _gate_item(d, data)
    assert item is not None and item.ok is True


# ---------------- 反例：只有 extra / 只有正文 → 仍拦 ----------------
def test_extra_only_without_body_label_still_blocked():
    d = _draft(label=False, extra_flag=True)
    data, codes = _policy_data(d, {"ai_label_applied": True})
    assert data["ai_label_applied"] is True          # 自报如实记录
    assert not data["ai_label_in_text"]
    assert data["ai_label_explicit_ok"] is False
    assert data["platform_cite_ai"] is False
    assert "POLICY_AI_LABEL_NOT_IN_CONTENT" in codes
    item = _gate_item(d, data)
    assert item is not None and item.ok is False     # D-051：闸门该项以 explicit_ok 为准


def test_body_only_without_extra_still_blocked():
    d = _draft(label=True, extra_flag=None)
    data, codes = _policy_data(d, {})
    assert data["ai_label_applied"] is False
    assert data["ai_label_explicit_ok"] is False
    assert "POLICY_AI_LABEL_PENDING" in codes
    item = _gate_item(d, data)
    assert item is not None and item.ok is False


def test_extra_non_bool_true_not_passed():
    """对照：非严格 True 时 policy 与 bcf27c5 一致（未标注）。"""
    d = _draft(label=True, extra_flag="true")
    data, codes = _policy_data(d, {})
    assert data["ai_label_applied"] is False
    assert "POLICY_AI_LABEL_PENDING" in codes


# ---------------- 闸门对旧记录（无 explicit_ok 键）：D-051 第 1b 项起按拒 ----------------
@pytest.mark.parametrize("applied", [True, False])
def test_gate_legacy_record_without_explicit_ok_rejected_d051_1b(applied):
    """D-051 第 1b 项（反转，原名 ``test_gate_legacy_record_without_explicit_ok_unchanged``）：
    没有 ai_label_explicit_ok 键的旧记录按拒处理（不放宽）。原参数 applied=True 的断言反转，
    applied=False 结论不变。"""
    d = _draft(label=True, extra_flag=True)
    item = _gate_item(d, {"ai_label_required": True, "ai_label_applied": applied})
    # D-051 1b：旧断言为 ``item.ok is applied``
    assert item is not None and item.ok is False


def test_gate_explicit_ok_false_overrides_self_report():
    d = _draft(label=True, extra_flag=True)
    item = _gate_item(d, {"ai_label_required": True, "ai_label_applied": True,
                          "ai_label_explicit_ok": False})
    assert item is not None and item.ok is False


# ---------------- 流水线 _run_review 同样透传 ----------------
class _CaptureReview:
    def __init__(self):
        self.ctx = None

    def review(self, ctx):
        self.ctx = ctx
        return "outcome"


def _pipeline_ctx(draft):
    cap = _CaptureReview()
    fake = SimpleNamespace(task_budget=None, review=cap, config=SimpleNamespace(app=SimpleNamespace(mode="dry_run")),
                           timezone="Asia/Shanghai", now=NOW)
    out = ContentPipeline._run_review(fake, task_id="t", content_type=ARTICLE, draft=draft,
                               topic={"title": draft.title}, gen_meta={"is_ai": True},
                               readiness=None, requires_media=False)
    assert out == "outcome"
    return cap.ctx


def test_pipeline_review_ctx_carries_ai_label_applied():
    ctx = _pipeline_ctx(_draft(label=True, extra_flag=True))
    assert ctx.extra.get("ai_label_applied") is True
    data = policy_check(ctx).data
    assert data["ai_label_explicit_ok"] is True


@pytest.mark.parametrize("flag", [None, False, "true", 1])
def test_pipeline_review_ctx_strict_true_only(flag):
    ctx = _pipeline_ctx(_draft(label=True, extra_flag=flag))
    assert "ai_label_applied" not in (ctx.extra or {})
