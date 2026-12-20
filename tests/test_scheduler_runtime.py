"""阶段 3.5：调度运行时的实例锁 / 心跳 / 停止标志 / 重启恢复测试（离线）。"""
from __future__ import annotations

from datetime import timedelta

import pytest

from ttauto.queue import TaskQueue
from ttauto.scheduler import SchedulerState, new_owner_id, pid_alive
from ttauto.scheduler import runtime as rt
from ttauto.timeutil import now_iso, parse_iso, to_iso

TZ = "Asia/Shanghai"


def _state(queue: TaskQueue, *, stale: int = 180) -> SchedulerState:
    st = SchedulerState(queue, timezone=TZ, lock_stale_seconds=stale)
    st.init_db()
    return st


# ------------------------------------------------------------------ 基础状态
def test_initial_status_is_stopped(queue):
    st = _state(queue)
    info = st.status()
    assert info["status"] == "STOPPED"
    assert info["running"] is False
    assert info["owner"] == ""
    assert info["run_count"] == 0


def test_init_db_is_idempotent(queue):
    _state(queue).init_db()
    _state(queue).init_db()          # 再调一次不应报错
    st = _state(queue)
    assert st.status()["status"] == "STOPPED"


def test_acquire_makes_running(queue):
    st = _state(queue)
    res = st.acquire("w-1")
    assert res.ok and res.taken_over is False
    info = st.status()
    assert info["running"] is True
    assert info["owner"] == "w-1"
    assert info["pid"] is not None
    assert info["stop_requested"] is False


# ------------------------------------------------------- 防止多实例并发
def test_second_instance_is_blocked(queue):
    a = _state(queue)
    assert a.acquire("owner-a").ok

    b = SchedulerState(queue, timezone=TZ, lock_stale_seconds=180)
    res = b.acquire("owner-b")
    assert res.ok is False
    assert "已有调度实例在运行" in res.reason
    # 原实例不受影响
    assert a.status()["owner"] == "owner-a"


def test_same_owner_can_renew(queue):
    st = _state(queue)
    assert st.acquire("w-1").ok
    res = st.acquire("w-1")           # 同一实例续约
    assert res.ok and res.taken_over is False


def test_force_takeover(queue):
    a = _state(queue)
    a.acquire("owner-a")
    b = SchedulerState(queue, timezone=TZ, lock_stale_seconds=180)
    res = b.acquire("owner-b", force=True)
    assert res.ok
    assert b.status()["owner"] == "owner-b"


# ------------------------------------------------------- 失效锁的接管
def test_stale_heartbeat_does_not_reclaim_live_owner(queue):
    st = _state(queue, stale=180)
    st.acquire("owner-a")
    # 心跳陈旧仅是诊断，当前本机进程仍存活
    old = to_iso(parse_iso(now_iso(TZ)) - timedelta(seconds=400))
    st.set(rt.K_HEARTBEAT_AT, old)
    assert st.lock_is_stale() is True

    b = SchedulerState(queue, timezone=TZ, lock_stale_seconds=180)
    res = b.acquire("owner-b")
    assert not res.ok
    assert b.get(rt.K_OWNER) == "owner-a"


def test_missing_heartbeat_is_stale(queue):
    st = _state(queue)
    st.acquire("owner-a")
    st.set(rt.K_HEARTBEAT_AT, "")
    assert st.lock_is_stale() is True


def test_dead_pid_allows_takeover(queue, monkeypatch):
    st = _state(queue)
    st.acquire("owner-a")
    # 心跳新鲜，但进程已死
    monkeypatch.setattr(rt, "_local_pid_state", lambda host, pid: "absent")
    assert st.lock_is_stale() is True
    b = SchedulerState(queue, timezone=TZ, lock_stale_seconds=180)
    assert b.acquire("owner-b").ok is True


# ------------------------------------------------------------------ 心跳
def test_heartbeat_refreshes(queue):
    st = _state(queue, stale=300)
    st.acquire("w-1")
    before = st.get(rt.K_HEARTBEAT_AT)
    rt_ok = st.heartbeat("w-1")
    assert rt_ok is True
    assert st.get(rt.K_HEARTBEAT_AT) >= before


def test_heartbeat_fails_after_owner_changed(queue):
    st = _state(queue)
    st.acquire("w-1")
    st.set(rt.K_OWNER, "w-2")          # 模拟被接管
    assert st.heartbeat("w-1") is False


def test_heartbeat_fails_when_stopped(queue):
    st = _state(queue)
    # 未 acquire（status=STOPPED）
    assert st.heartbeat("w-1") is False


# ------------------------------------------------------------------ 停止
def test_stop_request_flow(queue):
    st = _state(queue)
    st.acquire("w-1")
    assert st.stop_requested() is False
    st.request_stop(by="cli")
    assert st.stop_requested() is True
    assert st.get("stop_requested_by") == "cli"
    st.clear_stop()
    assert st.stop_requested() is False


def test_release_clears_owner_pid_and_sets_stopped(queue):
    st = _state(queue)
    st.acquire("w-1")
    assert st.release("w-1") is True
    info = st.status()
    assert info["status"] == "STOPPED"
    assert info["owner"] == ""
    assert info["pid"] is None


def test_release_by_other_owner_is_noop(queue):
    st = _state(queue)
    st.acquire("w-1")
    assert st.release("w-other") is False     # 不是我的锁
    assert st.status()["owner"] == "w-1"


# ------------------------------------------------------------ 重启后持久化
def test_run_record_persists_across_restart(queue):
    st = _state(queue)
    st.acquire("w-1")
    st.record_run(run_id="run-1", status="OK")
    st.release("w-1")

    # 模拟进程退出后重开数据库
    reopened = SchedulerState(queue, timezone=TZ, lock_stale_seconds=180)
    info = reopened.status()
    assert info["run_count"] == 1
    assert info["last_run_id"] == "run-1"
    assert info["last_run_status"] == "OK"
    assert info["status"] == "STOPPED"


def test_run_count_increments(queue):
    st = _state(queue)
    st.record_run(run_id="r1", status="OK")
    st.record_run(run_id="r2", status="PARTIAL_FAILURE", error="boom")
    info = st.status()
    assert info["run_count"] == 2
    assert info["last_run_id"] == "r2"
    assert info["last_run_status"] == "PARTIAL_FAILURE"
    assert info["last_error"] == "boom"


def test_state_survives_new_connection(fresh_queue):
    q1 = fresh_queue("shared.db")
    st1 = _state(q1)
    st1.acquire("w-1")
    st1.set("daily_time", "09:30")
    q1.close()

    q2 = fresh_queue("shared.db")
    st2 = _state(q2)
    assert st2.get("daily_time") == "09:30"
    # 心跳仍是旧的（短暂），但 owner 一定保留
    assert st2.get(rt.K_OWNER) == "w-1"
    q2.close()


# ------------------------------------------------------------ pid / owner id
def test_pid_alive_for_current_process():
    import os

    assert pid_alive(os.getpid()) is True


def test_pid_alive_for_bogus_pid():
    assert pid_alive(0) is False
    assert pid_alive(None) is False
    assert pid_alive("not-a-pid") is False


def test_new_owner_id_is_unique():
    assert new_owner_id() != new_owner_id()
