"""APScheduler 守护进程：把每日运行器挂到真实的定时触发器上。

要点：
    * 时区统一取自 ``app.timezone``（默认 Asia/Shanghai）；
    * ``daily_time`` 用 ``CronTrigger`` 触发完整循环，``collect_interval_minutes``
      用 ``IntervalTrigger`` 触发高频采集（默认关闭）；
    * 所有作业 ``max_instances=1`` + ``coalesce=True``，避免同一作业并发叠加；
    * 作业包一层「心跳 + 停止标志 + 超时 + 有限重试退避」；
    * 复用 APScheduler（本机已装 3.11.3），不额外安装依赖；不使用其持久化
      jobstore，运行状态一律由 :class:`~ttauto.scheduler.runtime.SchedulerState`
      落在 SQLite，便于 ``scheduler status`` 跨进程查看。
"""
from __future__ import annotations

import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from typing import Any, Callable, Dict, Optional

from ..timeutil import get_tz, now_iso
from .runtime import SchedulerState

logger = logging.getLogger("ttauto.scheduler.daemon")

JOB_HEARTBEAT = "heartbeat"
JOB_DAILY = "daily_run"
JOB_COLLECT = "collect_only"


class JobTimeoutError(Exception):
    """作业超过硬超时（线程无法强杀，只标记失败并继续）。"""


class JobAdmissionError(RuntimeError):
    """Job must not start because scheduler ownership or stop state is unverified."""


def run_with_timeout(fn: Callable[[], Any], seconds: int, *, label: str = "job") -> Any:
    """在独立线程里执行 ``fn``，超过 ``seconds`` 抛 :class:`JobTimeoutError`。

    说明：Python 无法强杀线程，超时后仅标记失败并让 APScheduler 的
    ``max_instances=1`` 阻止同一作业叠加；底层 HTTP 调用本身另有超时。
    """
    if seconds <= 0:
        return fn()
    with ThreadPoolExecutor(max_workers=1, thread_name_prefix=label) as pool:
        future = pool.submit(fn)
        try:
            return future.result(timeout=seconds)
        except FutureTimeout as exc:
            raise JobTimeoutError(f"{label} 超过 {seconds}s 未完成") from exc


