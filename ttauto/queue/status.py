"""任务状态与状态转换规则。

状态机（见 DECISIONS.md D-008）：

    COLLECTED → SELECTED → CONTENT_GENERATED → QUALITY_PASSED → READY
    READY → RUNNING → PUBLISHING → PUBLISHED
    RUNNING → READY | FAILED | BLOCKED | UNKNOWN
    PUBLISHING → PUBLISHED | FAILED | UNKNOWN
    FAILED → READY | BLOCKED        （有限重试路径）
    BLOCKED → READY                 （阻塞解除后）

硬约束：
    * 只有 PUBLISHING 可以直接转到 PUBLISHED。
    * UNKNOWN 是终态，禁止自动流转；只有人工显式确认才能回到 READY。
"""
from __future__ import annotations

COLLECTED = "COLLECTED"
SELECTED = "SELECTED"
CONTENT_GENERATED = "CONTENT_GENERATED"
QUALITY_PASSED = "QUALITY_PASSED"
READY = "READY"
RUNNING = "RUNNING"
PUBLISHING = "PUBLISHING"
PUBLISHED = "PUBLISHED"
FAILED = "FAILED"
BLOCKED = "BLOCKED"
UNKNOWN = "UNKNOWN"

# ---- V3.2 审核阶段状态（D-028，加性扩展，不改变既有链路）----
TOPIC_REVIEW = "TOPIC_REVIEW"
GENERATING = "GENERATING"
FACT_CHECKING = "FACT_CHECKING"
QUALITY_CHECKING = "QUALITY_CHECKING"
COMPLIANCE_CHECKING = "COMPLIANCE_CHECKING"
MEDIA_CHECKING = "MEDIA_CHECKING"
SECOND_REVIEW = "SECOND_REVIEW"
REVISION_REQUIRED = "REVISION_REQUIRED"
NEEDS_HUMAN = "NEEDS_HUMAN"
REJECTED = "REJECTED"
#: V4.0 全自动合规：不确定 / 高风险 / 无法核验 / 无法安全自动修复 → 自动淘汰。
#: 终态，禁止自动流转（与 REJECTED 同级）。
FAIL_CLOSED = "FAIL_CLOSED"

TASK_STATUSES = (
    COLLECTED,
    SELECTED,
    CONTENT_GENERATED,
    QUALITY_PASSED,
    READY,
    RUNNING,
    PUBLISHING,
    PUBLISHED,
    FAILED,
    BLOCKED,
    UNKNOWN,
    # V3.2
    TOPIC_REVIEW,
    GENERATING,
    FACT_CHECKING,
    QUALITY_CHECKING,
    COMPLIANCE_CHECKING,
    MEDIA_CHECKING,
    SECOND_REVIEW,
    REVISION_REQUIRED,
    NEEDS_HUMAN,
    REJECTED,
    FAIL_CLOSED,
)

#: 终态：进了就不许自动流转。REJECTED 防止"驳回后又被自动重试"；
#: FAIL_CLOSED（V4.0）防止"不确定被自动重试成通过"。
TERMINAL_STATUSES = frozenset({PUBLISHED, REJECTED, FAIL_CLOSED})

#: V3.2 审核链路（供报告与 CLI 展示）
REVIEW_STAGES = (TOPIC_REVIEW, FACT_CHECKING, QUALITY_CHECKING,
                 COMPLIANCE_CHECKING, MEDIA_CHECKING, SECOND_REVIEW)

#: 需要人工介入的状态
HUMAN_STATUSES = frozenset({NEEDS_HUMAN, UNKNOWN})

