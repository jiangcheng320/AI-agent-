"""阶段 3.5：APScheduler 守护进程与超时 / 重试测试（离线，不启动真实循环）。"""
from __future__ import annotations

import time
from types import SimpleNamespace

import pytest

from ttauto.config import ConfigError, parse_daily_time
from ttauto.scheduler import SchedulerState
from ttauto.scheduler.daemon import (
    JOB_COLLECT,
    JOB_DAILY,
    JOB_HEARTBEAT,
    JobTimeoutError,
    SchedulerDaemon,
    run_with_timeout,
    wait_for_stop,
)

TZ = "Asia/Shanghai"

BASE_CFG = """
app:
  mode: dry_run
  timezone: Asia/Shanghai
  log_level: INFO
collector:
  timeout_seconds: 5
  max_retries: 1
  backoff_base_seconds: 0.0
database:
  path: "{db}"
  busy_timeout_ms: 3000
  journal_mode: WAL
queue:
  max_attempts: 3
limits:
  daily_target: 5
  article_target: 2
  micro_post_target: 2
  video_target: 1
publisher:
  enabled: false
{sched}
"""


def _write_cfg(tmp_path, load_cfg, *, sched: str = ""):
    db = (tmp_path / "tasks.db").as_posix()
    text = BASE_CFG.format(db=db, sched=sched)
    p = tmp_path / "config.yaml"
    p.write_text(text, encoding="utf-8")
    return load_cfg(p)


class FakeRunner:
    """给守护进程用的最小 runner 替身。"""

    def __init__(self, cfg, queue, *, raise_on_run=False):
        self.sched = SchedulerState(
            queue, timezone=cfg.app.timezone,
            lock_stale_seconds=cfg.scheduler.lock_stale_seconds)
        self.sched.init_db()
        self.worker_id = "daemon-worker"
        self.collector_service = None
        self.calls = []
        self._raise = raise_on_run

    def run_once(self, **kwargs):
        self.calls.append(kwargs)
        if self._raise:
            raise RuntimeError("run_once 崩了")
        return SimpleNamespace(run_id="r-test", aborted=False, model_calls=0)

    def _collect(self):
        self.calls.append({"collect": True})
        return {"ok_sources": 1, "total_sources": 1}


# ------------------------------------------------------------------ 计划
def test_describe_plan_parses_daily_time(tmp_path, load_cfg):
    cfg = _write_cfg(tmp_path, load_cfg,
                     sched="scheduler:\n  daily_time: \"07:30\"\n  collect_enabled: true\n"
                           "  collect_interval_minutes: 45\n")
    runner = FakeRunner(cfg, _q(tmp_path))
    plan = SchedulerDaemon(cfg, runner).describe_plan()
    assert plan["daily_hour"] == 7 and plan["daily_minute"] == 30
    assert plan["daily_time"] == "07:30"
    assert plan["timezone"] == TZ
    assert plan["collect_enabled"] is True
    assert plan["collect_interval_minutes"] == 45


def test_invalid_daily_time_rejected_at_load(tmp_path, load_cfg):
    with pytest.raises(ConfigError):
        _write_cfg(tmp_path, load_cfg, sched="scheduler:\n  daily_time: \"25:00\"\n")


def test_parse_daily_time_helper():
    assert parse_daily_time("00:00") == (0, 0)
    assert parse_daily_time("23:59") == (23, 59)
    with pytest.raises(ConfigError):
        parse_daily_time("9")


# ------------------------------------------------------------------ 作业注册
def test_build_registers_heartbeat_and_daily_jobs(tmp_path, load_cfg):
    cfg = _write_cfg(tmp_path, load_cfg)
    runner = FakeRunner(cfg, _q(tmp_path))
    sched = SchedulerDaemon(cfg, runner).build(blocking=False)
    ids = {j.id for j in sched.get_jobs()}
    assert JOB_HEARTBEAT in ids
    assert JOB_DAILY in ids
    assert JOB_COLLECT not in ids          # 默认关闭高频采集


