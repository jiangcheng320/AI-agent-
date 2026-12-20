"""B-R 测试辅助：为直调 generate() 提供带 PASS 记录的 TaskQueue。

仅用于隔离副本上的测试夹具。R 层要求 generate 从权威来源（queue）
读取审核记录；原先直调、不带 queue 的用例会在 R 闸门被拒，
后续层（标题校验、证据闸门、模型错误）覆盖不到。

这里只写记录，不改任何审核规则。
"""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Mapping, Optional, Union

from _seed_helpers import collection_payload, write_topic_pass


def _as_clock(now: Any) -> datetime:
    if now is None:
        from ttauto.timeutil import get_tz
        return datetime.now(get_tz("Asia/Shanghai"))
    if isinstance(now, datetime):
        return now
    return datetime.fromisoformat(str(now))


def passing_queue_for(
    tmp_path: Union[str, Path],
    topic: Mapping[str, Any],
    *,
    now: Any = None,
    checked_at: Optional[str] = None,
    db_name: Optional[str] = None,
):
    """建一个临时 TaskQueue，写入与 topic['task_id'] 对应的合规 PASS。

    若传入 ``now``，采集时间与 checked_at 都以该时钟为基准，
    避免与 generate(..., now=) 的同源时钟打架。
    """
    from ttauto.queue import TaskQueue
    from ttauto.timeutil import to_iso

    tmp_path = Path(tmp_path)
    tmp_path.mkdir(parents=True, exist_ok=True)
    q = TaskQueue(tmp_path / (db_name or f"br_pass_{uuid.uuid4().hex}.db"))
    q.init_db()

    tid = str(topic.get("task_id") or "").strip()
    if not tid:
        raise ValueError("passing_queue_for: topic 缺少 task_id，无法绑定审核记录")

    title = str(topic.get("title") or topic.get("trend_id") or tid)
    payload = collection_payload(title=title)
    if now is not None:
        clock = _as_clock(now)
        payload["collected_at"] = to_iso(clock - timedelta(hours=2))
        if checked_at is None:
            checked_at = to_iso(clock - timedelta(minutes=30))

    task, _created = q.create_task(
        task_type=str(topic.get("task_type") or "hotspot"),
        dedup_key=f"br-pass:{tid}:{uuid.uuid4().hex[:8]}",
        title=title,
        source=topic.get("source"),
        source_url=topic.get("source_url"),
        trend_id=topic.get("trend_id"),
        payload=payload,
        task_id=tid,
    )
    write_topic_pass(q, task, checked_at=checked_at)
    return q
