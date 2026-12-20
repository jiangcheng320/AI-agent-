"""每日运行器：一次受控的「采集 → 生成 → 校验 → 素材 → 持久化 → 报告」闭环。

原则（对应阶段 3.5 需求第三、四、五节）：

* **复用优先**：已有有效文案的任务不会再次调用模型（``generation_reused``）。
* **预算硬闸门**：达到 ``max_model_calls_per_run`` 立即停止，绝不无限生成。
* **缺口驱动**：只为配额缺口挑选新热点；热点不够时如实报告缺额，不造假。
* **绝不发布**：本阶段 ``real_publish_executed`` 恒为 ``False``；发布通道未验证时
  连真实发布器都不会被调用。
* **状态安全**：复用阶段 2 状态机与阶段 3 的校验/授权闸门，不做任何绕过。
"""
from __future__ import annotations

import logging
import uuid
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Optional, Sequence

from ..media import MediaService
from ..pipeline import ContentPipeline, PipelineOutcome
from ..publisher import DryRunPublisher, ToutiaoPublisher, get_publisher
from ..queue import COLLECTED, FAILED, QUALITY_PASSED, READY, SELECTED, TaskQueue
from ..timeutil import now, now_iso
from ..writer import CONTENT_TYPES
from ..writer.service import ContentGenerationService
from .quota import (
    DailyCounters,
    DailyQuota,
    RunBudget,
    compute_daily_counters,
    publish_daily_cap_from_config,
    quota_mismatch_warning,
)
from .runtime import SchedulerState
from .fulfillment import fulfillment_summary, fulfillment_actions
from .run_limits import effective_run_limit

logger = logging.getLogger("ttauto.scheduler.runner")


def build_review_orchestrator(config: Any, timezone: str) -> Optional[Any]:
    """Shared by manual generation and scheduled production. Never swallow setup errors."""
    qual = getattr(config, "quality", None)
    if qual is None or not getattr(qual, "enabled", False):
        return None
    from content_quality import AuditRecorder, ReviewOrchestrator
    from ..paths import resolve_project_path

    audit_dir = resolve_project_path(getattr(qual, "audit_dir", "data/review"))
    recorder = AuditRecorder(audit_dir, timezone=timezone)
    return ReviewOrchestrator(
        config=qual.to_review_config(),
        recorder=recorder,
        second_reviewer=None,          # 未配置第二模型 → 高风险内容会被拦下并标 UNAVAILABLE
        timezone=timezone,
    )


