"""线程安全的 SQLite 连接持有器（每线程一条连接）。

为什么需要它？
    APScheduler 的阻塞调度器在**工作线程池**里执行任务（心跳、每日运行、采集）。
    sqlite3 的连接默认 ``check_same_thread=True``，只能在创建它的线程里使用；
    主线程里建好一条连接交给后台任务复用，会直接抛：

        ProgrammingError: SQLite objects created in a thread can only be used
        in that same thread.

    这类错误在单元测试里很难暴露——测试通常直接在主线程调用 ``_daily_tick()``，
    只有真正把调度器跑起来（``scheduler start``）才会崩。所以必须从连接层解决。

为什么不用 ``check_same_thread=False``？
    那个参数只是「允许跨线程使用同一个连接」，并不会让连接变成线程安全的：
    两个线程仍会交错使用同一条连接、同一个隐式事务，可能把事务边界搅乱。
    每线程独立连接 + SQLite 自身的文件锁（配合 WAL 与 busy_timeout）才是正确做法。

并发语义不变：
    写入仍然由 SQLite 的 ``BEGIN IMMEDIATE`` 与 ``busy_timeout`` 串行化，与阶段 2
    的并发约定（D-009）一致，连接生命周期锁不用于 SQL 执行。
"""
from __future__ import annotations

import sqlite3
import threading
import warnings
from contextlib import contextmanager
from typing import Callable


class _ConnectionLease:
    """仅由所属线程的 thread-local 字典持有；全局不保留连接强引用。"""

    def __init__(self, conn, lock, active):
        self.conn = conn
        self.lock = lock
        self.active = active
        self.token = object()
        self.closed = False

    def close_locked(self):
        if not self.closed:
            self.conn.close()
            self.closed = True
            self.active.discard(self.token)

    def close(self):
        with self.lock:
            self.close_locked()

    def __del__(self):
        # CPython 的线程退出会清理本线程的 local 字典。尽力兜底；
        # 显式 close_current_thread 仍是确定性的资源释放入口。
        try:
            self.close()
        except Exception:
            warnings.warn("SQLite owner-thread cleanup failed", ResourceWarning)


class ThreadLocalSQLite:
    """每线程独立连接；线程结束时清理，禁止跨线程关闭活动连接。"""

    def __init__(self, opener: Callable[[], sqlite3.Connection]) -> None:
        self._opener = opener
        self._local = threading.local()
        self._active = set()
        self._lock = threading.Lock()

    @property
    def conn(self) -> sqlite3.Connection:
        borrowed = getattr(self._local, "borrowed", None)
        if borrowed is not None:
            return borrowed
        lease = getattr(self._local, "lease", None)
        if lease is None:
            with self._lock:
                lease = _ConnectionLease(self._opener(), self._lock, self._active)
                self._active.add(lease.token)
                self._local.lease = lease
        return lease.conn

    @contextmanager
    def borrow_transaction(self, proxy, owner):
        """Temporarily route this thread through a guarded shared transaction."""
        if getattr(self._local, "borrowed", None) is not None:
            raise RuntimeError("nested transaction borrowing is forbidden")
        lease = getattr(self._local, "lease", None)
        if lease is not None and lease.conn is not owner and lease.conn.in_transaction:
            raise RuntimeError("cannot replace an active transaction")
        self._local.borrowed = proxy
        try:
            yield
        finally:
            del self._local.borrowed

    @property
    def thread_count(self) -> int:
        """尚未确认关闭的连接数（含清理失败的连接）。"""
        with self._lock:
            return len(self._active)

    def close(self) -> None:
        """停止并等待其它使用线程结束后调用；失败必须显式报告。"""
        if getattr(self._local, "borrowed", None) is not None:
            raise RuntimeError("cannot close a borrowed transaction")
        lease = getattr(self._local, "lease", None)
        with self._lock:
            own = {lease.token} if lease is not None else set()
            if self._active - own:
                raise RuntimeError("SQLite connections remain in other threads or cleanup failed")
            if lease is not None:
                lease.close_locked()
        self._local.lease = None

    def close_current_thread(self) -> None:
        """只关闭当前线程的连接；失败保留追踪，允许调用方重试。"""
        if getattr(self._local, "borrowed", None) is not None:
            raise RuntimeError("cannot close a borrowed transaction")
        lease = getattr(self._local, "lease", None)
        if lease is not None:
            lease.close()
            self._local.lease = None


__all__ = ["ThreadLocalSQLite"]
