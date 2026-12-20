"""真实发布的名额闸门（每日硬上限 + 防重复提交）。

为什么必须落在数据库里？
    需求要求「每日真实发布硬上限默认 10 篇，全体裁共用」，「必须由持久化数据库、
    事务和并发控制保证，而不是只依赖提示词或内存计数器」。
    内存计数器在进程重启后归零、在多实例下各算各的，等于没有上限。

设计：
    * ``publish_ledger`` 表记录每一次"准备发布"的名额占用。
    * ``task_id`` 上有唯一索引 —— 同一个任务不可能被占用两次名额，
      从根上杜绝"重复提交同一篇"。
    * ``reserve()`` 在 ``BEGIN IMMEDIATE`` 事务里「先数当日已占用名额，再插入」，
      并发时由 SQLite 的写锁串行化，不会出现两个进程同时抢到最后一个名额。
    * 名额只在**真实发布**前占用；草稿生成、审核、READY 都不占名额。

状态机（与任务状态机解耦）：
    RESERVED → DONE      平台侧拿到可核验的成功结果
    RESERVED → FAILED    平台侧明确失败，可人工重试（重新 reserve）
    RESERVED → UNKNOWN   结果不明，必须先核实；**不允许**自动重发

本阶段 ``publisher.enabled=false``，闸门存在但不会被真实调用方触发；
它的行为由单元测试与 ``PublishGate`` 自检覆盖。
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

from ..queue import TaskQueue
from ..timeutil import now_iso

LEDGER_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS publish_ledger (
    entry_id     TEXT PRIMARY KEY,
    task_id      TEXT NOT NULL,
    day          TEXT NOT NULL,
    content_type TEXT,
    status       TEXT NOT NULL,
    created_at   TEXT NOT NULL,
    updated_at   TEXT NOT NULL,
    note         TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_publish_ledger_task
    ON publish_ledger(task_id);
CREATE INDEX IF NOT EXISTS ix_publish_ledger_day
    ON publish_ledger(day, status);
"""

RESERVED = "RESERVED"
DONE = "DONE"
FAILED = "FAILED"
UNKNOWN = "UNKNOWN"

#: 占用名额的状态。
#: ``UNKNOWN``（结果不明）**必须**继续占额度：它有可能已经真的发出去了，
#: 若把它当作"没发"就会让上限被绕过（一直返回未知就能无限发）。
#: 只有人工核实为 ``FAILED`` 之后才释放名额。
_OCCUPYING = (RESERVED, DONE, UNKNOWN)


@dataclass
class ReserveResult:
    ok: bool
    reason: str = ""
    entry_id: str = ""
    used: int = 0
    cap: int = 0

    @property
    def remaining(self) -> int:
        return max(0, int(self.cap) - int(self.used))


