"""D-060 R1（负责人 03:44 / 12-04 重申）：补图晋级的单连接单事务。

普通 ``illustrate-promote`` 的「新图登记 → 稿件引用替换 → 旧图 supersede → 复审/授权 → 状态变更 READY」
必须在**同一条连接、同一个事务**里完成：审核全部通过才 ``COMMIT``，任何一步失败（含异常）整体
``ROLLBACK``。审核不过时新图文件可以留在磁盘上，但库里不登记。

做法：素材登记表（``MediaRegistry``）与任务队列（``TaskQueue``）原本各自持有线程连接、各自
``BEGIN IMMEDIATE … COMMIT``。进入本事务时：

* 两者必须指向同一个库文件、都可写，否则**拒绝开始**（失败关闭，不出图、不写库）；
* 在登记表的当前线程连接上执行 ``BEGIN IMMEDIATE``（外层事务，持写锁直到结束）；
* 把两者**当前线程**的连接临时换成同一个 :class:`_SavepointConn` 代理（只换各自
  ``ThreadLocalSQLite`` 里本线程的那一格，包装对象/替身照样生效；换完逐一核对，对不上就拒绝开始）：内部方法里的 ``BEGIN`` / ``COMMIT`` /
  ``ROLLBACK`` 被改写为 ``SAVEPOINT`` / ``RELEASE`` / ``ROLLBACK TO``，使各方法原有的「整批成功或整批
  回滚」语义保持不变，但都不会真正提交；``commit()``、``executescript``（会隐式提交）一律拒绝；
* 结束时只有调用方显式 :meth:`PromoteTransaction.mark_commit` 且没有异常才真正 ``COMMIT``，
  否则 ``ROLLBACK``；两者的连接持有器恢复原样。

不改任何判定口径：只改变写入何时生效。
"""
from __future__ import annotations

import itertools
import re
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, List, Optional

_BEGIN = re.compile(r"^\s*BEGIN(\s+(DEFERRED|IMMEDIATE|EXCLUSIVE))?(\s+TRANSACTION)?\s*;?\s*$", re.I)
_COMMIT = re.compile(r"^\s*(COMMIT|END)(\s+TRANSACTION)?\s*;?\s*$", re.I)
_ROLLBACK = re.compile(r"^\s*ROLLBACK(\s+TRANSACTION)?\s*;?\s*$", re.I)


class PromoteTransactionError(RuntimeError):
    """无法建立或维持单连接单事务（失败关闭）。"""


class PromoteTransactionBroken(PromoteTransactionError):
    """D-063b B4：外层事务被提前结束（如经未改写的语句真正提交了）。此前的写入可能已经生效，
    **不能**声称「整体回滚」；调用方须如实报告并要求人工核查。"""


#: 测试注入点：真正 ``COMMIT`` 之前调用（生产恒为 None）。用于验证「提交本身失败」也整体回滚。
_pre_commit_hook = None