#: 允许的自动状态转换
ALLOWED_TRANSITIONS: dict[str, frozenset[str]] = {
    COLLECTED: frozenset({SELECTED, TOPIC_REVIEW, FAILED, BLOCKED}),
    SELECTED: frozenset({CONTENT_GENERATED, GENERATING, FAILED, BLOCKED}),
    CONTENT_GENERATED: frozenset({QUALITY_PASSED, FACT_CHECKING, FAILED, BLOCKED,
                                  NEEDS_HUMAN, REJECTED, FAIL_CLOSED}),
    QUALITY_PASSED: frozenset({READY, FAILED, BLOCKED, NEEDS_HUMAN, REJECTED,
                               FAIL_CLOSED}),
    READY: frozenset({RUNNING, FAILED, BLOCKED}),
    RUNNING: frozenset({PUBLISHING, READY, FAILED, BLOCKED, UNKNOWN}),
    PUBLISHING: frozenset({PUBLISHED, FAILED, UNKNOWN}),
    PUBLISHED: frozenset(),
    FAILED: frozenset({READY, BLOCKED, REJECTED}),
    BLOCKED: frozenset({READY, REJECTED}),
    # UNKNOWN 只能通过人工确认（update_status(..., confirm_unknown=True)）回到 READY
    UNKNOWN: frozenset(),
    # ---- V3.2 审核链路 ----
    TOPIC_REVIEW: frozenset({GENERATING, NEEDS_HUMAN, REJECTED, FAILED, BLOCKED}),
    GENERATING: frozenset({FACT_CHECKING, FAILED, BLOCKED}),
    FACT_CHECKING: frozenset({QUALITY_CHECKING, NEEDS_HUMAN, REJECTED, FAILED, BLOCKED}),
    QUALITY_CHECKING: frozenset({COMPLIANCE_CHECKING, REVISION_REQUIRED,
                                 NEEDS_HUMAN, REJECTED, FAILED, BLOCKED}),
    COMPLIANCE_CHECKING: frozenset({MEDIA_CHECKING, NEEDS_HUMAN, REJECTED,
                                    FAILED, BLOCKED}),
    MEDIA_CHECKING: frozenset({SECOND_REVIEW, QUALITY_PASSED, REVISION_REQUIRED,
                               NEEDS_HUMAN, REJECTED, BLOCKED}),
    SECOND_REVIEW: frozenset({QUALITY_PASSED, NEEDS_HUMAN, REVISION_REQUIRED,
                              REJECTED, BLOCKED}),
    REVISION_REQUIRED: frozenset({GENERATING, FACT_CHECKING, NEEDS_HUMAN,
                                  REJECTED, BLOCKED}),
    # 人工处理完之后可以继续推进，也可以直接驳回 / 淘汰
    NEEDS_HUMAN: frozenset({QUALITY_PASSED, READY, GENERATING, REVISION_REQUIRED,
                            REJECTED, BLOCKED, FAIL_CLOSED}),
    # REJECTED 是终态：留空，任何自动流转都会被拒绝
    REJECTED: frozenset(),
    # FAIL_CLOSED（V4.0）是终态：留空，禁止自动流转（不确定即淘汰，不许自动重试）
    FAIL_CLOSED: frozenset(),
}

#: 处于这些状态的任务，若进程中断需要恢复
INTERRUPTIBLE_STATUSES = frozenset({RUNNING, PUBLISHING})


class TaskStatusError(Exception):
    """非法状态。"""


class InvalidTransitionError(TaskStatusError):
    """不允许的状态转换。"""


def validate_status(status: str) -> str:
    s = (status or "").strip().upper()
    if s not in TASK_STATUSES:
        raise TaskStatusError(f"未知任务状态：{status!r}，允许值 {TASK_STATUSES}")
    return s


def can_transition(current: str, target: str) -> bool:
    """判断是否允许从 current 转到 target（同状态视为“无变化”，返回 False）。"""
    cur = validate_status(current)
    tgt = validate_status(target)
    if cur == tgt:
        return False
    return tgt in ALLOWED_TRANSITIONS[cur]


def assert_transition(current: str, target: str, *, confirm_unknown: bool = False) -> str:
    """校验转换，返回规范化后的目标状态；非法时抛 InvalidTransitionError。"""
    cur = validate_status(current)
    tgt = validate_status(target)

    if cur == tgt:
        return tgt

    if cur == UNKNOWN and tgt == READY:
        if not confirm_unknown:
            raise InvalidTransitionError(
                "UNKNOWN 任务禁止自动重试，必须由人工确认（confirm_unknown=True）后才能回到 READY"
            )
        return tgt

    if tgt not in ALLOWED_TRANSITIONS[cur]:
        raise InvalidTransitionError(f"非法状态转换：{cur} → {tgt}")
    return tgt
