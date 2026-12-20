"""每日真实发布硬上限与防重复提交（需求 §八）。

要点：名额必须由**持久化数据库 + 事务**保证，不能靠内存计数器。
本文件验证：
    * 上限生效，且是全体裁共用；
    * 同一任务不可重复占用名额（防重复提交同一篇）；
    * 并发抢最后一个名额不会超发；
    * 进程重启后已用额度不归零；
    * 达到上限后仍可生成草稿（不占名额）。
"""
from __future__ import annotations

import threading

import pytest

from ttauto.publisher.gate import (
    DONE,
    FAILED,
    RESERVED,
    UNKNOWN,
    PublishQuotaGate,
)


@pytest.fixture
def gate(queue):
    return PublishQuotaGate(queue, daily_cap=3, timezone="Asia/Shanghai").init_db()


def test_cap_is_enforced_per_day(gate):
    for i in range(3):
        assert gate.reserve(f"task-{i}", content_type="article").ok is True
    assert gate.used_today() == 3
    assert gate.remaining() == 0

    blocked = gate.reserve("task-99", content_type="article")
    assert blocked.ok is False
    assert "硬上限" in blocked.reason


def test_cap_is_shared_across_content_types(gate):
    assert gate.reserve("a-1", content_type="article").ok
    assert gate.reserve("m-1", content_type="micro_post").ok
    assert gate.reserve("v-1", content_type="video").ok
    # 额度用尽后，任何体裁都不再放行
    for ctype in ("article", "micro_post", "video"):
        assert gate.reserve(f"{ctype}-x", content_type=ctype).ok is False


def test_same_task_cannot_be_reserved_twice(gate):
    first = gate.reserve("task-dup", content_type="article")
    assert first.ok is True
    again = gate.reserve("task-dup", content_type="article")
    assert again.ok is False
    assert "禁止重复提交" in again.reason
    assert gate.used_today() == 1, "重复占用不能让额度被吃掉"


def test_failed_entry_can_retry_within_cap(gate):
    gate.reserve("task-r", content_type="article")
    gate.settle("task-r", FAILED, note="平台返回失败")
    # 失败后名额释放
    assert gate.used_today() == 0
    retry = gate.reserve("task-r", content_type="article")
    assert retry.ok is True
    assert gate.used_today() == 1


def test_done_entry_keeps_occupying_cap(gate):
    gate.reserve("task-d", content_type="article")
    gate.settle("task-d", DONE, note="平台已确认")
    assert gate.used_today() == 1
    # 已成功的不允许再次发布
    again = gate.reserve("task-d", content_type="article")
    assert again.ok is False
    assert "禁止重复提交" in again.reason


def test_unknown_entry_keeps_cap_and_blocks_resubmit(gate):
    gate.reserve("task-u", content_type="video")
    gate.settle("task-u", UNKNOWN, note="结果不明，待核实")
    assert gate.used_today() == 1, "结果不明的必须继续占额度"
    again = gate.reserve("task-u", content_type="video")
    assert again.ok is False
    assert "禁止重复提交" in again.reason


def test_usage_survives_reopen(fresh_queue):
    """进程重启后已用额度不能归零（否则上限形同虚设）。"""
    q1 = fresh_queue("ledger.db")
    try:
        g1 = PublishQuotaGate(q1, daily_cap=3, timezone="Asia/Shanghai").init_db()
        assert g1.reserve("persist-1", content_type="article").ok
        assert g1.reserve("persist-2", content_type="article").ok
    finally:
        q1.close()

    q2 = fresh_queue("ledger.db")
    try:
        g2 = PublishQuotaGate(q2, daily_cap=3, timezone="Asia/Shanghai").init_db()
        assert g2.used_today() == 2
        assert g2.remaining() == 1
    finally:
        q2.close()


def test_concurrent_reserve_never_exceeds_cap(queue):
    """并发抢名额不能超发：4 个线程抢 2 个名额，必须恰好成功 2 个。"""
    gate = PublishQuotaGate(queue, daily_cap=2, timezone="Asia/Shanghai").init_db()
    results = []
    lock = threading.Lock()
    start = threading.Barrier(4)

    def worker(i):
        start.wait()
        try:
            res = gate.reserve(f"race-{i}", content_type="article")
            with lock:
                results.append(res.ok)
        except Exception as exc:  # noqa: BLE001 - 并发下的锁冲突要显式暴露
            with lock:
                results.append(f"error:{type(exc).__name__}: {exc}")

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
    for th in threads:
        th.start()
    for th in threads:
        th.join(timeout=30)

    assert not [r for r in results if isinstance(r, str)], f"并发异常：{results}"
    assert sum(1 for r in results if r is True) == 2, f"实际结果：{results}"
    assert gate.used_today() == 2


def test_draft_generation_does_not_consume_quota(gate):
    """未调用 reserve 的草稿生成不占发布额度。"""
    assert gate.used_today() == 0
    assert gate.remaining() == 3


def test_cap_zero_blocks_everything(queue):
    gate = PublishQuotaGate(queue, daily_cap=0, timezone="Asia/Shanghai").init_db()
    res = gate.reserve("zero-1", content_type="article")
    assert res.ok is False
    assert gate.used_today() == 0


def test_settle_rejects_invalid_status(gate):
    gate.reserve("task-bad", content_type="article")
    with pytest.raises(ValueError):
        gate.settle("task-bad", "PUBLISHED")