class SchedulerDaemon:
    """组装并运行定时调度。"""

    def __init__(self, config: Any, runner: Any) -> None:
        self.config = config
        self.runner = runner
        self.timezone = config.app.timezone
        self.sch: SchedulerState = runner.sched
        self._blocking_scheduler = None
        self._started_at = ""
        self._stop_event = threading.Event()
        self._serving = False
        self._drain_uncertain = False

    # ------------------------------------------------------------ 计划
    def describe_plan(self) -> Dict[str, Any]:
        from ..config import parse_daily_time

        sch = self.config.scheduler
        hour, minute = parse_daily_time(sch.daily_time)
        return {
            "timezone": self.timezone,
            "daily_time": f"{hour:02d}:{minute:02d}",
            "daily_hour": hour,
            "daily_minute": minute,
            "collect_enabled": bool(sch.collect_enabled),
            "collect_interval_minutes": int(sch.collect_interval_minutes),
            "collect_on_daily": bool(sch.collect_on_daily),
            "heartbeat_seconds": int(sch.heartbeat_seconds),
            "max_model_calls_per_run": int(sch.max_model_calls_per_run),
            "max_tasks_per_run": int(sch.max_tasks_per_run),
            "job_timeout_seconds": int(sch.job_timeout_seconds),
            "max_run_retries": int(sch.max_run_retries),
            "misfire_grace_seconds": int(sch.misfire_grace_seconds),
        }

    def build(self, *, blocking: bool = True):
        """构造 APScheduler 实例并注册作业（不启动）。便于测试断言触发规则。"""
        from apscheduler.schedulers.background import BackgroundScheduler
        from apscheduler.schedulers.blocking import BlockingScheduler
        from apscheduler.triggers.cron import CronTrigger
        from apscheduler.triggers.interval import IntervalTrigger

        plan = self.describe_plan()
        tz = get_tz(self.timezone)
        cls = BlockingScheduler if blocking else BackgroundScheduler
        self._blocking_scheduler = cls(timezone=tz)
        sched = self._blocking_scheduler
        grace = int(plan["misfire_grace_seconds"])

        sched.add_job(
            self._heartbeat_tick, IntervalTrigger(seconds=plan["heartbeat_seconds"], timezone=tz),
            id=JOB_HEARTBEAT, name="心跳与停止检查", replace_existing=True,
            max_instances=1, coalesce=True, misfire_grace_time=grace,
        )
        sched.add_job(
            self._daily_tick,
            CronTrigger(hour=plan["daily_hour"], minute=plan["daily_minute"], timezone=tz),
            id=JOB_DAILY, name="每日内容生产循环", replace_existing=True,
            max_instances=1, coalesce=True, misfire_grace_time=grace,
        )
        if plan["collect_enabled"]:
            sched.add_job(
                self._collect_tick,
                IntervalTrigger(minutes=plan["collect_interval_minutes"], timezone=tz),
                id=JOB_COLLECT, name="热点采集", replace_existing=True,
                max_instances=1, coalesce=True, misfire_grace_time=grace,
            )
        return sched

    # ------------------------------------------------------------ 作业体
    def _retry(self, fn: Callable[[], Any], label: str) -> Any:
        """有限重试 + 指数退避；耗尽后抛最后一个异常。"""
        sch = self.config.scheduler
        attempts = int(sch.max_run_retries) + 1
        backoff = float(sch.backoff_base_seconds)
        last_exc: Optional[BaseException] = None
        for i in range(attempts):
            if self._stop_event.is_set():
                raise RuntimeError("调度停止，取消后续重试")
            try:
                return run_with_timeout(fn, int(sch.job_timeout_seconds), label=label)
            except JobAdmissionError:
                raise
            except Exception as exc:  # noqa: BLE001 - 需要兜住一切以免调度线程死掉
                last_exc = exc
                logger.warning("%s 第 %d/%d 次尝试失败：%s", label, i + 1, attempts, exc)
                if i < attempts - 1 and backoff > 0:
                    self._stop_event.wait(min(backoff * (2 ** i), 300.0))
        assert last_exc is not None
        raise last_exc

    def _heartbeat_tick(self) -> None:
        owner = self.runner.worker_id
        try:
            ok = self.sch.heartbeat(owner)
            requested = self.sch.stop_requested() if ok else False
        except Exception:
            logger.exception("无法确认调度心跳或停止状态")
            self._stop_event.set()
            return
        if not ok:
            logger.error("心跳失败：调度实例锁已被其他实例接管，准备退出")
            self._shutdown("锁被接管")
            return
        if requested:
            logger.info("收到停止请求，准备优雅退出")
            self._shutdown("收到停止请求")

    def _shutdown(self, reason: str) -> None:
        """工作线程只发出停止信号；由 serve 所属线程等待作业退出。"""
        logger.info("调度退出请求：%s", reason)
        self._stop_event.set()
        # 兼容只构造未启动的调度器的离线调用，不从活动工作线程关闭执行器。
        sched = self._blocking_scheduler
        if not self._serving and not self._drain_uncertain and (sched is None or not sched.running):
            self.sch.release(self.runner.worker_id)

    def _require_job_owner(self) -> None:
        """Check a single persisted snapshot immediately before a job attempt."""
        try:
            state = self.sch.get_all()
            allowed = (not self._stop_event.is_set() and bool(self.runner.worker_id)
                       and state.get("owner") == self.runner.worker_id
                       and state.get("status") == "RUNNING"
                       and state.get("stop_requested") == "0")
        except Exception as exc:
            self._stop_event.set()
            raise JobAdmissionError("调度状态读取失败，禁止执行") from exc
        if not allowed:
            self._stop_event.set()
            raise JobAdmissionError("实例身份或停止状态不允许执行")

    def _daily_tick(self) -> None:
        if self._stop_event.is_set():
            return
        logger.info("触发每日内容生产循环")

        def _job():
            self._require_job_owner()
            return self.runner.run_once(
                mode="dry_run",
                collect=bool(self.config.scheduler.collect_on_daily),
                trigger="daily",
                use_lock=False,  # 实例锁由 serve 持有并在停机时释放
            )

        try:
            report = self._retry(_job, "每日循环")
            logger.info("每日循环完成 run_id=%s 状态=%s 模型调用=%d",
                        report.run_id, "ABORTED" if report.aborted else "OK",
                        report.model_calls)
        except JobAdmissionError as exc:
            logger.warning("每日循环未获执行许可：%s", exc)
        except Exception as exc:  # 已重试耗尽
            logger.exception("每日循环失败（已重试 %d 次）", self.config.scheduler.max_run_retries)
            try:
                self._require_job_owner()
                if not self.sch.record_run(run_id=f"failed-{now_iso(self.timezone)}",
                                           status="FAILED", error=f"{type(exc).__name__}: {exc}",
                                           expected_owner=self.runner.worker_id):
                    logger.warning("实例已变化，拒绝写入共享失败记录")
            except Exception:  # pragma: no cover
                pass

    def _collect_tick(self) -> None:
        if self._stop_event.is_set():
            return
        logger.info("触发定时热点采集")

        def _job():
            self._require_job_owner()
            runner = self.runner
            if runner.collector_service is None:
                return None
            return runner._collect()  # noqa: SLF001 - 同包内部协作

        try:
            stats = self._retry(_job, "定时采集")
            if stats:
                logger.info("定时采集完成：成功源 %s/%s",
                            stats.get("ok_sources"), stats.get("total_sources"))
        except JobAdmissionError as exc:
            logger.warning("定时采集未获执行许可：%s", exc)
        except Exception:
            logger.exception("定时采集失败")

    # ------------------------------------------------------------ 运行
    def serve(self, *, force: bool = False) -> int:
        """由控制线程阻塞等待停止请求；确认作业退出后才释放实例锁。"""
        if self._serving or self._drain_uncertain:
            logger.error("上次调度尚未确认停止，拒绝再次启动")
            return 2
        plan = self.describe_plan()
        acquired = self.sch.acquire(self.runner.worker_id, force=force)
        if not acquired.ok:
            logger.error("无法启动调度：%s", acquired.reason)
            return 2
        self._serving = True
        self._stop_event.clear()
        sched = None
        start_attempted = False
        exit_code = 0
        try:
            logger.info("调度启动 owner=%s 时区=%s 每日=%s", self.runner.worker_id,
                        plan["timezone"], plan["daily_time"])
            # acquire 已清除旧停止标志；不再次清除，避免丢失新的停止请求。
            sched = self.build(blocking=False)
            self.sch.set("daily_time", plan["daily_time"])
            self.sch.set("timezone", plan["timezone"])
            self.sch.set("collect_enabled", "1" if plan["collect_enabled"] else "0")
            try:
                job = sched.get_job(JOB_DAILY)
                self.sch.set("next_daily_run_at", str(getattr(job, "next_run_time", "") or ""))
            except Exception:  # pragma: no cover
                pass
            start_attempted = True
            self._drain_uncertain = True
            sched.start()
            while not self._stop_event.wait(0.25):
                if not sched.running:
                    raise RuntimeError("调度器意外停止，等待人工核查")
        except (KeyboardInterrupt, SystemExit):
            logger.info("收到中断信号，退出调度")
        except Exception:
            logger.exception("调度启动或运行失败")
            exit_code = 2
        finally:
            self._stop_event.set()
            if start_attempted:
                try:
                    # 此处不是 APScheduler 的作业线程，避免等待自身导致死锁。
                    sched.shutdown(wait=True)
                    self._drain_uncertain = False
                except (Exception, KeyboardInterrupt, SystemExit):
                    logger.exception("未确认调度任务全部退出，保留实例锁")
                    exit_code = 2
            if not self._drain_uncertain:
                try:
                    if not self.sch.release(self.runner.worker_id):
                        logger.warning("实例锁未释放：所有者已变化或状态不符")
                        exit_code = 2
                except Exception:
                    logger.exception("释放调度实例锁失败")
                    exit_code = 2
            self._serving = False
        return exit_code


def wait_for_stop(sch: SchedulerState, owner: str, *, poll_seconds: float = 1.0,
                  max_seconds: Optional[float] = None) -> bool:
    """备用轮询：等待停止标志（仅在没有 APScheduler 时使用）。"""
    started = time.monotonic()
    while True:
        if sch.stop_requested():
            return True
        if max_seconds is not None and time.monotonic() - started > max_seconds:
            return False
        if not sch.heartbeat(owner):
            return True
        threading.Event().wait(poll_seconds)


__all__ = ["SchedulerDaemon", "run_with_timeout", "JobTimeoutError", "wait_for_stop",
           "JOB_DAILY", "JOB_COLLECT", "JOB_HEARTBEAT"]
