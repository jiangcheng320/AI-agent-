"""审核编排：把 9 个检查器、评分、自动修改、独立复审、审计串成一条链。

执行顺序不是随便排的，前一步失败就不必浪费后面的调用：

```
topic_gate ─┐
source_verifier ─┤
fact_checker ─┼→ quality_scorer → decide
originality ─┤                     │
title ───────┤                     ├─ REVISE → revision_engine → 版本+1 → 全链重跑
structure ───┤                     ├─ FAIL_CLOSED / REJECT → 直接出报告（淘汰）
policy ──────┤                     └─ PASS → (需要时) independent_reviewer → 出报告
media ───────┤
license ─────┘
```

两条不能违反的规则：

* **任何检查器抛异常 → ERROR → 不通过。** 本文件里没有任何"出错就当通过"的分支。
* **修改后必须全链重跑。** 旧版本的检查结果一律丢弃，不继承、不"部分复用"。
"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from ttauto.timeutil import now_iso

from . import (
    fact_checker,
    license_checker,
    media_checker,
    originality_checker,
    policy_checker,
    public_event_checker,
    quality_scorer,
    release_gate,
    revision_engine,
    source_verifier,
    structure_checker,
    title_checker,
    topic_gate,
)
from .config import (
    PURPOSE_REVISION,
    BudgetExceeded,
    ReviewBudget,
    ReviewConfig,
)
from .models import (
    CHECK_ERROR,
    DECISION_BLOCKED,
    DECISION_FAIL_CLOSED,
    DECISION_PASS,
    DECISION_REJECT,
    DECISION_REVISE,
    SEVERITY_BLOCKING,
    CheckResult,
    Finding,
    QualityScore,
    ReviewContext,
    ReviewDecision,
    ReviewRecord,
    compute_content_hash,
    decide,
)
from .ruleset import Ruleset, default_ruleset

logger = logging.getLogger("content_quality.orchestrator")

#: 检查器注册表：名字 → (函数, 是否需要 cfg 关键字)
CHECKERS = (
    ("topic_gate", topic_gate.check),
    ("source_verifier", source_verifier.check),
    ("fact_checker", fact_checker.check),
    ("originality_checker", originality_checker.check),
    ("title_checker", title_checker.check),
    ("structure_checker", structure_checker.check),
    ("policy_checker", policy_checker.check),
    ("public_event_checker", public_event_checker.check),
    ("media_checker", media_checker.check),
    ("license_checker", license_checker.check),
)


def _require_review_identity(ctx: ReviewContext, expected_hash: str) -> None:
    """Bind the review to the original content, not a caller-provided hash alone."""
    if (ctx.draft is None or ctx.content_sha256 != expected_hash
            or compute_content_hash(ctx.draft) != expected_hash):
        raise ValueError("REVIEW_CONTENT_IDENTITY_MISMATCH")


def _require_revision_identity(ctx: ReviewContext, expected_hash: str, rev: Any) -> None:
    """Reject inconsistent revision results before saving or re-reviewing a version."""
    _require_review_identity(ctx, expected_hash)
    if (type(rev.applied) is not bool or rev.old_sha256 != expected_hash
            or rev.new_draft is None or compute_content_hash(rev.new_draft) != rev.new_sha256
            or rev.applied != (rev.new_sha256 != expected_hash)
            or (rev.applied and rev.invalidates_previous_review is not True)):
        raise ValueError("REVISION_CONTENT_IDENTITY_MISMATCH")


def _resolve_second_review(decision: ReviewDecision, results: Dict[str, CheckResult],
                           score: QualityScore, *, high_risk: bool,
                           revision_round: int, pass_min: int) -> ReviewDecision:
    sec = results["independent_reviewer"]
    if sec.status != "PASS":
        # 冲突不取平均：取更保守的一方。
        # 这里传第一轮的**真实**判定，而不是写死 PASS——
        # 否则"第一轮说转人工、第二轮说通过"会被记成"PASS vs 通过"，
        # 冲突描述与实际不符。
        from .independent_reviewer import merge_conflict
        first_status = {"PASS": "PASS", "REVISE": "NEEDS_REVIEW",
                        "NEEDS_HUMAN": "NEEDS_REVIEW",
                        "FAIL_CLOSED": "FAIL",
                        "BLOCKED": "FAIL",
                        "REJECT": "FAIL"}.get(
                            decision.decision, "NEEDS_REVIEW")
        conflict = merge_conflict(
            CheckResult(checker="first", status=first_status),
            sec)
        sec.findings.extend(conflict)
    # A second opinion may tighten, but never upgrade, the first decision.
    if decision.decision != DECISION_PASS:
        return decision
    decision = decide(
        list(results.values()), score=score,
        high_risk=high_risk,
        revision_round=revision_round,
        revision_available=False,
        pass_min=pass_min)
    if decision.decision == DECISION_PASS and sec.status != "PASS":
        return ReviewDecision(
            DECISION_FAIL_CLOSED,
            reasons=["独立复审没有明确通过，按淘汰处理"],
            blocking_codes=["SECOND_REVIEW_NOT_PASSED"],
            revision_round=revision_round)
    return decision


@dataclass
class ReviewOutcome:
    record: ReviewRecord
    decision: ReviewDecision
    checks: Dict[str, CheckResult] = field(default_factory=dict)
    score: Optional[QualityScore] = None
    draft: Any = None
    version: int = 1
    sha256: str = ""
    revision: Optional[Dict[str, Any]] = None
    audit_path: str = ""

    @property
    def releases(self) -> bool:
        return self.decision.releases and self.record.completed

    def to_dict(self) -> Dict[str, Any]:
        return {
            "content_id": self.record.content_id,
            "content_type": self.record.content_type,
            "version": self.version,
            "sha256": self.sha256,
            "decision": self.decision.to_dict(),
            "score": self.score.to_dict() if self.score else {},
            "checks": {k: v.to_dict() for k, v in self.checks.items()},
            "record": self.record.to_dict(),
            "revision": self.revision,
            "audit_path": self.audit_path,
        }


class ReviewOrchestrator:
    """一次完整审核的执行者。"""

    def __init__(
        self,
        *,
        config: Optional[ReviewConfig] = None,
        ruleset: Optional[Ruleset] = None,
        recorder: Any = None,
        second_reviewer: Any = None,
        timezone: str = "Asia/Shanghai",
    ) -> None:
        self.config = config or ReviewConfig()
        self.ruleset = ruleset
        self.recorder = recorder
        self.second_reviewer = second_reviewer
        self.timezone = timezone
        self.gate = release_gate.ReleaseGate(recorder, timezone=timezone) \
            if recorder is not None else None

    # ------------------------------------------------------------------
    def _ruleset(self) -> Ruleset:
        if self.ruleset is not None:
            return self.ruleset
        return default_ruleset()

    def _run_checks(self, ctx: ReviewContext, *, checked_at: str
                    ) -> Dict[str, CheckResult]:
        results: Dict[str, CheckResult] = {}
        for name, fn in CHECKERS:
            try:
                kwargs: Dict[str, Any] = {}
                if name == "fact_checker":
                    kwargs["checked_at"] = checked_at
                results[name] = fn(ctx, config=self.config, **kwargs)
            except Exception as exc:  # 检查器崩了 = 不通过（§15）
                logger.exception("检查器异常 %s", name)
                results[name] = CheckResult.errored(
                    name, f"{type(exc).__name__}: {exc}")
        return results

    @staticmethod
    def _high_risk(results: Dict[str, CheckResult]) -> bool:
        policy = results.get("policy_checker")
        if policy is None:
            return True                       # 没有合规结果 → 按高风险处理
        if policy.status == CHECK_ERROR:
            return True
        return bool((policy.data or {}).get("high_risk"))

    # ------------------------------------------------------------------
    def _persist(self, record: ReviewRecord) -> str:
        """写一条审计记录。写不进去就抛 —— 由调用方转成 BLOCKED（§15）。"""
        if self.recorder is None:
            return ""
        entry = self.recorder.write(record)
        return entry.path

    @staticmethod
    def _fill_record(record: ReviewRecord, results: Dict[str, CheckResult],
                     score: QualityScore, decision: ReviewDecision,
                     reviewer_results: Dict[str, Any],
                     budget: ReviewBudget) -> None:
        """把本轮全部中间结论落到报告里（§14 要求逐项可查）。"""
        blocking = [f"{f.code}@{f.location}: {f.message}"
                    for r in results.values() for f in r.blocking_findings]
        if decision.decision != DECISION_PASS and not blocking:
            blocking = list(decision.reasons)

        record.checks = [r.to_dict() for r in results.values()]
        record.source_evidence = (results.get("source_verifier").data or {}).get(
            "source_evidence", {}) if results.get("source_verifier") else {}
        record.fact_check_results = (results.get("fact_checker").data or {}).get(
            "claims", []) if results.get("fact_checker") else []
        record.originality_results = dict(
            (results.get("originality_checker").data or {}))
        record.compliance_results = dict(
            (results.get("policy_checker").data or {}))
        record.media_results = dict((results.get("media_checker").data or {}))
        record.license_results = dict((results.get("license_checker").data or {}))
        record.quality_score = score.to_dict()
        record.reviewer_results = dict(reviewer_results or {})
        record.final_decision = decision.decision
        record.blocking_reasons = blocking
        record.model_calls = list(budget.calls)

    def _second_review_required(self, results: Dict[str, CheckResult],
                                score: QualityScore) -> bool:
        policy = str(getattr(self.config, "second_review_policy", "high_risk")).lower()
        if policy == "never":
            return False
        if policy == "always":
            return True
        if policy == "high_risk":
            return self._high_risk(results)
        if policy == "high_risk_or_low_score":
            return self._high_risk(results) or score.total < 90
        return self._high_risk(results)

    # ------------------------------------------------------------------
    def review(
        self,
        ctx: ReviewContext,
        *,
        budget: Optional[ReviewBudget] = None,
        revision_round: int = 0,
        allow_revision: bool = True,
    ) -> ReviewOutcome:
        budget = budget or self.config.new_budget()
        ctx.config = self.config
        ctx.budget = budget

        # ---- REVISE 时钟 ① ----
        # 判定时钟必须与检查器看到的"现在"同源。旧实现固定写系统时间：
        # 注入时钟时"判定用 T0、记录时间用真实现在"，两段判定用了两个现在。
        _ctx_now_raw = str(getattr(ctx, "now", "") or "").strip()
        checked_at = _ctx_now_raw or now_iso(self.timezone)
        started_at = time.perf_counter()
        started_version = int(ctx.version or 1)
        record = ReviewRecord(
            content_id=ctx.content_id,
            content_type=ctx.content_type,
            version=started_version,
            input_revision_id=ctx.input_revision_id,
            content_sha256=ctx.content_sha256,
            prompt_version=str((ctx.generation or {}).get("prompt_version") or ""),
            model_version=str((ctx.generation or {}).get("model") or ""),
            ruleset_version="",
            review_time=checked_at,
            revision_round=revision_round,
        )

        try:
            _require_review_identity(ctx, record.content_sha256)
            # 规则集解析必须在保护块内：规则库损坏属于"审核跑不起来"，
            # 必须落成 BLOCKED 报告，而不是把异常抛给上层被当成"没问题"（§15）。
            ctx.ruleset = self._ruleset()
            record.ruleset_version = getattr(ctx.ruleset, "version", "")

            results = self._run_checks(ctx, checked_at=checked_at)
            score = quality_scorer.score(ctx, results, config=self.config)
            _require_review_identity(ctx, record.content_sha256)
            high_risk = self._high_risk(results)

            max_rounds = int(getattr(self.config, "max_revision_rounds", 2) or 0)
            decision = decide(
                list(results.values()), score=score, high_risk=high_risk,
                revision_round=revision_round,
                revision_available=allow_revision and revision_round < max_rounds,
                pass_min=int(getattr(self.config, 'score_pass_min', 90) or 90),
            )

            revision_payload: Optional[Dict[str, Any]] = None

            # ---- 自动修改 → 版本 +1 → 全链重跑 ----
            if decision.decision == DECISION_REVISE and allow_revision \
                    and revision_round < max_rounds:
                issues = revision_engine.plan(ctx, results)
                if issues and budget.can_call(PURPOSE_REVISION):
                    rev = revision_engine.apply(ctx, issues)
                    _require_revision_identity(ctx, record.content_sha256, rev)
                    budget.record(
                        PURPOSE_REVISION,
                        model=str((ctx.generation or {}).get("model") or ""),
                        provider=str((ctx.generation or {}).get("provider") or ""),
                        simulated=True,
                        note=f"本地规则改写，未调用模型；issues={len(issues)}",
                    )
                    revision_payload = rev.to_dict()
                    if rev.applied and rev.new_draft is not None:
                        # 被退回的这一版也要单独留档。否则审计里只看得到最终版，
                        # 事后无法回答"这条内容被退回过几次、每次因为什么"（§14）。
                        record.elapsed_ms = int(
                            (time.perf_counter() - started_at) * 1000)
                        self._fill_record(
                            record, results, score, decision,
                            {"required": False,
                             "skipped": "本轮判定为退回修改，尚未进入独立复审"},
                            budget)
                        record.completed = True
                        try:
                            self._persist(record)
                        except Exception as exc:      # 写不进审计 = 不能放行
                            logger.exception("写退回版本审计失败")
                            record.completed = False
                            record.final_decision = DECISION_BLOCKED
                            record.blocking_reasons.append(
                                f"AUDIT_WRITE_FAILED: {type(exc).__name__}: {exc}")
                            return ReviewOutcome(
                                record=record,
                                decision=ReviewDecision(
                                    DECISION_BLOCKED,
                                    reasons=["退回版本的审计记录写入失败，审核链不可信"],
                                    needs_human=True,
                                    revision_round=revision_round),
                                checks=results, score=score, draft=ctx.draft,
                                version=started_version,
                                sha256=ctx.content_sha256,
                                revision=revision_payload)

                        new_ctx = ReviewContext(
                            content_id=ctx.content_id,
                            content_type=ctx.content_type,
                            version=started_version + 1,
                            draft=rev.new_draft,
                            input_revision_id=ctx.input_revision_id,
                            topic=ctx.topic,
                            generation=ctx.generation,
                            assets=ctx.assets,
                            media_required=ctx.media_required,
                            media_ready=ctx.media_ready,
                            ruleset=ctx.ruleset,
                            config=self.config,
                            budget=budget,
                            mode=ctx.mode,
                            timezone=ctx.timezone,
                            requires_image=ctx.requires_image,
                            requires_video=ctx.requires_video,
                            content_sha256=rev.new_sha256,
                            extra=dict(ctx.extra or {}),
                            history_fingerprints=list(ctx.history_fingerprints or []),
                            # ---- REVISE 时钟 ② ----
                            # 旧实现漏了这个字段：round1/2 的 ctx.now 变回 ""，
                            # 检查器于是回到系统时间 —— round0 FRESH、round1-2 STALE
                            # 的非预期翻转就是这么来的。上下文必须逐轮继承。
                            now=getattr(ctx, "now", ""),
                            # D-052 第 2 项：视觉后端逐轮继承（未配置仍为 None）
                            vision=getattr(ctx, "vision", None),
                        )
                        nxt = self.review(
                            new_ctx, budget=budget,
                            revision_round=revision_round + 1,
                            allow_revision=allow_revision,
                        )
                        nxt.revision = {"previous": revision_payload,
                                        "note": "修改后已全链重跑，旧结论作废"}
                        return nxt

            # REVISE 但拿不出"可安全自动修改"的问题（或轮次/预算已用尽）
            # → V4.0 自动淘汰，不转人工。停在 REVISE 会让人误以为系统会自己改好。
            if decision.decision == DECISION_REVISE:
                decision = ReviewDecision(
                    DECISION_FAIL_CLOSED,
                    reasons=["需要修改，但剩余问题无法安全自动修复"
                             "（涉及补内容/换素材/改事实，自动改就等于编造），按淘汰处理"]
                            # V4.2-A.4 / N-2：不再 [:5] 截断 —— 淘汰理由必须完整
                            + list(decision.reasons),
                    blocking_codes=list(decision.blocking_codes),
                    revision_round=revision_round)

            # ---- 第二模型独立复审 ----
            reviewer_results: Dict[str, Any] = {"required": False}
            second_required = self._second_review_required(results, score)
            reviewer_results["required"] = second_required
            policy = str(getattr(self.config, "second_review_policy", "high_risk")).lower()
            # ``always`` 就应该真的"每次都跑"：原实现只在第一轮 PASS/REVISE 时触发，
            # 导致第一轮判 NEEDS_HUMAN/REJECT 的内容**永远拿不到第二意见**
            # （V3.3 §二 实测踩到：5 条测试里 3 条复审根本没执行）。
            # 第一轮已经是 BLOCKED（审核链本身不可信）或 FAIL_CLOSED（已淘汰）时
            # 不跑——那时复审也没有意义。
            run_second = second_required and (
                decision.decision in (DECISION_PASS, DECISION_REVISE)
                or (policy == "always" and decision.decision not in (
                    "BLOCKED", DECISION_FAIL_CLOSED)))
            if run_second:
                if self.second_reviewer is None or not getattr(
                        self.second_reviewer, "available", False):
                    reason = getattr(self.second_reviewer, "unavailable_reason",
                                     lambda: "未配置第二模型")( )
                    results["independent_reviewer"] = CheckResult(
                        checker="independent_reviewer", status="ERROR",
                        error=f"SECOND_REVIEW_UNAVAILABLE: {reason}",
                        findings=[Finding(
                            code="SECOND_REVIEW_UNAVAILABLE",
                            message=f"需要独立复审但第二模型不可用：{reason}",
                            severity=SEVERITY_BLOCKING, location="review",
                            suggestion="配置不同模型，或转人工复审",
                            basis="§11：不得假装完成了第二模型审核",
                            checker="independent_reviewer")],
                        data={"available": False})
                    reviewer_results["available"] = False
                    reviewer_results["reason"] = reason
                    decision = decide(
                        list(results.values()), score=score, high_risk=high_risk,
                        revision_round=revision_round, revision_available=False,
                        pass_min=int(getattr(self.config, 'score_pass_min', 90) or 90))
                else:
                    sec = self.second_reviewer.review(ctx, budget=budget)
                    results["independent_reviewer"] = sec
                    reviewer_results.update(sec.data.get("second_review") or {})
                    reviewer_results["available"] = sec.data.get("available") is True
                    reviewer_results["simulated"] = sec.data.get("simulated")
                    decision = _resolve_second_review(
                        decision, results, score, high_risk=high_risk,
                        revision_round=revision_round,
                        pass_min=int(getattr(self.config, 'score_pass_min', 90) or 90))

            _require_review_identity(ctx, record.content_sha256)
            # ---- 记录 ----
            # 硬闸门失败时先把分数置零，**再**写报告。顺序反了就会出现
            # 报告上写着"总分 92、判定 REJECT"的怪象，读者会以为是阈值问题（§10）。
            if decision.decision == DECISION_REJECT:
                quality_scorer.veto(score, decision.blocking_codes)

            record.elapsed_ms = int((time.perf_counter() - started_at) * 1000)
            self._fill_record(record, results, score, decision,
                              reviewer_results, budget)
            record.completed = True

            audit_path = ""
            if self.recorder is not None:
                try:
                    audit_path = self._persist(record)
                except Exception as exc:      # 写不进审计 = 不能放行
                    logger.exception("写审核审计失败")
                    record.completed = False
                    record.final_decision = DECISION_BLOCKED
                    record.blocking_reasons.append(
                        f"AUDIT_WRITE_FAILED: {type(exc).__name__}: {exc}")
                    # 返回的判定也必须一起改。只把 record 改成 BLOCKED 而 decision
                    # 仍是 PASS，调用方读 decision 就会放行 —— 两份结论必须一致。
                    decision = ReviewDecision(
                        DECISION_BLOCKED,
                        reasons=["审核审计写入失败，审核链不可信"]
                                # V4.2-A.4 / N-2：完整保留，不 [:3] 截断
                                + list(decision.reasons),
                        blocking_codes=["AUDIT_WRITE_FAILED"],
                        needs_human=True, revision_round=revision_round)

            return ReviewOutcome(
                record=record, decision=decision, checks=results, score=score,
                draft=ctx.draft, version=started_version,
                sha256=ctx.content_sha256, revision=revision_payload,
                audit_path=audit_path)

        except BudgetExceeded as exc:
            record.completed = False
            record.final_decision = DECISION_BLOCKED
            record.blocking_reasons.append(f"BUDGET_EXCEEDED: {exc}")
            return ReviewOutcome(
                record=record,
                decision=ReviewDecision(DECISION_BLOCKED, reasons=[str(exc)],
                                        needs_human=True),
                checks={}, score=None, draft=ctx.draft,
                version=started_version, sha256=ctx.content_sha256)
        except Exception as exc:                  # 任何异常都不得放行
            logger.exception("审核流程异常")
            record.completed = False
            record.final_decision = DECISION_BLOCKED
            record.blocking_reasons.append(
                f"REVIEW_EXCEPTION: {type(exc).__name__}: {exc}")
            record.interrupted_reason = f"{type(exc).__name__}: {exc}"
            return ReviewOutcome(
                record=record,
                decision=ReviewDecision(DECISION_BLOCKED,
                                        reasons=[record.interrupted_reason],
                                        needs_human=True),
                checks={}, score=None, draft=ctx.draft,
                version=started_version, sha256=ctx.content_sha256)


def resolve_content_type(task: Any) -> str:
    """判定体裁：先看列，再看 payload。

    两者都取不到时返回空串 —— **绝不允许默认成"不需要素材"的体裁**
    （那正是 R-02 那个缺陷的形态）。
    """
    ct = str(getattr(task, "content_type", "") or "").strip()
    if ct:
        return ct
    payload = getattr(task, "payload", None) or {}
    content = payload.get("content") or {}
    ct = str(content.get("content_type") or "").strip()
    if ct:
        return ct
    ct = str(payload.get("content_type") or "").strip()
    return ct


__all__ = ["ReviewOrchestrator", "ReviewOutcome", "resolve_content_type", "CHECKERS"]
