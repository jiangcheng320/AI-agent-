"""V3.2 内容审核与质量控制中心。

对外只暴露两类入口：

**审核**
    :func:`review_content` —— 传一个 :class:`ReviewContext`，拿回 :class:`ReviewOutcome`。
    内部把 10 个检查器、评分、自动修改、独立复审、审计全部串好。

**放行**
    :class:`ReleaseGate` —— 发布前必须重新执行；**不采信数据库里的旧 READY**。

模块清单（与指令 §2 的 14 个组件一一对应）::

    topic_gate            选题审核（§3）
    source_verifier       来源与证据核验（§4 支撑）
    fact_checker          事实核验（§4）
    originality_checker   原创性与重复（§5）
    title_checker         标题（§6）
    structure_checker     结构与阅读体验（§7）
    policy_checker        合规与风险（§8）
    public_event_checker  公共事件与人员指控核实（§8b，V4.1.2 / F-04）
    media_checker         素材技术质量（§9）
    license_checker       版权与许可（§9）
    quality_scorer        100 分制评分（§10）
    revision_engine       自动修改（§12）
    independent_reviewer  多模型独立复审（§11）
    release_gate          放行闸门（§13）
    audit_recorder        审核证据与审计（§14）
    orchestrator          ——— 把上面这些串起来（§2 的"编排"职责）
"""
from __future__ import annotations

from typing import Any, Dict, Optional

from .audit_recorder import AuditRecorder
from .config import (
    SCORE_LABELS,
    SCORE_WEIGHTS,
    BudgetExceeded,
    ReviewBudget,
    ReviewConfig,
)
from .fact_checker import build_evidence_text
from .independent_reviewer import SecondReviewer
from .models import (
    CHECK_ERROR,
    CHECK_FAIL,
    CHECK_NEEDS_REVIEW,
    CHECK_NOT_APPLICABLE,
    CHECK_PASS,
    DECISION_BLOCKED,
    DECISION_FAIL_CLOSED,
    DECISION_NEEDS_HUMAN,
    DECISION_PASS,
    DECISION_REJECT,
    DECISION_REVISE,
    FACT_CONTRADICTED,
    FACT_NOT_APPLICABLE,
    FACT_OUTDATED,
    FACT_PARTIALLY_VERIFIED,
    FACT_UNVERIFIED,
    FACT_VERIFIED,
    SEVERITY_BLOCKING,
    SEVERITY_INFO,
    SEVERITY_MAJOR,
    SEVERITY_MINOR,
    CheckResult,
    ClaimResult,
    Finding,
    QualityScore,
    ReviewContext,
    ReviewDecision,
    ReviewRecord,
    ScoreItem,
    compute_content_hash,
    decide,
)
from .orchestrator import (
    CHECKERS,
    ReviewOrchestrator,
    ReviewOutcome,
    resolve_content_type,
)
from .quality_metrics import (
    DailyQualityReport,
    Metric,
    build_daily_report,
)
from .release_gate import (
    DISPLAY_REASON_LIMIT,
    GateCheck,
    GateResult,
    ReleaseBlockedError,
    ReleaseGate,
    format_reasons,
)
from .ruleset import (
    RULESET_VERSION,
    Ruleset,
    RulesetError,
    default_ruleset,
    load_ruleset,
)

__version__ = "3.2.0"


def review_content(
    ctx: ReviewContext,
    *,
    orchestrator: Optional[ReviewOrchestrator] = None,
    budget: Optional[ReviewBudget] = None,
    recorder: Optional[AuditRecorder] = None,
    config: Optional[ReviewConfig] = None,
    second_reviewer: Any = None,
    timezone: str = "Asia/Shanghai",
) -> ReviewOutcome:
    """一站式审核入口。

    不传 ``orchestrator`` 时会用默认配置新建一个（不写审计文件）；
    生产路径请显式传入带 ``recorder`` 的编排器，否则审核记录不会落盘（§14）。
    """
    orch = orchestrator
    if orch is None:
        orch = ReviewOrchestrator(
            config=config or ReviewConfig(),
            recorder=recorder,
            second_reviewer=second_reviewer,
            timezone=timezone,
        )
    return orch.review(ctx, budget=budget)


__all__ = [
    "__version__",
    "review_content",
    # 编排
    "ReviewOrchestrator", "ReviewOutcome", "CHECKERS", "resolve_content_type",
    # 数据结构
    "Finding", "CheckResult", "ClaimResult", "ScoreItem", "QualityScore",
    "ReviewContext", "ReviewDecision", "ReviewRecord",
    "compute_content_hash", "decide",
    # 配置
    "ReviewConfig", "ReviewBudget", "BudgetExceeded",
    "SCORE_WEIGHTS", "SCORE_LABELS",
    # 规则库
    "Ruleset", "RulesetError", "load_ruleset", "default_ruleset", "RULESET_VERSION",
    # 审计与闸门
    "AuditRecorder", "ReleaseGate", "GateResult", "GateCheck",
    "ReleaseBlockedError",
    # V4.2-A.4 / N-2：完整拒绝原因 vs 界面摘要
    "format_reasons", "DISPLAY_REASON_LIMIT",
    # 复审
    "SecondReviewer",
    # 日报（§16）
    "build_daily_report", "DailyQualityReport", "Metric",
    # 工具
    "build_evidence_text",
    # 常量
    "CHECK_PASS", "CHECK_FAIL", "CHECK_NEEDS_REVIEW", "CHECK_NOT_APPLICABLE",
    "CHECK_ERROR",
    "DECISION_PASS", "DECISION_REVISE", "DECISION_REJECT",
    "DECISION_NEEDS_HUMAN", "DECISION_BLOCKED", "DECISION_FAIL_CLOSED",
    "SEVERITY_BLOCKING", "SEVERITY_MAJOR", "SEVERITY_MINOR", "SEVERITY_INFO",
    "FACT_VERIFIED", "FACT_PARTIALLY_VERIFIED", "FACT_UNVERIFIED",
    "FACT_CONTRADICTED", "FACT_OUTDATED", "FACT_NOT_APPLICABLE",
]