class PublishQuotaGate:
    """每日真实发布名额闸门。"""

    def __init__(self, queue: TaskQueue, *, daily_cap: int = 10,
                 timezone: str = "Asia/Shanghai") -> None:
        self.queue = queue
        self.daily_cap = int(daily_cap)
        self.timezone = timezone

    # ------------------------------------------------------------ 建表
    def init_db(self) -> "PublishQuotaGate":
        """V4.1.4 / P0-5：结构已就绪时零 DDL。"""
        from .. import db_guard

        if not db_guard.missing_schema(self.queue.conn, (("publish_ledger", None),)):
            return self
        db_guard.assert_ddl_allowed(self.queue.db_path)
        self.queue.conn.executescript(LEDGER_TABLE_SQL)
        return self

    def _today(self) -> str:
        return now_iso(self.timezone)[:10]

    # ------------------------------------------------------------ 查询
    def used_today(self, day: Optional[str] = None) -> int:
        """当日已占用的真实发布名额数（含已成功与占位中，不含失败）。"""
        day = day or self._today()
        placeholders = ",".join("?" for _ in _OCCUPYING)
        row = self.queue.conn.execute(
            f"SELECT COUNT(*) c FROM publish_ledger WHERE day = ? "
            f"AND status IN ({placeholders})",
            (day, *_OCCUPYING),
        ).fetchone()
        return int(row["c"]) if row else 0

    def remaining(self, day: Optional[str] = None) -> int:
        return max(0, self.daily_cap - self.used_today(day))

    def status_of(self, task_id: str) -> Optional[str]:
        row = self.queue.conn.execute(
            "SELECT status FROM publish_ledger WHERE task_id = ?", (task_id,)
        ).fetchone()
        return str(row["status"]) if row else None

    def entries(self, day: Optional[str] = None) -> List[Dict[str, Any]]:
        day = day or self._today()
        rows = self.queue.conn.execute(
            "SELECT * FROM publish_ledger WHERE day = ? ORDER BY created_at ASC", (day,)
        ).fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------ 写入
    def reserve(self, task_id: str, *, content_type: str = "",
                day: Optional[str] = None) -> ReserveResult:
        """为一次真实发布占用名额。

        事务内「数 → 判 → 插」，保证并发下不会超发、也不会重复占用同一任务。
        """
        self.init_db()
        day = day or self._today()
        now = now_iso(self.timezone)

        conn = self.queue.conn
        conn.execute("BEGIN IMMEDIATE")
        try:
            existing = conn.execute(
                "SELECT entry_id, status FROM publish_ledger WHERE task_id = ?",
                (task_id,),
            ).fetchone()
            if existing is not None:
                st = str(existing["status"])
                # 已成功或占位中：不允许重复占用（防止重复提交同一篇）
                if st in _OCCUPYING:
                    conn.execute("ROLLBACK")
                    return ReserveResult(
                        ok=False, used=self.used_today(day), cap=self.daily_cap,
                        reason=f"该任务已占用发布名额（status={st}），禁止重复提交",
                    )
                # FAILED 的重试：把旧记录改回 RESERVED（仍占一个名额）。
                # 事务仍然开着，这里直接 UPDATE，不要再 BEGIN 也不要先 ROLLBACK。
                placeholders = ",".join("?" for _ in _OCCUPYING)
                row = conn.execute(
                    f"SELECT COUNT(*) c FROM publish_ledger WHERE day = ? "
                    f"AND status IN ({placeholders})",
                    (day, *_OCCUPYING),
                ).fetchone()
                used = int(row["c"]) if row else 0
                if used >= self.daily_cap:
                    conn.execute("ROLLBACK")
                    return ReserveResult(
                        ok=False, used=used, cap=self.daily_cap,
                        reason=f"当日真实发布已达硬上限 {self.daily_cap}，需次日或人工放开",
                    )
                conn.execute(
                    "UPDATE publish_ledger SET status = ?, updated_at = ?, "
                    "content_type = coalesce(?, content_type) WHERE task_id = ?",
                    (RESERVED, now, content_type or None, task_id),
                )
                conn.execute("COMMIT")
                return ReserveResult(ok=True, entry_id=str(existing["entry_id"]),
                                     used=used + 1, cap=self.daily_cap)

            placeholders = ",".join("?" for _ in _OCCUPYING)
            row = conn.execute(
                f"SELECT COUNT(*) c FROM publish_ledger WHERE day = ? "
                f"AND status IN ({placeholders})",
                (day, *_OCCUPYING),
            ).fetchone()
            used = int(row["c"]) if row else 0
            if used >= self.daily_cap:
                conn.execute("ROLLBACK")
                return ReserveResult(
                    ok=False, used=used, cap=self.daily_cap,
                    reason=f"当日真实发布已达硬上限 {self.daily_cap}，需次日或人工放开",
                )
            entry_id = uuid.uuid4().hex
            conn.execute(
                "INSERT INTO publish_ledger(entry_id, task_id, day, content_type, "
                "status, created_at, updated_at, note) VALUES(?,?,?,?,?,?,?,?)",
                (entry_id, task_id, day, content_type or None, RESERVED, now, now, ""),
            )
            conn.execute("COMMIT")
            return ReserveResult(ok=True, entry_id=entry_id, used=used + 1,
                                 cap=self.daily_cap)
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except Exception:  # pragma: no cover
                pass
            raise

    def settle(self, task_id: str, status: str, *, note: str = "") -> bool:
        """结算一次占位：DONE / FAILED / UNKNOWN。"""
        if status not in (DONE, FAILED, UNKNOWN):
            raise ValueError(f"非法的结算状态：{status!r}")
        self.init_db()
        cur = self.queue.conn.execute(
            "UPDATE publish_ledger SET status = ?, updated_at = ?, note = ? "
            "WHERE task_id = ?",
            (status, now_iso(self.timezone), note, task_id),
        )
        return cur.rowcount > 0

    def overview(self, day: Optional[str] = None) -> Dict[str, Any]:
        day = day or self._today()
        used = self.used_today(day)
        return {
            "day": day,
            "cap": self.daily_cap,
            "used": used,
            "remaining": max(0, self.daily_cap - used),
            "entries": self.entries(day),
        }


__all__ = [
    "PublishQuotaGate", "ReserveResult", "LEDGER_TABLE_SQL",
    "RESERVED", "DONE", "FAILED", "UNKNOWN",
]