class _SavepointConn:
    """把内部方法的事务语句改写为保存点的连接代理（只在外层事务存续期间使用）。"""

    def __init__(self, conn: sqlite3.Connection, txn: "PromoteTransaction", guard: Any = None) -> None:
        self._conn = conn
        self._txn = txn
        self._guard = guard          # D-064 T1：外层事务的授权守卫（None 时不经守卫，仅用于单元构造）
        self._stack: List[str] = []
        self._seq = itertools.count(1)

    def _ensure_live(self) -> None:
        """D-063b B4：外层事务必须仍然存续；否则标记 broken 并报错（此后任何语句都不再执行）。"""
        if self._txn.state == "broken":
            raise PromoteTransactionBroken("单事务已被提前结束，拒绝继续执行（此前写入可能已生效）")
        if not self._conn.in_transaction:
            self._txn.state = "broken"
            raise PromoteTransactionBroken("检测到外层事务已被提前结束（此前写入可能已经生效，不是回滚），失败关闭")

    def _run(self, fn: Any, *args: Any) -> Any:
        self._ensure_live()
        mark = len(self._guard.denied) if self._guard is not None else 0
        try:
            out = fn(*args)
        except sqlite3.DatabaseError as exc:
            if self._guard is not None and len(self._guard.denied) > mark:
                # D-064 T1：授权守卫在编译期拒绝了事务控制语句（任何写法）；外层事务未被结束
                raise PromoteTransactionError(
                    "单事务内不允许事务控制语句（COMMIT/END/ROLLBACK/BEGIN/SAVEPOINT/RELEASE），已在编译期拒绝，失败关闭") from exc
            raise
        self._ensure_live()
        return out

    def _own(self, sql: str) -> None:
        """代理自己的保存点语句（改写结果），在守卫的放行区内执行。"""
        if self._guard is None:
            self._conn.execute(sql)
            return
        with self._guard.allow():
            self._conn.execute(sql)

    def execute(self, sql: str, *args: Any) -> Any:
        if not isinstance(sql, str):
            self._txn._check_open()
            return self._run(self._conn.execute, sql, *args)
        if _BEGIN.match(sql):
            self._txn._check_open()
            self._ensure_live()
            name = f"d060r1_sp{next(self._seq)}"
            self._own(f"SAVEPOINT {name}")
            self._stack.append(name)
            return None
        if _COMMIT.match(sql):
            if not self._stack:
                raise PromoteTransactionError("单事务内出现未配对的 COMMIT，失败关闭")
            self._own(f"RELEASE SAVEPOINT {self._stack.pop()}")
            return None
        if _ROLLBACK.match(sql):
            if not self._stack:
                raise PromoteTransactionError("单事务内出现未配对的 ROLLBACK，失败关闭")
            name = self._stack.pop()
            self._own(f"ROLLBACK TO SAVEPOINT {name}")
            self._own(f"RELEASE SAVEPOINT {name}")
            return None
        self._txn._check_open()
        return self._run(self._conn.execute, sql, *args)

    def executemany(self, sql: str, seq: Any) -> Any:
        self._txn._check_open()
        if isinstance(sql, str) and (_BEGIN.match(sql) or _COMMIT.match(sql) or _ROLLBACK.match(sql)):
            raise PromoteTransactionError("单事务内不允许经 executemany 执行事务控制语句，失败关闭")
        return self._run(self._conn.executemany, sql, seq)

    def cursor(self, *args: Any, **kwargs: Any) -> "_GuardedCursor":
        """D-063b B4：不再把 cursor() 原样转给真实连接；返回受同一套约束的游标。"""
        self._txn._check_open()
        self._ensure_live()
        return _GuardedCursor(self._conn.cursor(*args, **kwargs), self)

    def executescript(self, script: str) -> Any:  # noqa: ARG002
        raise PromoteTransactionError("单事务内不允许 executescript（会隐式提交），失败关闭")

    def commit(self) -> None:
        raise PromoteTransactionError("单事务内不允许直接 commit()，失败关闭")

    def rollback(self) -> None:
        raise PromoteTransactionError("单事务内不允许直接 rollback()，失败关闭")

    def close(self) -> None:  # 由外层事务统一收尾
        return None

    @property
    def in_transaction(self) -> bool:
        # D-063b B4：如实反映外层事务是否存续（原恒为 True）
        return bool(self._conn.in_transaction) and self._txn.state == "open"

    def __getattr__(self, name: str) -> Any:
        if name in _PROXY_BLOCKED:
            raise PromoteTransactionError(f"单事务内不允许使用连接的 {name}，失败关闭")
        return getattr(self._conn, name)


#: 经代理不得触达的真实连接属性（会绕开保存点改写或在别的连接/事务上写）
_PROXY_BLOCKED = frozenset({"backup", "iterdump", "set_authorizer", "create_collation", "blobopen",
                            "setconfig", "isolation_level", "autocommit"})
_TXN_WORDS = re.compile(r"\b(BEGIN|COMMIT|END|ROLLBACK|SAVEPOINT|RELEASE)\b", re.I)


class _GuardedCursor:
    """D-063b B4：代理游标。事务控制语句（含带注释等未被改写规则识别的写法）一律拒绝；其余语句执行前后
    都校验外层事务仍然存续。"""

    def __init__(self, cur: sqlite3.Cursor, proxy: _SavepointConn) -> None:
        self._cur = cur
        self._proxy = proxy

    def execute(self, sql: str, *args: Any) -> "_GuardedCursor":
        self._proxy._txn._check_open()
        if not isinstance(sql, str) or _TXN_WORDS.search(sql):
            raise PromoteTransactionError("单事务内不允许经游标执行事务控制语句，失败关闭")
        self._proxy._run(self._cur.execute, sql, *args)
        return self

    def executemany(self, sql: str, seq: Any) -> "_GuardedCursor":
        self._proxy._txn._check_open()
        if not isinstance(sql, str) or _TXN_WORDS.search(sql):
            raise PromoteTransactionError("单事务内不允许经游标执行事务控制语句，失败关闭")
        self._proxy._run(self._cur.executemany, sql, seq)
        return self

    def executescript(self, script: str) -> Any:  # noqa: ARG002
        raise PromoteTransactionError("单事务内不允许 executescript（会隐式提交），失败关闭")

    def __iter__(self) -> Any:
        return iter(self._cur)

    def __getattr__(self, name: str) -> Any:
        if name == "connection":
            return self._proxy
        return getattr(self._cur, name)


class PromoteTransaction:
    def __init__(self) -> None:
        self.state = "init"          # init / open / committed / rolled_back
        self._commit = False
        self.steps: List[str] = []

    def mark_commit(self) -> None:
        self._commit = True

    def step(self, name: str) -> None:
        """记录到达的步骤（供报告与失败注入测试使用）。"""
        self._check_open()
        self.steps.append(name)

    def _check_open(self) -> None:
        if self.state == "broken":
            raise PromoteTransactionBroken("单事务已被提前结束，不能再写（此前写入可能已生效）")
        if self.state != "open":
            raise PromoteTransactionError(f"单事务状态为 {self.state}，不能再写")