def test_collect_job_registered_when_enabled(tmp_path, load_cfg):
    cfg = _write_cfg(tmp_path, load_cfg, sched="scheduler:\n  collect_enabled: true\n")
    runner = FakeRunner(cfg, _q(tmp_path))
    sched = SchedulerDaemon(cfg, runner).build(blocking=False)
    assert JOB_COLLECT in {j.id for j in sched.get_jobs()}


def test_jobs_are_non_overlapping(tmp_path, load_cfg):
    cfg = _write_cfg(tmp_path, load_cfg)
    runner = FakeRunner(cfg, _q(tmp_path))
    sched = SchedulerDaemon(cfg, runner).build(blocking=False)
    for job in sched.get_jobs():
        assert job.max_instances == 1
        assert job.coalesce is True


# ------------------------------------------------------------------ 超时
def test_run_with_timeout_returns_value():
    assert run_with_timeout(lambda: 42, 5, label="fast") == 42


def test_run_with_timeout_raises_on_timeout():
    def _slow():
        time.sleep(1.5)
        return "late"

    with pytest.raises(JobTimeoutError):
        run_with_timeout(_slow, 1, label="slow")


def test_run_with_timeout_zero_seconds_runs_inline():
    assert run_with_timeout(lambda: "ok", 0) == "ok"


# ------------------------------------------------------------------ 重试
def test_retry_succeeds_after_transient_failures(tmp_path, load_cfg, monkeypatch):
    cfg = _write_cfg(tmp_path, load_cfg,
                     sched="scheduler:\n  max_run_retries: 2\n  backoff_base_seconds: 0\n")
    runner = FakeRunner(cfg, _q(tmp_path))
    daemon = SchedulerDaemon(cfg, runner)

    attempts = {"n": 0}

    def _flaky(fn, seconds, *, label="job"):
        attempts["n"] += 1
        if attempts["n"] < 3:
            raise RuntimeError("临时失败")
        return "ok"

    import ttauto.scheduler.daemon as d
    monkeypatch.setattr(d, "run_with_timeout", _flaky)
    assert daemon._retry(lambda: None, "flaky") == "ok"
    assert attempts["n"] == 3


def test_retry_exhausted_raises_last_error(tmp_path, load_cfg, monkeypatch):
    cfg = _write_cfg(tmp_path, load_cfg,
                     sched="scheduler:\n  max_run_retries: 1\n  backoff_base_seconds: 0\n")
    runner = FakeRunner(cfg, _q(tmp_path))
    daemon = SchedulerDaemon(cfg, runner)

    def _always_fail(fn, seconds, *, label="job"):
        raise JobTimeoutError("一直失败")

    import ttauto.scheduler.daemon as d
    monkeypatch.setattr(d, "run_with_timeout", _always_fail)
    with pytest.raises(JobTimeoutError):
        daemon._retry(lambda: None, "bad")


# ------------------------------------------------------------------ 心跳/停止
def test_heartbeat_tick_stops_on_request(tmp_path, load_cfg):
    cfg = _write_cfg(tmp_path, load_cfg)
    runner = FakeRunner(cfg, _q(tmp_path))
    daemon = SchedulerDaemon(cfg, runner)
    assert runner.sched.acquire(runner.worker_id).ok
    daemon.build(blocking=False)

    runner.sched.request_stop(by="test")
    daemon._heartbeat_tick()
    # 收到停止请求后应释放锁
    assert runner.sched.status()["status"] == "STOPPED"


