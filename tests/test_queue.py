"""SQLite 任务队列测试。

覆盖要求：
    B. 数据库可以创建、查询和更新任务
    C. dedup_key 唯一约束有效，重复热点不会创建重复任务
    D. 非法状态转换会被拒绝
    J. 数据库关闭后重新打开，已有任务依然存在
    K. 重启恢复不会重复领取已经处理的任务
"""
from __future__ import annotations

import pytest

from ttauto.queue import (
    COLLECTED,
    CONTENT_GENERATED,
    FAILED,
    PUBLISHED,
    PUBLISHING,
    QUALITY_PASSED,
    READY,
    RUNNING,
    SELECTED,
    UNKNOWN,
    InvalidTransitionError,
    TaskQueue,
    TaskQueueError,
    assert_transition,
    can_transition,
)

from _seed_helpers import write_topic_pass


def _make_task(queue, title="测试热点", **kw):
    kw.setdefault("task_type", "hotspot")
    task, created = queue.create_task(dedup_key=f"k-{title}", title=title, **kw)
    assert created is True
    # V4.1.2：进入 SELECTED 需要选题审核 PASS 记录（本文件测的是状态机，不是规则）
    write_topic_pass(queue, task)
    return task


def _to_ready(queue, task):
    """COLLECTED → SELECTED → CONTENT_GENERATED → QUALITY_PASSED → READY"""
    for s in (SELECTED, CONTENT_GENERATED, QUALITY_PASSED, READY):
        queue.update_status(task.task_id, s)
    return queue.get_task(task.task_id)


# ------------------------------------------------------------------ B
def test_create_get_update_task(queue):
    task = _make_task(queue, "B-创建查询更新")
    assert task.status == COLLECTED
    assert task.attempts == 0

    fetched = queue.get_task(task.task_id)
    assert fetched is not None and fetched.title == "B-创建查询更新"
    assert queue.get_by_dedup_key(task.dedup_key).task_id == task.task_id

    updated = queue.update_status(task.task_id, SELECTED)
    assert updated.status == SELECTED
    assert updated.updated_at is not None

    lst = queue.list_tasks(status=SELECTED)
    assert len(lst) == 1

    stats = queue.stats()
    assert stats["total"] == 1
    assert stats["by_status"][SELECTED] == 1
    assert stats["by_status"][COLLECTED] == 0


def test_create_task_rejects_empty_dedup_key(queue):
    with pytest.raises(TaskQueueError):
        queue.create_task(task_type="hotspot", dedup_key="")


def test_get_missing_task_returns_none(queue):
    assert queue.get_task("nope") is None


def test_update_missing_task_raises(queue):
    with pytest.raises(TaskQueueError):
        queue.update_status("nope", SELECTED)


def test_record_error_and_attempts(queue):
    task = _make_task(queue, "B-错误记录")
    queue.set_error(task.task_id, "网络超时")
    assert queue.get_task(task.task_id).last_error == "网络超时"
    assert queue.increment_attempts(task.task_id) == 1
    assert queue.increment_attempts(task.task_id) == 2


# ------------------------------------------------------------------ C
def test_dedup_key_unique_constraint(queue):
    t1, created1 = queue.create_task(task_type="hotspot", dedup_key="dup-1", title="同一条热点")
    t2, created2 = queue.create_task(task_type="hotspot", dedup_key="dup-1", title="同一条热点")
    assert created1 is True
    assert created2 is False
    assert t1.task_id == t2.task_id
    assert queue.stats()["total"] == 1


