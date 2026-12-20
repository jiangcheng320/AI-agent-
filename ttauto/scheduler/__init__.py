"""每日调度（阶段 3.5）：配额、运行时状态、运行器与 APScheduler 守护进程。

模块划分：
    * :mod:`ttauto.scheduler.quota`   —— 每日配额（目标）与持久化计数器（实际）、运行预算
    * :mod:`ttauto.scheduler.runtime` —— 实例互斥锁 / 心跳 / 停止标志 / 状态查询
    * :mod:`ttauto.scheduler.runner`  —— :class:`DailyRunner`：一次 dry_run 闭环
    * :mod:`ttauto.scheduler.daemon`  —— APScheduler 定时触发（每日 + 可选高频采集）
"""
from .daemon import JOB_COLLECT, JOB_DAILY, JOB_HEARTBEAT, JobTimeoutError, SchedulerDaemon
from .quota import (
    DailyCounters,
    DailyPlan,
    DailyQuota,
    RunBudget,
    SchedulerError,
    assign_content_types,
    build_daily_plan,
    compute_daily_counters,
    quota_from_config,
    quota_mismatch_warning,
)
from .runner import DailyRunner, RunReport, task_has_valid_content
from .runtime import AcquireResult, SchedulerState, new_owner_id, pid_alive

__all__ = [
    # 配额与计数
    "DailyQuota", "DailyPlan", "DailyCounters", "RunBudget", "SchedulerError",
    "quota_from_config", "quota_mismatch_warning", "assign_content_types",
    "compute_daily_counters", "build_daily_plan",
    # 运行时
    "SchedulerState", "AcquireResult", "pid_alive", "new_owner_id",
    # 运行器
    "DailyRunner", "RunReport", "task_has_valid_content",
    # 守护进程
    "SchedulerDaemon", "JobTimeoutError",
    "JOB_DAILY", "JOB_COLLECT", "JOB_HEARTBEAT",
]