def test_heartbeat_tick_exits_when_lock_taken(tmp_path, load_cfg):
    """心跳发现锁已被他人接管 → 本实例退出，且**绝不清理新持有者的锁**。

    这与 test_scheduler_runtime.py::test_release_by_other_owner_is_noop 是同一个
    安全不变量：只有锁的持有者才能释放锁；否则被接管的老实例会把正在跑的新实例
    「踢下线」，互斥保护形同虚设。
    """
    cfg = _write_cfg(tmp_path, load_cfg)
    runner = FakeRunner(cfg, _q(tmp_path))
    daemon = SchedulerDaemon(cfg, runner)
    runner.sched.acquire(runner.worker_id)
    daemon.build(blocking=False)

    runner.sched.set("owner", "someone-else")   # 被其他实例（force）接管
    daemon._heartbeat_tick()

    # 新持有者的锁必须原样保留，不能被本实例清掉
    assert runner.sched.get("owner") == "someone-else"
    # 本实例已不再持有锁：心跳失败，release 也被拒绝
    assert runner.sched.heartbeat(runner.worker_id) is False
    assert runner.sched.release(runner.worker_id) is False
    assert runner.sched.get("owner") == "someone-else"


def test_daily_tick_invokes_runner(tmp_path, load_cfg):
    cfg = _write_cfg(tmp_path, load_cfg, sched="scheduler:\n  collect_on_daily: false\n")
    runner = FakeRunner(cfg, _q(tmp_path))
    daemon = SchedulerDaemon(cfg, runner)
    assert runner.sched.acquire(runner.worker_id).ok
    daemon._daily_tick()
    assert runner.calls and runner.calls[0]["trigger"] == "daily"
    assert runner.calls[0]["collect"] is False
    assert runner.calls[0]["use_lock"] is False
    assert runner.sched.get("owner") == runner.worker_id


def test_daily_tick_records_failure_after_retries(tmp_path, load_cfg):
    cfg = _write_cfg(tmp_path, load_cfg,
                     sched="scheduler:\n  max_run_retries: 0\n  backoff_base_seconds: 0\n")
    runner = FakeRunner(cfg, _q(tmp_path), raise_on_run=True)
    daemon = SchedulerDaemon(cfg, runner)
    assert runner.sched.acquire(runner.worker_id).ok
    daemon._daily_tick()
    assert runner.sched.status()["last_run_status"] == "FAILED"


def test_jobs_work_on_a_worker_thread(tmp_path, load_cfg):
    """回归：定时任务跑在 APScheduler 的工作线程里，曾整片崩掉。

    sqlite3 连接默认只能在创建它的线程使用。主线程建库、后台线程执行任务时，
    心跳 / 每日任务全部抛 ``ProgrammingError: SQLite objects created in a thread
    can only be used in that same thread`` —— 单元测试直接在主线程调用 tick
    是发现不了的，只有真跑 ``scheduler start`` 才会暴露。

    这里把两个 tick 都丢到子线程执行，断言它们能正常读写数据库。
    """
    import threading

    cfg = _write_cfg(tmp_path, load_cfg, sched="scheduler:\n  collect_on_daily: false\n")
    q = _q(tmp_path)
    runner = FakeRunner(cfg, q)
    assert runner.sched.acquire(runner.worker_id).ok is True
    daemon = SchedulerDaemon(cfg, runner)

    errors = []

    def work():
        try:
            daemon._heartbeat_tick()
            daemon._daily_tick()
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    t = threading.Thread(target=work, name="apscheduler-worker")
    t.start()
    t.join(timeout=30)

    assert not errors, f"后台线程执行调度任务失败：{errors!r}"
    assert runner.calls and runner.calls[0]["trigger"] == "daily"
    # 跨线程写入的状态要能被主线程读到（心跳由工作线程写入）
    assert runner.sched.get("heartbeat_at"), "工作线程的心跳没有落库"
    assert runner.sched.status()["running"] is True


def test_wait_for_stop_returns_true_on_request(tmp_path, load_cfg):
    cfg = _write_cfg(tmp_path, load_cfg)
    q = _q(tmp_path)
    runner = FakeRunner(cfg, q)
    runner.sched.acquire(runner.worker_id)
    runner.sched.request_stop(by="test")
    assert wait_for_stop(runner.sched, runner.worker_id, poll_seconds=0.05) is True


# ------------------------------------------------------------------ helpers
def _q(tmp_path):
    from ttauto.queue import TaskQueue

    q = TaskQueue(tmp_path / "tasks.db", busy_timeout_ms=2000)
    q.init_db()
    return q