def test_same_title_produces_same_dedup_key(queue):
    from ttauto.collector import make_dedup_key, normalize_title

    assert normalize_title("王曼昱横扫佐藤瞳夺冠") == normalize_title("王曼昱横扫佐藤瞳夺冠！")
    assert make_dedup_key("王曼昱横扫佐藤瞳夺冠") == make_dedup_key("王曼昱横扫佐藤瞳夺冠！")

    k1 = make_dedup_key("全国秋粮收获进度过半")
    queue.create_task(task_type="hotspot", dedup_key=k1, title="全国秋粮收获进度过半")
    _, created = queue.create_task(
        task_type="hotspot", dedup_key=make_dedup_key("全国秋粮收获进度过半！"),
        title="全国秋粮收获进度过半！",
    )
    assert created is False
    assert queue.stats()["total"] == 1


# ------------------------------------------------------------------ D
def test_illegal_transition_collected_to_published(queue):
    task = _make_task(queue, "D-非法转换")
    with pytest.raises(InvalidTransitionError):
        queue.update_status(task.task_id, PUBLISHED)
    assert queue.get_task(task.task_id).status == COLLECTED


def test_illegal_transition_ready_to_published(queue):
    task = _make_task(queue, "D-ready跳发布")
    ready = _to_ready(queue, task)
    assert ready.status == READY
    with pytest.raises(InvalidTransitionError):
        queue.update_status(task.task_id, PUBLISHED)


def test_only_publishing_can_publish(queue):
    task = _make_task(queue, "D-发布路径")
    _to_ready(queue, task)
    queue.update_status(task.task_id, RUNNING)
    with pytest.raises(InvalidTransitionError):
        queue.update_status(task.task_id, PUBLISHED)  # RUNNING 不能直接 PUBLISHED
    queue.update_status(task.task_id, PUBLISHING)
    final = queue.update_status(task.task_id, PUBLISHED)
    assert final.status == PUBLISHED


def test_unknown_requires_explicit_confirmation(queue):
    task = _make_task(queue, "D-未知态")
    _to_ready(queue, task)
    queue.update_status(task.task_id, RUNNING)
    queue.update_status(task.task_id, UNKNOWN)
    with pytest.raises(InvalidTransitionError):
        queue.update_status(task.task_id, READY)
    recovered = queue.update_status(task.task_id, READY, confirm_unknown=True)
    assert recovered.status == READY


def test_unknown_is_terminal_for_automation(queue):
    assert can_transition(UNKNOWN, PUBLISHED) is False
    assert can_transition(UNKNOWN, READY) is False
    assert can_transition(PUBLISHED, READY) is False
    assert can_transition(READY, RUNNING) is True
    with pytest.raises(InvalidTransitionError):
        assert_transition(UNKNOWN, READY)


def test_invalid_status_name_rejected(queue):
    from ttauto.queue import TaskStatusError, validate_status

    with pytest.raises(TaskStatusError):
        validate_status("NOT_A_STATUS")


def test_failed_can_retry_to_ready(queue):
    task = _make_task(queue, "D-失败重试")
    queue.update_status(task.task_id, FAILED, error="首轮失败")
    back = queue.update_status(task.task_id, READY)
    assert back.status == READY


# ------------------------------------------------------------------ 领取
def test_claim_next_atomic_single_claim(queue):
    _make_task(queue, "领取-1")
    _to_ready(queue, queue.get_by_dedup_key("k-领取-1"))
    claimed = queue.claim_next(worker_id="w1")
    assert claimed is not None
    assert claimed.status == RUNNING
    assert claimed.attempts == 1
    assert claimed.claimed_by == "w1"
    # 同一任务不会被第二次领取
    assert queue.claim_next(worker_id="w2") is None


def test_claim_next_returns_none_when_empty(queue):
    assert queue.claim_next() is None


def test_claim_next_requires_ready_source(queue):
    with pytest.raises(TaskQueueError):
        queue.claim_next(status_from=COLLECTED)


def test_release_clears_claim(queue):
    _make_task(queue, "释放-1")
    _to_ready(queue, queue.get_by_dedup_key("k-释放-1"))
    claimed = queue.claim_next(worker_id="w1")
    released = queue.release(claimed.task_id)
    assert released.status == READY
    assert released.claimed_by is None
    assert released.claimed_at is None


