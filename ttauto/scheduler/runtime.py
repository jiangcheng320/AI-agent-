"""调度运行时状态：实例互斥锁、心跳、停止标志与状态查询。

为什么放在 SQLite 而不是额外的 PID 文件？
    * 项目已有 WAL + busy_timeout 的并发约定，复用同一份数据库可以原子地
      做「检查 + 抢占」，不需要再引入文件锁的跨平台差异；
    * 进程重启后状态仍在，`scheduler status` 能如实反映上次运行情况。

不改变任务状态机：本模块只管理调度器自身的运行状态（KV 表）。
"""
from __future__ import annotations

import os
import socket
import uuid
from dataclasses import dataclass
from typing import Any, Dict, Optional, Tuple

from ..timeutil import now_iso, parse_iso
from ..queue import TaskQueue

RUNNING = "RUNNING"
STOPPED = "STOPPED"

STATE_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS scheduler_state (
    key        TEXT PRIMARY KEY,
    value      TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""

#: 运行状态键（全部以字符串存储，便于跨版本兼容）
K_STATUS = "status"
K_OWNER = "owner"
K_PID = "pid"
K_HOST = "host"
K_STARTED_AT = "started_at"
K_HEARTBEAT_AT = "heartbeat_at"
K_STOP_REQUESTED = "stop_requested"
K_LAST_RUN_ID = "last_run_id"
K_LAST_RUN_AT = "last_run_at"
K_LAST_RUN_STATUS = "last_run_status"
K_LAST_ERROR = "last_error"
K_RUN_COUNT = "run_count"

_ALL_KEYS = (
    K_STATUS, K_OWNER, K_PID, K_HOST, K_STARTED_AT, K_HEARTBEAT_AT, K_STOP_REQUESTED,
    K_LAST_RUN_ID, K_LAST_RUN_AT, K_LAST_RUN_STATUS, K_LAST_ERROR, K_RUN_COUNT,
)


def pid_alive(pid: Optional[int]) -> bool:
    """判断进程是否仍存活。Windows 用 OpenProcess/GetExitCodeProcess，不依赖第三方库。"""
    try:
        pid = int(pid)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    if os.name == "nt":  # pragma: no cover - 平台相关
        try:
            import ctypes

            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            STILL_ACTIVE = 259
            kernel32 = ctypes.windll.kernel32
            handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
            if not handle:
                return False
            try:
                code = ctypes.c_ulong()
                if kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                    return code.value == STILL_ACTIVE
                return False
            finally:
                kernel32.CloseHandle(handle)
        except Exception:  # pragma: no cover - 极端环境
            return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def new_owner_id() -> str:
    """生成一个实例标识：主机名 + pid + 短随机串。"""
    return f"{socket.gethostname()}-{os.getpid()}-{uuid.uuid4().hex[:6]}"


def _local_pid_state(host: Optional[str], pid: Any) -> str:
    """Local process evidence only; unknown is never proof of exit."""
    if not host or host != socket.gethostname():
        return "unknown"
    try:
        number = int(pid)
    except (TypeError, ValueError, OverflowError):
        return "unknown"
    if number <= 0 or number > 2147483647:
        return "unknown"
    if os.name == "nt":
        # Legacy Windows probe cannot distinguish access denied from absence.
        return "alive" if pid_alive(number) else "unknown"
    try:
        os.kill(number, 0)
    except ProcessLookupError:
        return "absent"
    except (OSError, OverflowError):
        return "unknown"
    return "alive"


@dataclass
class AcquireResult:
    ok: bool
    reason: str
    taken_over: bool = False


class SchedulerState:
    """调度器运行状态的持久化访问层。"""

    def __init__(
        self,
        queue: TaskQueue,
        *,
        timezone: str = "Asia/Shanghai",
        lock_stale_seconds: int = 180,
    ) -> None:
        self.queue = queue
        self.timezone = timezone
        self.lock_stale_seconds = int(lock_stale_seconds)

    # ------------------------------------------------------------ 基础 KV
    @property
    def conn(self):
        return self.queue.conn

    def _now(self) -> str:
        return now_iso(self.timezone)

    def init_db(self) -> "SchedulerState":
        """V4.1.4 / P0-5：结构已就绪时零 DDL。

        本类复用 ``queue.conn``，因此连接层的只读/可写判定与队列完全一致。
        """
        from .. import db_guard

        if not db_guard.missing_schema(self.conn, (("scheduler_state", None),)):
            return self
        db_guard.assert_ddl_allowed(self.queue.db_path)
        self.conn.executescript(STATE_TABLE_SQL)
        return self

    def get(self, key: str, default: Optional[str] = None) -> Optional[str]:
        row = self.conn.execute(
            "SELECT value FROM scheduler_state WHERE key = ?", (key,)
        ).fetchone()
        return row["value"] if row else default

    def set(self, key: str, value: Any) -> None:
        self.conn.execute(
            "INSERT INTO scheduler_state(key, value, updated_at) VALUES(?,?,?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value, "
            "updated_at = excluded.updated_at",
            (key, str(value), self._now()),
        )

    def get_all(self) -> Dict[str, str]:
        rows = self.conn.execute(
            "SELECT key, value FROM scheduler_state"
        ).fetchall()
        return {r["key"]: r["value"] for r in rows}

    # -------------------------------------------------------- 心跳新鲜度
    def heartbeat_age_seconds(self) -> Optional[float]:
        hb = self.get(K_HEARTBEAT_AT)
        if not hb:
            return None
        try:
            return (parse_iso(self._now()) - parse_iso(hb)).total_seconds()
        except (TypeError, ValueError):
            return None

    def lock_is_stale(self) -> bool:
        """心跳异常或已确认本机进程不存在；不等同允许自动接管。"""
        age = self.heartbeat_age_seconds()
        if age is None:
            return True
        if age > self.lock_stale_seconds:
            return True
        return _local_pid_state(self.get(K_HOST), self.get(K_PID)) == "absent"

    def is_running(self) -> bool:
        if (self.get(K_STATUS) or STOPPED) != RUNNING:
            return False
        return not self.lock_is_stale()

    # ------------------------------------------------------------ 抢占
    def acquire(
        self,
        owner: Optional[str] = None,
        *,
        pid: Optional[int] = None,
        force: bool = False,
    ) -> AcquireResult:
        """尝试取得调度实例锁。

        * 当前无实例 / 确认本机进程不存在 / 同一 owner、主机、PID → 成功；
        * 心跳过期不等同进程退出。远端或未知进程不自动接管；force 保留显式覆盖。
        """
        self.init_db()
        owner = owner or new_owner_id()
        pid = os.getpid() if pid is None else int(pid)
        with self.queue._tx():
            current_status = self.get(K_STATUS) or STOPPED
            current_owner = self.get(K_OWNER)

            if current_status == RUNNING and not force:
                if current_owner == owner:
                    if self.get(K_HOST) != socket.gethostname() or self.get(K_PID) != str(pid):
                        return AcquireResult(False, "同名实例身份不匹配，拒绝续约")
                    self.set(K_HEARTBEAT_AT, self._now())
                    return AcquireResult(True, "同一实例续约", taken_over=False)
                # Stale heartbeat is diagnostic, not evidence that workers exited.
                if _local_pid_state(self.get(K_HOST), self.get(K_PID)) != "absent":
                    return AcquireResult(
                        False,
                        f"已有调度实例在运行（owner={current_owner} pid={self.get(K_PID)} "
                        f"心跳年龄={self.heartbeat_age_seconds()}s）；未确认旧进程退出，拒绝自动接管",
                        taken_over=False,
                    )
                self._write_running(owner, pid)
                return AcquireResult(True, f"接管了失效实例（owner={current_owner}）", taken_over=True)

            self._write_running(owner, pid)
            return AcquireResult(True, "取得调度实例锁", taken_over=False)

    def _write_running(self, owner: str, pid: int) -> None:
        ts = self._now()
        self.set(K_STATUS, RUNNING)
        self.set(K_OWNER, owner)
        self.set(K_PID, pid)
        self.set(K_HOST, socket.gethostname())
        if not self.get(K_STARTED_AT):
            self.set(K_STARTED_AT, ts)
        self.set(K_HEARTBEAT_AT, ts)
        self.set(K_STOP_REQUESTED, "0")

    def heartbeat(self, owner: str) -> bool:
        """刷新心跳；若锁已被他人接管则返回 ``False``（调用方应退出）。"""
        with self.queue._tx():
            current_owner = self.get(K_OWNER)
            if not owner or current_owner != owner:
                return False
            if (self.get(K_STATUS) or STOPPED) != RUNNING:
                return False
            self.set(K_HEARTBEAT_AT, self._now())
            return True

    def release(self, owner: Optional[str] = None, *, status: str = STOPPED) -> bool:
        """释放实例锁。传入 owner 时只释放属于自己的锁。"""
        with self.queue._tx():
            current_owner = self.get(K_OWNER)
            if owner is not None and current_owner != owner:
                return False
            self.set(K_STATUS, status)
            self.set(K_STOP_REQUESTED, "0")
            self.set(K_HEARTBEAT_AT, self._now())
            self.set(K_OWNER, "")
            self.set(K_PID, "")
            return True

    # ------------------------------------------------------------ 停止
    def request_stop(self, *, by: str = "cli", expected_owner: Optional[str] = None) -> bool:
        """Atomically request stop; a targeted request must still match a running owner."""
        self.init_db()
        with self.queue._tx():
            if expected_owner is not None and (
                    not expected_owner or self.get(K_OWNER) != expected_owner
                    or self.get(K_STATUS) != RUNNING):
                return False
            self.set(K_STOP_REQUESTED, "1")
            self.set("stop_requested_by", by)
            return True

    def clear_stop(self) -> None:
        self.set(K_STOP_REQUESTED, "0")

    def stop_requested(self) -> bool:
        return (self.get(K_STOP_REQUESTED) or "0") == "1"

    # ------------------------------------------------------------ 记录
    def record_run(self, *, run_id: str, status: str, error: str = "",
                   expected_owner: Optional[str] = None) -> bool:
        """Commit the shared run summary atomically; optionally require its owner."""
        with self.queue._tx():
            if expected_owner is not None and (
                    not expected_owner or self.get(K_OWNER) != expected_owner
                    or self.get(K_STATUS) != RUNNING):
                return False
            self.set(K_LAST_RUN_ID, run_id)
            self.set(K_LAST_RUN_AT, self._now())
            self.set(K_LAST_RUN_STATUS, status)
            if error:
                self.set(K_LAST_ERROR, str(error)[:1000])
            try:
                count = int(self.get(K_RUN_COUNT) or "0")
            except (TypeError, ValueError):
                count = 0
            self.set(K_RUN_COUNT, count + 1)
            return True

    def write_daily_if_current(self, *, owner: str, run_id: str, write) -> bool:
        """Serialize a daily-file update with scheduler owner and summary changes.

        Only the file callback runs here; it must not start a database transaction.
        Files are not rolled back if a later database commit fails.
        """
        with self.queue._tx():
            if (not owner or not run_id or self.get(K_OWNER) != owner
                    or self.get(K_STATUS) != RUNNING
                    or self.get(K_LAST_RUN_ID) != run_id):
                return False
            write()
            return True

    # ------------------------------------------------------------ 状态
    def status(self) -> Dict[str, Any]:
        data = self.get_all()
        status = data.get(K_STATUS) or STOPPED
        pid_raw = data.get(K_PID) or ""
        try:
            pid: Optional[int] = int(pid_raw) if pid_raw else None
        except (TypeError, ValueError):
            pid = None
        pid_state = _local_pid_state(data.get(K_HOST), pid)
        age = self.heartbeat_age_seconds()
        running = status == RUNNING and not self.lock_is_stale()
        try:
            run_count = int(data.get(K_RUN_COUNT) or "0")
        except (TypeError, ValueError):
            run_count = 0
        return {
            "status": RUNNING if running else STOPPED,
            "raw_status": status,
            "running": running,
            "owner": data.get(K_OWNER) or "",
            "pid": pid,
            "pid_alive": pid_state == "alive",
            "pid_state": pid_state,
            "host": data.get(K_HOST) or "",
            "started_at": data.get(K_STARTED_AT) or "",
            "heartbeat_at": data.get(K_HEARTBEAT_AT) or "",
            "heartbeat_age_seconds": round(age, 1) if age is not None else None,
            "lock_stale_seconds": self.lock_stale_seconds,
            "lock_stale": self.lock_is_stale(),
            "stop_requested": self.stop_requested(),
            "last_run_id": data.get(K_LAST_RUN_ID) or "",
            "last_run_at": data.get(K_LAST_RUN_AT) or "",
            "last_run_status": data.get(K_LAST_RUN_STATUS) or "",
            "last_error": data.get(K_LAST_ERROR) or "",
            "run_count": run_count,
            # 由守护进程写入的「下次执行时刻」，调度未跑过时为空
            "next_daily_run_at": data.get("next_daily_run_at") or "",
            "daily_time": data.get("daily_time") or "",
            "timezone": self.timezone,
            "db_path": str(self.queue.db_path),
        }


__all__ = [
    "SchedulerState", "AcquireResult", "pid_alive", "new_owner_id",
    "RUNNING", "STOPPED", "STATE_TABLE_SQL",
]