def _same_db(a: Any, b: Any) -> bool:
    pa, pb = getattr(a, "db_path", None), getattr(b, "db_path", None)
    if pa is None or pb is None:
        return False
    try:
        return Path(pa).resolve() == Path(pb).resolve()
    except Exception:  # noqa: BLE001
        return False


def can_share(registry: Any, queue: Any) -> Optional[str]:
    """返回 None 表示可以建立单事务；否则返回拒绝原因。"""
    if registry is None:
        return "没有素材登记表"
    for name, obj in (("素材登记表", registry), ("任务队列", queue)):
        if obj is None or not hasattr(obj, "_db") or not hasattr(obj, "db_path"):
            return f"{name}不支持单连接事务"
        if getattr(obj, "read_only", False):
            return f"{name}为只读连接"
    if not _same_db(registry, queue):
        return "素材登记表与任务队列不是同一个库文件"
    return None


@contextmanager
def promote_transaction(registry: Any, queue: Any) -> Iterator[PromoteTransaction]:
    """登记表与队列共用一条连接、一个事务。只有 ``mark_commit()`` 且无异常才提交。"""
    from .. import db_guard

    reason = can_share(registry, queue)
    if reason:
        raise PromoteTransactionError(f"无法在同一连接同一事务内晋级：{reason}")
    db_guard.assert_write_allowed(queue.db_path, what="补图晋级单事务")
    from ..sqliteconn import ThreadLocalSQLite

    reg_tl, q_tl = registry._db, queue._db
    if not isinstance(reg_tl, ThreadLocalSQLite) or not isinstance(q_tl, ThreadLocalSQLite):
        raise PromoteTransactionError("素材登记表或任务队列的连接持有器不支持单事务，失败关闭")
    conn = reg_tl.conn
    if conn.in_transaction:
        raise PromoteTransactionError("登记表连接已有未结束的事务，失败关闭")
    from ..queue.store import TxnControlGuard

    txn = PromoteTransaction()
    guard = TxnControlGuard(conn)
    proxy = _SavepointConn(conn, txn, guard)
    conn.execute("BEGIN IMMEDIATE")          # D-064 T1：自己的 BEGIN 在装守卫之前
    txn.state = "open"
    try:
        guard.install()
    except BaseException:
        conn.execute("ROLLBACK")
        txn.state = "rolled_back"
        raise
    ok = False
    try:
        with reg_tl.borrow_transaction(proxy, conn), q_tl.borrow_transaction(proxy, conn):
            if registry.conn is not proxy or queue.conn is not proxy:
                raise PromoteTransactionError("素材登记表与任务队列未能共用同一连接，失败关闭")
            yield txn
            ok = txn._commit and not proxy._stack
    finally:
        try:
            _finish(conn, txn, guard, ok)
        finally:
            guard.uninstall()                 # D-064 T1：任何路径都保证卸下（幂等）


def _finish(conn: sqlite3.Connection, txn: "PromoteTransaction", guard: Any, ok: bool) -> None:
    """收尾：守卫在真正 COMMIT/ROLLBACK 之前卸下（测试注入的提交钩子仍在守卫下运行）。"""
    txn_ok = ok
    if txn.state == "broken" or not conn.in_transaction:
        # D-063b B4：外层事务在提交/回滚之前就已结束——不能 COMMIT，也不能假报「回滚」
        txn.state = "broken"
        raise PromoteTransactionBroken(
            "单事务在提交前已被提前结束：此前的写入可能已经生效（不是回滚），需人工核查库状态")
    if txn_ok:
        try:
            if callable(_pre_commit_hook):
                _pre_commit_hook(txn)
            if not conn.in_transaction:      # D-063b B4：提交前再确认一次
                txn.state = "broken"
                raise PromoteTransactionBroken(
                    "提交前发现外层事务已被提前结束：此前的写入可能已经生效（不是回滚），需人工核查库状态")
            guard.uninstall()                 # D-064 T1：自己的 COMMIT 在卸下之后
            conn.execute("COMMIT")
            txn.state = "committed"
        except PromoteTransactionBroken:
            raise
        except BaseException:
            guard.uninstall()
            if conn.in_transaction:
                conn.execute("ROLLBACK")
                txn.state = "rolled_back"
                raise
            txn.state = "broken"
            raise PromoteTransactionBroken(
                "提交失败且事务已不再活动：写入是否生效无法确认（不是回滚），需人工核查库状态") from None
    else:
        guard.uninstall()                     # D-064 T1：自己的 ROLLBACK 在卸下之后
        conn.execute("ROLLBACK")
        txn.state = "rolled_back"


__all__ = ["PromoteTransaction", "PromoteTransactionBroken", "PromoteTransactionError", "can_share",
           "promote_transaction"]