@dataclass
class RunReport:
    """一次调度的完整结果（可直接序列化成 JSON / Markdown 报告）。"""

    run_id: str
    mode: str
    timezone: str
    trigger: str
    started_at: str
    finished_at: str = ""
    collector: Optional[Dict[str, Any]] = None
    counters_before: Dict[str, Any] = field(default_factory=dict)
    counters_after: Dict[str, Any] = field(default_factory=dict)
    budget: Dict[str, Any] = field(default_factory=dict)
    outcomes: List[Dict[str, Any]] = field(default_factory=list)
    model_calls: int = 0
    generated_ok: int = 0
    #: 本次运行中**模型调用失败**的条数（拿不到可用文案），不含质量拦截
    generated_failed: int = 0
    #: 本次运行中**内容质量被拦截**的条数（模型成功，但校验不通过）
    quality_blocked: int = 0
    #: 拦截原因按校验错误码聚合
    blocked_by_code: Dict[str, int] = field(default_factory=dict)
    generation_reused: int = 0
    quality_passed: int = 0
    media_available: int = 0
    media_blocked: int = 0
    #: 全库仍处授权不放行状态的素材份数（存量告警，与 media_blocked 口径不同）
    media_rights_pool: int = 0
    #: 全库状态 UNKNOWN、必须先核实的任务数
    publish_unknown: int = 0
    quota: Dict[str, int] = field(default_factory=dict)
    quota_completion: Dict[str, Dict[str, int]] = field(default_factory=dict)
    # Actual generation and current READY shortfalls, for requested types only.
    fulfillment: Dict[str, Dict[str, int]] = field(default_factory=dict)
    publish_channel: str = "BLOCKED"
    #: 每日真实发布硬上限（全体裁共用）与当日已用/剩余额度
    publish_daily_cap: int = 10
    published_today: int = 0
    publish_cap_remaining: int = 10
    real_publish_executed: bool = False
    skipped: Dict[str, int] = field(default_factory=dict)
    failures: List[str] = field(default_factory=list)
    next_actions: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)
    recover: Dict[str, int] = field(default_factory=dict)
    aborted: bool = False
    abort_reason: str = ""
    quota_satisfied: bool = False
    collector_enabled: bool = False
    worker_id: str = ""
    #: V3.2 审核统计（与"发布成功"完全分开，§16 明确不得混同）
    review_enabled: bool = False
    review_pass: int = 0
    review_reject: int = 0
    review_needs_human: int = 0
    # 包含 FAIL_CLOSED、未完成及异常审核；NEEDS_HUMAN 单独统计。
    review_blocked: int = 0
    review_not_run: int = 0
    #: V4.1.2 选题审核统计（审不过的任务不会进入生成）
    topic_review_pass: int = 0
    topic_review_blocked: List[Dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def task_has_valid_content(task: Any, content_type: str) -> bool:
    """该任务是否已有「同一体裁且生成成功」的文案（用于避免重复调用模型）。"""
    payload = getattr(task, "payload", None) or {}
    content = payload.get("content") or {}
    gen = payload.get("generation") or {}
    if not isinstance(content, dict) or not isinstance(gen, dict):
        return False
    if str(content.get("content_type") or "") != content_type:
        return False
    if not gen.get("ok"):
        return False
    return bool(str(content.get("body") or "").strip())


class RunOwnershipLost(RuntimeError):
    """A run must stop before its next protected stage."""


class DailyRunner:
    """把一次调度运行串起来。"""

    def __init__(
        self,
        config: Any,
        queue: TaskQueue,
        generator: ContentGenerationService,
        *,
        media_service: Optional[MediaService] = None,
        media_registry: Any = None,
        collector_service: Any = None,
        news_collector_service: Any = None,
        publisher: Any = None,
        worker_id: Optional[str] = None,
        timezone: Optional[str] = None,
        offline_budget=None,
    ) -> None:
        self.config = config
        self.queue = queue
        self.generator = generator
        self.offline_budget = offline_budget
        self.media = media_service
        self.media_registry = media_registry
        self.collector_service = collector_service
        self.news_collector_service = news_collector_service
        self.timezone = timezone or config.app.timezone
        self.worker_id = worker_id or f"runner-{uuid.uuid4().hex[:8]}"
        # V3.2：只有显式打开 quality.enabled 才挂审核编排器。
        # 未挂载时 pipeline 走旧链路（保留既有 401 项测试与回滚路径），
        # 但**发布闸门 ReleaseGate 不看这个开关**，它永远要求一份匹配当前内容版本的审核记录。
        scope_ok = True
        if offline_budget is not None:
            try:
                offline_budget.require_scope(queue, config.app.mode, "micro_post")
            except Exception:
                scope_ok = False
        # Invalid fixture scope must not even initialize its audit directory.
        self.review_orchestrator = self._build_review_orchestrator() if scope_ok else None
        from ..media.ark_image_generator import build_illustrator
        self.pipeline = ContentPipeline(
            config, queue, generator, media_service,
            review=self.review_orchestrator,
            illustrator=None if offline_budget is not None else build_illustrator(),
            **({"offline_budget": offline_budget} if offline_budget is not None else {}))
        self.sched = SchedulerState(
            queue, timezone=self.timezone,
            lock_stale_seconds=getattr(config.scheduler, "lock_stale_seconds", 180),
        )
        self._publisher = publisher
        # 每日真实发布硬上限（全体裁共用），由 publish_ledger 表保证
        self.publish_daily_cap = publish_daily_cap_from_config(config)

    # ------------------------------------------------------------ 审核
    def _build_review_orchestrator(self) -> Optional[Any]:
        """按配置构建审核编排器。构建失败必须抛错，不能静默降级成"不审核"。"""
        return build_review_orchestrator(self.config, self.timezone)

    # ------------------------------------------------------------ 发布通道
    def publish_channel(self) -> str:
        """当前发布通道状态。本阶段**不执行任何真实发布**。"""
        pub = self._publisher or get_publisher(self.config)
        if isinstance(pub, DryRunPublisher):
            return "DRY_RUN"
        if isinstance(pub, ToutiaoPublisher):
            return "BLOCKED"
        return "BLOCKED"

    # ------------------------------------------------------------ 采集
    def _collect(self) -> Optional[Dict[str, Any]]:
        """热榜采集 + S.4 新闻正文采集。

        新闻分支复用 ``NewsCollectorService.collect()``，不重写采集器。
        未接线 ``news_collector_service`` 时行为与原来完全一致（返回热榜
        统计，不含 ``news`` 键），既有测试断言不受影响。
        """
        stats: Optional[Dict[str, Any]] = None
        if self.collector_service is not None:
            try:
                result = self.collector_service.collect()
            except Exception as exc:  # 采集失败不应炸掉整个调度
                logger.exception("采集阶段异常")
                stats = {"error": f"{type(exc).__name__}: {exc}", "ok_sources": 0,
                         "total_sources": 0, "sources": []}
            else:
                enqueue_stats = None
                try:
                    if result.any_success:
                        enqueue_stats = self.collector_service.enqueue(self.queue, result)
                except Exception as exc:  # pragma: no cover - 入库异常
                    logger.exception("入队阶段异常")
                    stats = result.stats()
                    stats["enqueue_error"] = f"{type(exc).__name__}: {exc}"
                    enqueue_stats = None
                else:
                    stats = result.stats()
                stats["enqueue"] = enqueue_stats
                stats["raw_items"] = getattr(result, "raw_item_count", stats.get("raw_items", 0))
                stats["unique_items"] = len(getattr(result, "items", []) or [])
                stats["merged_duplicates"] = getattr(result, "merged_duplicates", 0)

        news_stats = self._collect_news()
        if stats is None and news_stats is None:
            return None
        if stats is None:
            stats = {"ok_sources": 0, "total_sources": 0, "sources": [], "enqueue": None}
        if news_stats is not None:
            stats["news"] = news_stats
        return stats

    def _collect_news(self) -> Optional[Dict[str, Any]]:
        """S.4：把 NewsCollectorService 接到调度采集路径（失败关闭）。

        * ``news.enabled=false`` 或没有启用源时不联网、不入库可用正文；
        * 正文不可用不得假装可用（入队助手标 BLOCKED）；
        * 采集异常只记入 ``news`` 统计，不中止整次调度。
        本方法不打开 ``scheduler.enabled`` / ``collect_enabled`` / Publisher。
        """
        if self.news_collector_service is None:
            return None
        news_cfg = getattr(self.config, "news", None)
        empty_enq = {"created": 0, "enqueued": 0, "blocked": 0,
                     "skipped_existing": 0, "items": 0}
        if news_cfg is None or not bool(getattr(news_cfg, "enabled", False)):
            return {"skipped": "news.enabled=false", "articles": 0,
                    "content_ok": 0, "enqueue": dict(empty_enq)}
        sources = list(getattr(self.config, "enabled_news_sources", []) or [])
        if not sources:
            return {"skipped": "no_enabled_news_sources", "articles": 0,
                    "content_ok": 0, "enqueue": dict(empty_enq)}
        limit = int(getattr(news_cfg, "max_items_per_source", 10) or 10)
        try:
            result = self.news_collector_service.collect(sources, limit=limit)
        except Exception as exc:  # 新闻采集失败不应炸掉整个调度
            logger.exception("新闻正文采集异常")
            return {"error": f"{type(exc).__name__}: {exc}", "articles": 0,
                    "content_ok": 0, "enqueue": None}
        stats = result.stats() if hasattr(result, "stats") else {}
        try:
            from ..collector.news import enqueue_news_result

            enqueue_stats = enqueue_news_result(self.queue, result)
        except Exception as exc:  # pragma: no cover - 入库异常
            logger.exception("新闻正文入队异常")
            stats["enqueue_error"] = f"{type(exc).__name__}: {exc}"
            enqueue_stats = None
        stats["enqueue"] = enqueue_stats
        return stats

    # ------------------------------------------------------------ 主入口
    def _require_run_owner(self) -> None:
        """Borrowed or acquired lock must still authorize the next stage."""
        try:
            state = self.sched.get_all()
            allowed = (bool(self.worker_id) and state.get("owner") == self.worker_id
                       and state.get("status") == "RUNNING"
                       and state.get("stop_requested") == "0")
        except Exception as exc:
            raise RunOwnershipLost("无法读取实例状态，停止本次运行") from exc
        if not allowed:
            raise RunOwnershipLost("实例权限失效或收到停止请求，停止本次运行")

    def run_once(
        self,
        *,
        mode: str = "dry_run",
        collect: bool = False,
        content_types: Optional[Sequence[str]] = None,
        max_calls: Optional[int] = None,
        max_tasks: Optional[int] = None,
        trigger: str = "manual",
        use_lock: bool = True,
        force_lock: bool = False,
        eligible_only: bool = False,
    ) -> RunReport:
        started = now_iso(self.timezone)
        run_id = now(self.timezone).strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:4]
        sch = self.config.scheduler
        quota = DailyQuota.from_config(self.config)
        report = RunReport(
            run_id=run_id, mode=mode, timezone=self.timezone, trigger=trigger,
            started_at=started, quota=quota.as_dict(), worker_id=self.worker_id,
            publish_channel=self.publish_channel(), real_publish_executed=False,
            review_enabled=bool(self.review_orchestrator),
        )

        if getattr(self, "offline_budget", None) is not None:
            try:
                if collect or mode != "dry_run" or list(content_types or []) != ["micro_post"]:
                    raise ValueError("no collection or multi-type fixture runs")
                self.offline_budget.require_scope(self.queue, self.config.app.mode, "micro_post")
                if self.review_orchestrator is None:
                    raise ValueError("review required")
            except Exception:
                report.aborted = True
                report.abort_reason = "离线费用演练仅允许已授权测试库的微头条且禁止采集"
                report.finished_at = now_iso(self.timezone)
                return report
        warn = quota_mismatch_warning(self.config)
        if warn:
            report.warnings.append(warn)

        # ---- 1) 实例互斥：防止多个实例同时执行同一批任务 ----
        if use_lock:
            acquired = self.sched.acquire(self.worker_id, force=force_lock)
            if not acquired.ok:
                report.aborted = True
                report.abort_reason = acquired.reason
                report.finished_at = now_iso(self.timezone)
                report.next_actions = ["稍后重试，或先执行 scheduler stop 结束占用实例"]
                return self._audit_interruption(report, "LOCK_REFUSED")
            if acquired.taken_over:
                report.warnings.append(acquired.reason)

        budget = None
        try:
            self._require_run_owner()
            # Per-run arguments may only tighten configured limits.
            # Validate before recovery or collection, including invalid overrides.
            budget = RunBudget(max_model_calls=effective_run_limit(
                sch.max_model_calls_per_run, max_calls))
            task_cap = effective_run_limit(sch.max_tasks_per_run, max_tasks)
            if max_calls is not None and max_calls > budget.max_model_calls:
                report.warnings.append("max_calls 已限制为配置上限")
            if max_tasks is not None and max_tasks > task_cap:
                report.warnings.append("max_tasks 已限制为配置上限")

            # ---- 2) 中断恢复 ----
            self._require_run_owner()
            report.recover = self.queue.recover_interrupted()
            self._require_run_owner()

            # ---- 3) 采集（可选）----
            if collect:
                report.collector_enabled = True
                report.collector = self._collect()
                self._require_run_owner()

            day = now_iso(self.timezone)[:10]

            # ---- 4) 运行前计数 ----
            before = compute_daily_counters(
                self.queue, quota, day=day, media_registry=self.media_registry,
                publish_channel=report.publish_channel,
                publish_daily_cap=self.publish_daily_cap,
            )
            report.counters_before = before.to_dict()

            types = [t for t in (content_types or CONTENT_TYPES) if t in CONTENT_TYPES]
            if not types:
                report.aborted = True
                report.abort_reason = "未指定任何有效的内容类型"
                report.finished_at = now_iso(self.timezone)
                self._require_run_owner()
                return self._finalize(report)

            # ---- 5) 缺口计划 ----
            daily_remaining = before.generation_admission_remaining
            plan: Dict[str, int] = {t: before.deficit(t) for t in types}
            if before.quota_satisfied or all(v == 0 for v in plan.values()):
                report.quota_satisfied = True
                report.skipped["quota_satisfied"] = 1
                report.next_actions.append("今日生成配额已完成，无需再调用模型")
                # 配额已满也必须落一份真实计数：否则报告里预算/配额完成度是空的，
                # 看起来像「根本没跑」，实际队列里已经有内容（§七）。
                self._snapshot(report, quota, day, budget, requested_types=types)
                report.finished_at = now_iso(self.timezone)
                self._require_run_owner()
                return self._finalize(report)

            if daily_remaining <= 0:
                report.skipped["daily_generation_cap_reached"] = 1
                report.next_actions.append("当日生成总量上限已达到或存在未核实产出；保持各体裁缺额，不再派发模型")
                self._snapshot(report, quota, day, budget, requested_types=types)
                report.finished_at = now_iso(self.timezone)
                self._require_run_owner()
                return self._finalize(report)

            # ---- 6) 挑选可领取的候选热点 ----
            self._require_run_owner()
            pool_limit = max(task_cap * 5, 50)
            if eligible_only or mode == "publish":
                from ..pipeline import eligible_pool
                claimable = eligible_pool(self.queue, pool_limit, report.skipped,
                                          stale_seconds=int(sch.lock_stale_seconds),
                                          checkpoint=self._require_run_owner)
            else:
                claimable = self.queue.list_claimable(
                    statuses=(COLLECTED, SELECTED), limit=pool_limit,
                    stale_seconds=int(sch.lock_stale_seconds),
                )
            # 已有有效文案的任务：不再调用模型（跨轮次幂等）
            reused_ids = {
                task.task_id for task in claimable
                if any(task_has_valid_content(task, t) for t in types)
            }
            report.skipped["already_generated"] = len(reused_ids)

            pool_by_type: Dict[str, List[Any]] = {}
            for content_type in types:
                pool_by_type[content_type] = [
                    task for task in claimable
                    if not task_has_valid_content(task, content_type)
                ]

            # ---- 7) 逐条领取 + 生成 ----
            processed = 0
            used_in_run: set = set()
            for content_type in types:
                for task in pool_by_type[content_type]:
                    if plan[content_type] <= 0:
                        break
                    if processed >= daily_remaining:
                        report.skipped["daily_generation_cap_reached"] = 1
                        break
                    if processed >= task_cap:
                        report.skipped["task_cap_reached"] = 1
                        break
                    if budget.exhausted:
                        report.skipped["budget_exhausted"] = 1
                        break
                    if task.task_id in used_in_run:
                        # 同一次运行内不重复使用同一个热点
                        continue
                    # ---- V4.1.2 / F-01：先审后领 ----
                    # 领取之前必须有有效的选题审核 PASS 记录；没有就现场审一次。
                    # 审不过 → 不领取、不生成、记进报告（失败关闭）。
                    self._require_run_owner()
                    review = self.pipeline.review_topic(task.task_id)
                    self._require_run_owner()
                    if not review.get("passed"):
                        report.skipped["topic_blocked"] = (
                            report.skipped.get("topic_blocked", 0) + 1)
                        report.topic_review_blocked.append({
                            "task_id": task.task_id,
                            "title": task.title or "",
                            "status": review.get("status") or "ERROR",
                            "codes": list(review.get("finding_codes") or []),
                            "reason": (review.get("reason")
                                       or review.get("error") or ""),
                        })
                        continue
                    report.topic_review_pass += 1
                    if not self.queue.claim_for_processing(
                        task.task_id, worker_id=self.worker_id,
                        statuses=(COLLECTED, SELECTED),
                        lease_seconds=max(600, int(sch.job_timeout_seconds)),
                    ):
                        report.skipped["claimed_by_other"] = (
                            report.skipped.get("claimed_by_other", 0) + 1)
                        continue

                    try:
                        self._require_run_owner()
                        budget.consume()
                        processed += 1
                        used_in_run.add(task.task_id)
                        options = {"eligible_only": True} if eligible_only or mode == "publish" else {}
                        outcome = self.pipeline.run_for_task(task.task_id, content_type, **options)
                    except RunOwnershipLost:
                        raise
                    except Exception as exc:  # 单条失败不影响整批
                        logger.exception("流水线异常 task=%s", task.task_id)
                        outcome = PipelineOutcome(
                            task_id=task.task_id, content_type=content_type,
                            ok=False, reason=f"未预期异常：{type(exc).__name__}: {exc}",
                            stage="exception",
                        )
                    finally:
                        self.queue.release_processing_claim(
                            task.task_id, worker_id=self.worker_id)

                    rec = outcome.to_dict()
                    rec["reused"] = False
                    report.outcomes.append(rec)
                    plan[content_type] -= 1
                    self._require_run_owner()

            # ---- 8) 汇总 ----
            self._require_run_owner()
            report.generation_reused = report.skipped.get("already_generated", 0)
            self._snapshot(report, quota, day, budget, requested_types=types)
            report.finished_at = now_iso(self.timezone)
            self._require_run_owner()
            return self._finalize(report)
        except RunOwnershipLost as exc:
            report.aborted = True
            report.abort_reason = str(exc)
            report.finished_at = now_iso(self.timezone)
            report.failures.append(report.abort_reason)
            if budget is not None:
                report.model_calls = budget.used
                report.budget = budget.to_dict()
            return self._audit_interruption(report, "OWNERSHIP_LOST")
        except (KeyboardInterrupt, SystemExit):
            report.aborted = True
            report.abort_reason = "运行被进程中断信号终止"
            report.finished_at = now_iso(self.timezone)
            if budget is not None:
                report.model_calls = budget.used
                report.budget = budget.to_dict()
            self._audit_interruption(report, "PROCESS_INTERRUPTED")
            raise
        except Exception as exc:  # 兜底：任何异常都要留下报告
            logger.exception("调度运行异常")
            report.aborted = True
            report.abort_reason = f"{type(exc).__name__}: {exc}"
            report.finished_at = now_iso(self.timezone)
            report.failures.append(report.abort_reason)
            if budget is not None:
                report.model_calls = budget.used
                report.budget = budget.to_dict()
            return self._finalize(report)
        finally:
            if use_lock:
                self.sched.release(self.worker_id)

    # ------------------------------------------------------------ 收尾
    def _snapshot(
        self,
        report: RunReport,
        quota: DailyQuota,
        day: str,
        budget: Optional[RunBudget] = None,
        *,
        requested_types: Optional[Sequence[str]] = None,
    ) -> DailyCounters:
        """把「此刻的真实计数」写进报告，返回落库后重新统计的计数器。

        「配额已满提前返回」和「正常跑完」两条路径都必须走这里，保证任何一次
        运行报告里的预算、配额完成度、素材计数都有值，不会出现空白（§七）。
        """
        # 逐条结果的三个口径必须分开累加，不能互相顶替：
        #   模型调用失败（拿不到文案） / 内容质量拦截（模型成功但校验不过） / 通过
        for rec in report.outcomes:
            st = rec.get("final_status")
            # V3.2 审核结果单独计数：**审核通过 ≠ 生成成功 ≠ 已发布**（§16）
            rev = rec.get("review") or {}
            rstatus = str(rev.get("status") or "NOT_RUN")
            if rstatus == "ERROR":
                report.review_blocked += 1
            elif rstatus != "DONE":
                report.review_not_run += 1
            else:
                rdec = str(rev.get("decision") or "")
                if rev.get("completed") is not True:
                    report.review_blocked += 1
                elif rdec == "PASS":
                    report.review_pass += 1
                elif rdec == "REJECT":
                    report.review_reject += 1
                elif rdec == "NEEDS_HUMAN":
                    report.review_needs_human += 1
                else:
                    report.review_blocked += 1
            if rec.get("generation_ok"):
                report.generated_ok += 1
            else:
                report.generated_failed += 1
            if st in (QUALITY_PASSED, READY):
                report.quality_passed += 1
            if st == FAILED:
                # 只有「模型成功产出、被校验拦下」才算质量拦截。
                # 模型本身就失败（拿不到内容）的，已经在 generated_failed 里计过，
                # 不能在这里再记一次——那正是上一轮"生成失败 0 / 2 条 FAILED"的成因。
                if rec.get("generation_ok"):
                    report.quality_blocked += 1
                    codes = rec.get("error_codes") or ["UNSPECIFIED"]
                    for code in codes:
                        report.blocked_by_code[code] = (
                            report.blocked_by_code.get(code, 0) + 1)
                report.failures.append(
                    f"[{rec.get('content_type')}] {rec.get('task_id', '')[:8]}: "
                    f"{rec.get('reason') or '未通过校验'}"
                )

        after = compute_daily_counters(
            self.queue, quota, day=day, media_registry=self.media_registry,
            publish_channel=report.publish_channel,
            publish_daily_cap=self.publish_daily_cap,
        )
        report.counters_after = after.to_dict()
        report.media_available = after.media_checked_ok
        report.media_blocked = after.media_blocked
        report.media_rights_pool = after.media_rights_pool
        report.publish_unknown = after.publish_unknown
        report.publish_daily_cap = after.publish_daily_cap
        report.published_today = after.published_today
        report.publish_cap_remaining = after.publish_cap_remaining
        report.quota_completion = {
            t: {
                "target": quota.for_type(t),
                "done": after.generated(t),
                "deficit": after.deficit(t),
                # 逐体裁把"已生成 / 质量通过 / 可发布"三件事摆在一起，
                # 避免"配额已完成"被误读成"可以发布了"
                "quality_ok": after.quality_ok_by_type.get(t, 0),
                "publishable": after.publishable_by_type.get(t, 0),
            }
            for t in CONTENT_TYPES
        }
        report.fulfillment = fulfillment_summary(
            report.quota_completion, CONTENT_TYPES if requested_types is None else requested_types)
        report.quota_satisfied = bool(report.fulfillment) and all(
            item["generation_shortfall"] == 0 for item in report.fulfillment.values())
        report.next_actions.extend(fulfillment_actions(report.fulfillment))
        if budget is not None:
            report.model_calls = budget.used
            report.budget = budget.to_dict()
        if after.media_blocked > 0:
            report.next_actions.append(
                f"有 {after.media_blocked} 份素材因授权状态为 unknown 被拦截，"
                "被拦到素材的任务不会进入 READY；需确认可用素材源（B-003）。"
            )
        if report.publish_channel == "BLOCKED":
            report.next_actions.append(
                "发布通道未验证（BLOCKED），本次未执行任何真实发布；需先确认发布方式（B-002）。"
            )
        return after

    def _audit_interruption(self, report: RunReport, event: str) -> RunReport:
        """Persist independent evidence without touching the shared daily summary."""
        try:
            from ..reports import generator
            from ..reports.interruption import save_interruption_audit

            save_interruption_audit(report.to_dict(), event=event,
                                    report_dir=generator.REPORTS_DIR)
        except Exception:
            logger.exception("独立中断审计写入失败")
            report.warnings.append("独立中断审计写入失败，需人工核查")
        return report

    def _finalize(self, report: RunReport, *, save: bool = True) -> RunReport:
        status = "ABORTED" if report.aborted else (
            "NOOP" if report.quota_satisfied and not report.outcomes else "OK")
        if report.failures:
            status = "PARTIAL_FAILURE" if report.outcomes else "FAILED"
        recorded = False
        try:
            self.sched.init_db()
            recorded = self.sched.record_run(run_id=report.run_id, status=status,
                                             error=report.abort_reason,
                                             expected_owner=self.worker_id) is True
        except Exception:  # pragma: no cover - 记录失败不应影响主流程
            logger.exception("写入调度运行记录失败")

        if not recorded:
            report.aborted = True
            report.warnings.append("共享运行记录未提交，禁止覆盖日报")
            if not report.abort_reason:
                report.abort_reason = "实例权限失效或运行记录写入失败"
            return self._audit_interruption(report, "SUMMARY_NOT_COMMITTED") if save else report

        if save:
            try:
                from ..reports import save_daily_report, save_scheduler_run

                paths = save_scheduler_run(report.to_dict())
                if self.sched.write_daily_if_current(
                        owner=self.worker_id, run_id=report.run_id,
                        write=lambda: save_daily_report(report.to_dict())):
                    logger.info("运行报告：%s；日报已更新", paths["markdown"])
                else:
                    report.warnings.append("当前实例或运行编号已变化，保留独立运行报告，未更新日报")
            except Exception:  # pragma: no cover
                logger.exception("写运行报告失败")
        # 真实发布数量必须恒为 0（本阶段硬约束）
        assert report.real_publish_executed is False
        return report


__all__ = ["DailyRunner", "RunReport", "task_has_valid_content"]