# ------------------------------------------------------------------ J
def test_persistence_after_reopen(tmp_path):
    db = tmp_path / "persist.db"
    q1 = TaskQueue(db)
    q1.init_db()
    task, _ = q1.create_task(task_type="hotspot", dedup_key="persist-1", title="持久化热点")
    q1.close()

    q2 = TaskQueue(db)
    q2.init_db()
    found = q2.get_task(task.task_id)
    assert found is not None
    assert found.title == "持久化热点"
    assert q2.stats()["total"] == 1
    q2.close()


# ------------------------------------------------------------------ K
def test_restart_recovery_does_not_reclaim_processed(tmp_path):
    db = tmp_path / "recover.db"
    q1 = TaskQueue(db, recover_running_to=READY, recover_publishing_to=UNKNOWN)
    q1.init_db()

    # 已完成的任务
    done, _ = q1.create_task(task_type="hotspot", dedup_key="done-1", title="已完成")
    write_topic_pass(q1, done)
    for s in (SELECTED, CONTENT_GENERATED, QUALITY_PASSED, READY, RUNNING, PUBLISHING, PUBLISHED):
        q1.update_status(done.task_id, s)

    # 领取后进程崩溃（RUNNING 残留）
    mid, _ = q1.create_task(task_type="hotspot", dedup_key="mid-1", title="中断中")
    write_topic_pass(q1, mid)
    for s in (SELECTED, CONTENT_GENERATED, QUALITY_PASSED, READY):
        q1.update_status(mid.task_id, s)
    claimed = q1.claim_next(worker_id="dead-worker")
    assert claimed.task_id == mid.task_id
    q1.close()

    # 重启
    q2 = TaskQueue(db, recover_running_to=READY, recover_publishing_to=UNKNOWN)
    q2.init_db()
    report = q2.recover_interrupted()

    assert report[f"{RUNNING}->{READY}"] == 1
    assert q2.get_task(done.task_id).status == PUBLISHED  # 已完成的不受影响
    assert q2.get_task(mid.task_id).status == READY
    assert q2.stats()["total"] == 2

    # 恢复后只领取到中断那条，且只能领一次
    first = q2.claim_next(worker_id="w-new")
    assert first is not None and first.task_id == mid.task_id
    assert q2.claim_next(worker_id="w-new") is None
    q2.close()


def test_publishing_recovered_as_unknown(tmp_path):
    db = tmp_path / "unknown.db"
    q1 = TaskQueue(db)
    q1.init_db()
    t, _ = q1.create_task(task_type="hotspot", dedup_key="pub-1", title="发布中断")
    write_topic_pass(q1, t)
    for s in (SELECTED, CONTENT_GENERATED, QUALITY_PASSED, READY, RUNNING, PUBLISHING):
        q1.update_status(t.task_id, s)
    q1.close()

    q2 = TaskQueue(db)
    q2.init_db()
    report = q2.recover_interrupted()
    assert report[f"{PUBLISHING}->{UNKNOWN}"] == 1
    recovered = q2.get_task(t.task_id)
    assert recovered.status == UNKNOWN
    assert "禁止自动重试" in (recovered.last_error or "")
    # UNKNOWN 不会被再次领取
    assert q2.claim_next() is None
    q2.close()


def test_recover_specific_worker_only(tmp_path):
    db = tmp_path / "worker.db"
    q = TaskQueue(db)
    q.init_db()
    t, _ = q.create_task(task_type="hotspot", dedup_key="w-1", title="w")
    write_topic_pass(q, t)
    for s in (SELECTED, CONTENT_GENERATED, QUALITY_PASSED, READY):
        q.update_status(t.task_id, s)
    q.claim_next(worker_id="alive")
    report = q.recover_interrupted(worker_id="alive")
    assert report[f"{RUNNING}->{READY}"] == 0
    assert q.get_task(t.task_id).status == RUNNING
    q.close()
