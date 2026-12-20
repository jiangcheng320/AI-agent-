"""SQLite 持久化任务队列。

并发与事务约定（见 DECISIONS.md D-009）：
    * 连接开启 WAL 日志模式 + ``busy_timeout``，避免多进程读写互相阻塞报错。
    * 所有写操作显式 ``BEGIN IMMEDIATE``，领取任务在事务内二次校验
      ``WHERE task_id=? AND status=?``，保证同一任务不会被两个进程同时领取。
    * 不使用自动提交模式，避免“部分写入”造成状态不一致。
    * ``dedup_key`` 上有唯一索引，从数据库层面保证重复热点不会重复建任务。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
from threading import Event
import uuid
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from ..sqliteconn import ThreadLocalSQLite
from ..timeutil import now_iso, parse_iso, to_iso
from . import status as st
from . import topic_review
from .models import Task


# ====================================================================
# V4.2-B1.2 / F-03：payload 合并语义
# ====================================================================
#
# ## 修的是什么
#
# 旧实现是一句顶层浅合并：
#
# ```python
# new_payload = dict(current.payload)
# new_payload.update(payload)          # ← 顶层 update
# ```
#
# 于是只要有人写 ``update_status(..., payload={"news": {"fact_check_status": "OK"}})``，
# 整个 ``news`` 对象就被这一个子字段**整块替换**——``content`` /
# ``content_sha256`` / ``published_at`` / ``source_key`` 全部消失。
# 这不是理论风险：``news`` 块有 26 个字段，任何"只补一个状态"的写法都会踩到。
#
# ## 现在的语义（三层）
#
# 1. **顶层**：patch 的键覆盖同名旧键；未出现的键原样保留。
# 2. **字典值**：递归合并（保留 patch 未提及的子字段）。
# 3. **``news`` 块额外两条硬约束**：
#    * ``None`` / 空串 / 空字典**不得**擦掉已有的非空值（防止"用空对象盖掉正文"）；
#    * 若 patch 改了 ``content``，**必须**同时给出 ``content_sha256``，
#      且两者必须自洽——否则拒绝写入。正文与哈希脱钩之后，
#      "这段文本是不是当时抓到的那段"就再也无法回答了。
#
# ## 代价（写清楚，不藏）
#
# 递归合并意味着**没有"删除字段"的语法**。需要真正删除时只能整体替换
# ``payload``（目前没有任何代码需要这么做）。这个取舍是刻意的：
# 误删正文的代价远高于"多留了一个字段"。

#: 这些顶层键做**递归**合并，且禁止被空值擦除
#:
#: V4.2-B2-1a：加入 ``"media"``。素材关联（``payload["media"]``）一旦被一次
#: ``payload={"media": {}}`` 的空更新顺手清掉，闸门就会读到"这条任务没有绑定素材"，
#: 从而把"有素材但未绑定"和"本来就没有素材"混为一谈 —— 这是不可察觉的数据丢失。
#: 合法解绑只能走 :meth:`TaskQueue.unbind_media` 这个显式入口。
PROTECTED_PAYLOAD_KEYS = ("news", "generation", "content", "extra", "media")

#: 任务 payload 里**只能由专用写入口维护**的保留键（V4.2-B2-1a-R）。
#:
#: ``license_history`` 属于素材授权台账的审计链（存在 ``media_assets.payload_json``），
#: 任务级 payload 更新中出现它没有任何合法用途。之前 ``merge_payload`` 会原样
#: 写进去：当前没有读者，但"能写进去"意味着以后"能读出来当证据"。
RESERVED_PAYLOAD_KEYS = ("license_history",)

#: ``payload["media"]`` 中**构成绑定身份**的字段：普通 payload 更新一律不得改写。
#:
#: 这些字段共同回答"这条任务绑的是哪几份素材、什么时候绑的、谁绑的"。
#: 改动其中任何一个都等于换了一份绑定，必须走显式绑定/解绑接口（带原因与审计）。
MEDIA_IDENTITY_KEYS = (
    "asset_ids",          # 绑定到哪些素材
    "bound_task_id",      # 绑定的任务（部分实现用这个名字）
    "task_id",            # 同上（现有数据用的是这个）
    "binding_scope",      # 绑定范围
    "binding_version",    # 绑定结构版本
    "bound_at",           # 绑定时间
    "source",             # 绑定来源（manual / auto 等）
)

#: 解绑审计字段：只能由 :meth:`TaskQueue.unbind_media` 写入。
MEDIA_UNBIND_KEYS = ("unbound_at", "unbind_reason", "unbind_operator",
                     "unbind_history")

#: 允许普通 payload 更新的媒体**非身份**字段（纯展示信息）。
MEDIA_MUTABLE_KEYS = ("note", "caption", "alt", "title", "display_order")

#: 判定"空"的取值（``0`` / ``False`` 不算空——它们是真实数据）
def _is_blank(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, str):
        return not value.strip()
    if isinstance(value, (dict, list, tuple, set)):
        return len(value) == 0
    return False


class PayloadMergeRefused(ValueError):
    """payload 合并会导致数据自相矛盾时拒绝写入（失败关闭，不静默降级）。"""


def _merge_dict(old: Dict[str, Any], patch: Dict[str, Any], *,
                protect_blank: bool) -> Dict[str, Any]:
    out = dict(old)
    for key, new_value in patch.items():
        old_value = out.get(key)
        if isinstance(new_value, dict) and isinstance(old_value, dict):
            out[key] = _merge_dict(old_value, new_value, protect_blank=protect_blank)
            continue
        if protect_blank and _is_blank(new_value) and not _is_blank(old_value):
            # 用空值覆盖非空值 = 只可能是 bug（或攻击），一律拒绝降级为删除
            continue
        out[key] = new_value
    return out


def _merge_news(old_news: Any, patch_news: Any) -> Dict[str, Any]:
    """合并 ``news`` 块，并强制正文与哈希自洽。"""
    old = old_news if isinstance(old_news, dict) else {}
    if not isinstance(patch_news, dict):
        # patch 不是字典（None / 字符串）→ 不允许它擦掉已有内容
        return dict(old)
    merged = _merge_dict(old, patch_news, protect_blank=True)

    patched_content = "content" in patch_news and not _is_blank(patch_news.get("content"))
    if patched_content:
        content = str(merged.get("content") or "")
        stated = str(patch_news.get("content_sha256") or "")
        actual = hashlib.sha256(content.encode("utf-8")).hexdigest()
        if not stated:
            raise PayloadMergeRefused(
                "拒绝更新 news.content：同一 patch 里没有 content_sha256。"
                "正文一旦与哈希脱钩，就无法再证明这段文本是采集时抓到的那段。")
        if stated != actual:
            raise PayloadMergeRefused(
                f"拒绝更新 news.content：content_sha256 与正文不自洽"
                f"（声明 {stated[:12]}…／实算 {actual[:12]}…）")
    return merged


def _merge_media(old_media: Any, patch_media: Any) -> Dict[str, Any]:
    """合并任务级媒体绑定，并保护绑定身份（V4.2-B2-1a-R）。

    判据（由严到宽，全部 fail-closed）：

    * ``None`` / 空串 / 空字典 / 空列表等**空值** → 原样保留（空值不得清空绑定）；
    * 非空但**非字典**标量（``"garbage"`` / ``0`` / ``["x"]`` / ``False``）
      → 拒绝：这是类型降级，会把 ``media`` 从对象替换成垃圾值，销毁绑定；
    * 非空字典 → 逐键校验：
        - 身份字段（:data:`MEDIA_IDENTITY_KEYS`）：空值不清空、非空不得改写、
          不得从无到有"建立"身份 —— 普通更新既不能伪造绑定也不能改绑；
        - 解绑字段（:data:`MEDIA_UNBIND_KEYS`）：只能由 ``unbind_media`` 写入；
        - 展示字段（:data:`MEDIA_MUTABLE_KEYS`）：允许更新；
        - 其余未知字段：拒绝（不认识的键静默写入=给伪造留门）。
    """
    old = old_media if isinstance(old_media, dict) else {}
    if _is_blank(patch_media):
        # None / "" / {} / [] / () / set() —— 空值不得清空已有绑定
        return dict(old)
    if not isinstance(patch_media, dict):
        raise PayloadMergeRefused(
            "拒绝用非字典值替换媒体绑定：media 必须是对象，"
            f"收到 {type(patch_media).__name__}。普通更新不得改变绑定身份，"
            "解绑请走 unbind_media()。")

    out = dict(old)
    for key, new_value in patch_media.items():
        old_value = out.get(key)
        if key in MEDIA_IDENTITY_KEYS:
            if _is_blank(new_value):
                # 空值不得清空身份字段
                continue
            if not _is_blank(old_value):
                if new_value != old_value:
                    raise PayloadMergeRefused(
                        f"拒绝修改媒体绑定身份字段 {key}：只能通过显式绑定/解绑操作")
            else:
                raise PayloadMergeRefused(
                    f"拒绝通过普通更新建立媒体绑定身份字段 {key}：请走显式绑定流程")
            continue
        if key in MEDIA_UNBIND_KEYS:
            raise PayloadMergeRefused(
                f"拒绝通过普通更新写入解绑字段 {key}：只能由 unbind_media() 维护")
        if key in MEDIA_MUTABLE_KEYS:
            if _is_blank(new_value) and not _is_blank(old_value):
                continue
            out[key] = new_value
            continue
        raise PayloadMergeRefused(
            f"拒绝写入未知媒体字段 {key}：media 结构未声明该字段")
    return out


class TransactionEndedEarly(RuntimeError):
    """D-063b B4：``_tx`` 块内事务被提前结束（如块内执行了 COMMIT）。写入可能已生效，不能声称已回滚。"""


class TransactionControlRefused(RuntimeError):
    """D-064 T1：事务块内有语句试图结束/嵌套事务（COMMIT/END/ROLLBACK/BEGIN/SAVEPOINT/RELEASE，任何写法），
    被 SQLite 授权回调在编译期拒绝。事务仍然存续，已整体回滚（库未改）。"""


#: D-064 T1：本模块装上的授权回调（按连接 id 记录，用于嵌套/恢复）。Python 的 sqlite3 没有读取连接上
#: 现有授权回调的接口；本仓库除本守卫外没有任何 set_authorizer 调用，所以「原来的」只可能是本守卫自己
#: 装的（嵌套时）或没有（None）。
_ACTIVE_AUTHORIZERS: Dict[int, Any] = {}


class TxnControlGuard:
    """D-064 T1：在真实 sqlite3 连接上用 ``set_authorizer`` 拒绝 ``SQLITE_TRANSACTION`` 与
    ``SQLITE_SAVEPOINT``——不靠识别 SQL 文本，带注释、换行、``END``、``COMMIT TRANSACTION`` 等任何写法
    在编译期都会被拒。调用方自己的 ``BEGIN IMMEDIATE`` 在 :meth:`install` 之前执行，自己的
    ``COMMIT``/``ROLLBACK`` 在 :meth:`uninstall` 之后执行；调用方自己需要的保存点在 :meth:`allow` 内执行。
    :meth:`uninstall` 幂等，异常路径一律调用以保证恢复。"""

    _DENY_ACTIONS = (sqlite3.SQLITE_TRANSACTION, sqlite3.SQLITE_SAVEPOINT)

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn
        self._allow = 0
        self._installed = False
        self._prev: Any = None
        self.denied: List[Tuple[int, Any, Any]] = []

    def _authorizer(self, action: int, arg1: Any, arg2: Any, dbname: Any, source: Any) -> int:  # noqa: ARG002
        if action in self._DENY_ACTIONS and not self._allow:
            self.denied.append((action, arg1, arg2))
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    def install(self) -> "TxnControlGuard":
        key = id(self._conn)
        self._prev = _ACTIVE_AUTHORIZERS.get(key)
        self._conn.set_authorizer(self._authorizer)
        _ACTIVE_AUTHORIZERS[key] = self._authorizer
        self._installed = True
        return self

    def uninstall(self) -> None:
        if not self._installed:
            return
        self._installed = False
        key = id(self._conn)
        self._conn.set_authorizer(self._prev)        # 恢复为原来的（本守卫嵌套时为外层回调，否则 None）
        if self._prev is None:
            _ACTIVE_AUTHORIZERS.pop(key, None)
        else:
            _ACTIVE_AUTHORIZERS[key] = self._prev

    @contextmanager
    def allow(self):
        """调用方自己的保存点语句（如 promote 代理把内部 BEGIN 改写成的 SAVEPOINT）。"""
        self._allow += 1
        try:
            yield
        finally:
            self._allow -= 1


def merge_payload(current: Any, patch: Any) -> Dict[str, Any]:
    """``update_status(payload=...)`` 的唯一合并实现。

    纯函数，不碰数据库，便于单测直接锁定语义。

    V4.2-B2-1a-R：先拒绝保留键（:data:`RESERVED_PAYLOAD_KEYS`），再把 ``media``
    交给 :func:`_merge_media` 做绑定身份保护。其余键维持原有递归合并语义。
    """
    base = dict(current) if isinstance(current, dict) else {}
    if not isinstance(patch, dict):
        return base
    reserved = sorted(k for k in patch if k in RESERVED_PAYLOAD_KEYS)
    if reserved:
        raise PayloadMergeRefused(
            f"拒绝写入保留键：{', '.join(reserved)}。授权历史只能由"
            " MediaRegistry.upgrade_license() 追加，任务 payload 不允许出现该键。")
    out: Dict[str, Any] = {}
    for key, new_value in patch.items():
        old_value = base.get(key)
        if key == "news":
            out[key] = _merge_news(old_value, new_value)
        elif key == "media":
            out[key] = _merge_media(old_value, new_value)
        elif isinstance(new_value, dict) and isinstance(old_value, dict):
            out[key] = _merge_dict(old_value, new_value,
                                   protect_blank=(key in PROTECTED_PAYLOAD_KEYS))
        elif key in PROTECTED_PAYLOAD_KEYS and _is_blank(new_value) and not _is_blank(old_value):
            continue
        else:
            out[key] = new_value
    for key, value in base.items():
        if key not in out:
            out[key] = value
    return out


SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
    task_id       TEXT PRIMARY KEY,
    task_type     TEXT NOT NULL,
    source        TEXT,
    source_url    TEXT,
    trend_id      TEXT,
    title         TEXT,
    content_type  TEXT,
    dedup_key     TEXT NOT NULL,
    status        TEXT NOT NULL,
    payload_json  TEXT,
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL,
    attempts      INTEGER NOT NULL DEFAULT 0,
    last_error    TEXT,
    claimed_at    TEXT,
    claimed_by    TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_tasks_dedup_key ON tasks(dedup_key);
CREATE INDEX IF NOT EXISTS ix_tasks_status ON tasks(status);
CREATE INDEX IF NOT EXISTS ix_tasks_type ON tasks(task_type);
CREATE INDEX IF NOT EXISTS ix_tasks_created ON tasks(created_at);

-- V4.1.2 / F-01：选题安全审核记录。
-- 任何任务要进入 SELECTED，必须先在这里留下一条 PASS 记录（见 topic_review 模块）。
CREATE TABLE IF NOT EXISTS topic_reviews (
    task_id          TEXT PRIMARY KEY,
    status           TEXT NOT NULL,
    passed           INTEGER NOT NULL DEFAULT 0,
    findings_json    TEXT,
    high_risk        INTEGER NOT NULL DEFAULT 0,
    high_risk_categories TEXT,
    source_status    TEXT,
    ruleset_version  TEXT NOT NULL,
    task_fingerprint TEXT NOT NULL,
    checked_at       TEXT NOT NULL,
    adapter_key      TEXT,
    checker          TEXT,
    error            TEXT,
    -- V4.1.3：官方证据核实结论（"为什么过/为什么不过"的可审计痕迹）。
    -- 详细证据行在 official_evidence 表，这里只留一个便于报表统计的摘要。
    evidence_result    TEXT,
    evidence_event_id  TEXT,
    evidence_verified  INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS ix_topic_reviews_status ON topic_reviews(status);
CREATE INDEX IF NOT EXISTS ix_topic_reviews_checked ON topic_reviews(checked_at);

-- V4.1.3：官方通报证据库。
-- **与 tasks 表完全分离**：通报不参与选题、不参与排序、不占配额，
-- 只作为"核实别人报道"的依据。混进 tasks 会让官方通报被当成可生成的热点。
CREATE TABLE IF NOT EXISTS official_notices (
    event_id        TEXT PRIMARY KEY,
    adapter_key     TEXT NOT NULL,
    source_host     TEXT NOT NULL,
    official_source TEXT NOT NULL,
    source_url      TEXT NOT NULL,
    title           TEXT NOT NULL,
    published_at    TEXT,
    collected_at    TEXT NOT NULL,
    excerpt         TEXT,
    involved_entity TEXT,
    involved_role   TEXT,
    claim           TEXT,
    claim_code      TEXT,
    detail_status   TEXT,
    fingerprint     TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_official_notices_entity ON official_notices(involved_entity);
CREATE INDEX IF NOT EXISTS ix_official_notices_pub ON official_notices(published_at);

-- V4.1.3：官方证据 ↔ 内容的关联记录（指令三要求的九个字段全在这里）。
-- 没有这里的记录，公共事件核实关卡不允许通过。
CREATE TABLE IF NOT EXISTS official_evidence (
    evidence_id         TEXT PRIMARY KEY,
    event_id            TEXT NOT NULL,
    task_id             TEXT,
    content_type        TEXT,
    involved_entity     TEXT,
    claim               TEXT,
    official_source     TEXT NOT NULL,
    official_source_url TEXT NOT NULL,
    evidence_excerpt    TEXT,
    verification_result TEXT NOT NULL,
    detail_json         TEXT,
    checked_at          TEXT NOT NULL,
    content_fingerprint TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_official_evidence_task ON official_evidence(task_id);
CREATE INDEX IF NOT EXISTS ix_official_evidence_result
    ON official_evidence(verification_result);
"""

#: ``list_tasks(order=...)`` 允许出现的排序列（防止 SQL 拼接注入）
ALLOWED_ORDER_COLUMNS = frozenset({
    "rowid", "task_id", "task_type", "source", "trend_id", "title", "content_type",
    "dedup_key", "status", "created_at", "updated_at", "attempts", "claimed_at", "claimed_by",
})

_ORDER_RE = re.compile(
    r"^\s*([A-Za-z_][A-Za-z0-9_]*)(?:\s+(ASC|DESC))?"
    r"(?:\s*,\s*([A-Za-z_][A-Za-z0-9_]*)(?:\s+(ASC|DESC))?)*\s*$",
    re.IGNORECASE,
)


def normalize_order(order: str) -> str:
    """校验并规范化排序表达式；非法列名抛 :class:`TaskQueueError`。

    只允许 ``列名 [ASC|DESC]`` 的逗号分隔组合，列名必须在白名单内，
    避免把用户输入直接拼进 SQL。
    """
    text = (order or "").strip()
    if not text:
        raise TaskQueueError("order 不能为空")
    if not _ORDER_RE.match(text):
        raise TaskQueueError(f"order 表达式非法：{order!r}")
    for part in text.split(","):
        pieces = part.strip().split()
        col = pieces[0].lower()
        if col not in ALLOWED_ORDER_COLUMNS:
            raise TaskQueueError(
                f"order 中出现不允许的排序列 {pieces[0]!r}；允许：{sorted(ALLOWED_ORDER_COLUMNS)}"
            )
    return text


class TaskQueueError(Exception):
    """队列层错误。"""


class EvidenceWriteRefused(TaskQueueError):
    """证据记录未通过可信校验，拒绝写入（V4.1.4 / P0-3）。

    继承 ``TaskQueueError`` 是为了让既有的"队列错误"捕获点仍然有效；
    单独成类是为了让调用方能精确区分"写失败"与"被安全校验拒绝"。
    """


class TaskQueue:
    """SQLite 任务队列。同一实例内部使用单连接访问。"""

    def __init__(
        self,
        db_path: str | Path,
        *,
        busy_timeout_ms: int = 5000,
        journal_mode: str = "WAL",
        max_attempts: int = 3,
        recover_running_to: str = st.READY,
        recover_publishing_to: str = st.UNKNOWN,
        timezone: str = "Asia/Shanghai",
        read_only: Optional[bool] = None,
    ) -> None:
        # V4.1.4 / P0-5：先明确解析路径并判定角色，再决定是否允许写。
        # 路径不明确 → 抛错，绝不回退到默认生产库。
        from .. import db_guard

        self.db_path = db_guard.resolve_db_path(db_path)
        self.db_identity = db_guard.identity(self.db_path)
        allowed, reason = db_guard.write_policy(self.db_path)
        self.write_allowed = allowed
        self.write_refusal_reason = reason
        # 没有写入授权 → 一律只读连接（SQLite 层 query_only）。
        # 即使调用方显式传 read_only=False，也只能往"更只读"的方向收，不能放宽。
        self.read_only = (not allowed) or bool(read_only)
        self.busy_timeout_ms = int(busy_timeout_ms)
        self.journal_mode = journal_mode.upper()
        self.max_attempts = int(max_attempts)
        self.recover_running_to = st.validate_status(recover_running_to)
        self.recover_publishing_to = st.validate_status(recover_publishing_to)
        self.timezone = timezone
        # 每线程一条连接：APScheduler 的工作线程也会调用本队列，单连接会抛
        # "SQLite objects created in a thread can only be used in that same thread"。
        self._transaction_quarantined = Event()
        self._db = ThreadLocalSQLite(self._open_conn)

    # ------------------------------------------------------------------ 连接
    def _open_conn(self) -> sqlite3.Connection:
        from .. import db_guard

        if self.read_only:
            # 只读连接必须用 mode=ro：普通 connect 遇到不存在的文件会**新建**，
            # 那本身就是一次写操作，也违反"只读"语义。
            if not self.db_path.exists():
                raise db_guard.DatabasePathError(
                    f"只读打开失败：数据库不存在 {self.db_path}")
            conn = sqlite3.connect(
                self.db_path.as_uri() + "?mode=ro",
                uri=True,
                timeout=self.busy_timeout_ms / 1000.0,
                isolation_level=None,
            )
        else:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(
                str(self.db_path),
                timeout=self.busy_timeout_ms / 1000.0,
                isolation_level=None,  # 手动管理事务
            )
        conn.row_factory = sqlite3.Row
        conn.execute(f"PRAGMA busy_timeout = {self.busy_timeout_ms}")
        if self.read_only:
            # SQLite 层再加一道：即使某条代码路径漏了授权检查，也写不进去。
            conn.execute("PRAGMA query_only = ON")
        else:
            conn.execute(f"PRAGMA journal_mode = {self.journal_mode}")
            conn.execute("PRAGMA synchronous = NORMAL")
        return conn

    def _quarantine_marker(self) -> Path:
        return self.db_path.with_name(self.db_path.name + ".ttauto-txn-quarantine")

    def _check_transaction_quarantine(self) -> None:
        if self._transaction_quarantined.is_set():
            raise TransactionEndedEarly("队列事务结果不确定，已隔离；需人工核查后重建队列实例")
        try:
            self._quarantine_marker().lstat()
        except FileNotFoundError:
            return
        except OSError as exc:
            self._transaction_quarantined.set()
            raise TransactionEndedEarly("无法核查持久化事务隔离标记，拒绝继续") from exc
        self._transaction_quarantined.set()
        raise TransactionEndedEarly("存在持久化事务隔离标记，需人工核查后重建队列实例")

    def _persist_transaction_quarantine(self) -> None:
        # Any existing entry is a stop marker, including a dangling symlink.
        # Exclusive creation never overwrites an earlier incident or follows a link.
        marker = self._quarantine_marker()
        try:
            fd = os.open(marker, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            return
        with os.fdopen(fd, "wb") as stream:
            stream.write(b"TXN_OUTCOME_UNCERTAIN\n")
            stream.flush()
            os.fsync(stream.fileno())
        if os.name == "posix":
            dir_fd = os.open(marker.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)

    @property
    def conn(self) -> sqlite3.Connection:
        self._check_transaction_quarantine()
        return self._db.conn

    def close(self) -> None:
        self._db.close()

    def __enter__(self) -> "TaskQueue":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    @contextmanager
    def _tx(self, immediate: bool = True):
        # V4.1.4 / P0-5：应用层授权。只读连接已在 SQLite 层设了 query_only，
        # 这里是第二道闸——即使有人显式传 read_only=False 打开生产库，也写不进去。
        from .. import db_guard

        db_guard.assert_write_allowed(self.db_path, what="队列写入")
        conn = self.conn
        try:
            with self._tx_on_connection(conn, immediate) as active:
                yield active
        except TransactionEndedEarly:
            # 保存点代理由外层事务管理；不得关闭代理或其真实连接。
            if isinstance(conn, sqlite3.Connection):
                self._transaction_quarantined.set()
                try:
                    self._persist_transaction_quarantine()
                except OSError as exc:
                    raise TransactionEndedEarly("事务隔离标记持久化失败；当前实例已隔离，禁止重启直至人工核查") from exc
                finally:
                    _ACTIVE_AUTHORIZERS.pop(id(conn), None)
                    self._db.close_current_thread()
            raise

    @contextmanager
    def _tx_on_connection(self, conn, immediate):
        conn.execute("BEGIN IMMEDIATE" if immediate else "BEGIN")
        # D-064 T1：自己的 BEGIN 之后装授权守卫（块内任何写法的事务控制语句编译期即拒）；自己的 COMMIT/ROLLBACK
        # 之前卸下。只在真实连接上装：promote 单事务的代理连接已由外层守卫覆盖（代理也不允许 set_authorizer）。
        guard = TxnControlGuard(conn).install() if isinstance(conn, sqlite3.Connection) else None
        try:
            yield conn
        except BaseException as exc:
            if guard is not None:
                guard.uninstall()
            # D-063b B4：事务若已被提前结束（块内有人提交了），不能再假报「已回滚」
            if conn.in_transaction:
                try:
                    conn.execute("ROLLBACK")
                except BaseException as rollback_exc:
                    if not isinstance(conn, sqlite3.Connection):
                        raise
                    raise TransactionEndedEarly("事务异常且回滚未确认，需人工核查") from rollback_exc
                if isinstance(conn, sqlite3.Connection) and conn.in_transaction:
                    raise TransactionEndedEarly("回滚后事务仍活动，需人工核查") from exc
                if guard is not None and guard.denied and isinstance(exc, sqlite3.DatabaseError):
                    raise TransactionControlRefused(
                        "事务块内出现事务控制语句（COMMIT/END/ROLLBACK/BEGIN/SAVEPOINT/RELEASE），已在编译期拒绝；"
                        "事务未被结束，已整体回滚（库未改）") from exc
                raise
            if isinstance(exc, TransactionEndedEarly):
                raise
            raise TransactionEndedEarly(
                "事务在结束前已不再活动（可能已被提前提交），此前的写入可能已经生效，未能回滚") from exc
        else:
            if guard is not None:
                guard.uninstall()
            # D-063b B4：提交前校验事务仍然存续，否则如实报错（写入可能已在自动提交模式下生效）
            if not conn.in_transaction:
                raise TransactionEndedEarly("提交前发现事务已被提前结束，此前的写入可能已经生效（不是回滚）")
            try:
                conn.execute("COMMIT")
            except BaseException as exc:
                # 保存点代理的恢复由外层事务负责，不能在这里误回滚外层。
                if not isinstance(conn, sqlite3.Connection):
                    raise
                if not conn.in_transaction:
                    raise TransactionEndedEarly("提交异常后事务已结束，结果不确定，需人工核查") from exc
                try:
                    conn.execute("ROLLBACK")
                except BaseException as rollback_exc:
                    raise TransactionEndedEarly("提交失败且回滚未确认，停止使用该连接并核查") from rollback_exc
                if conn.in_transaction:
                    raise TransactionEndedEarly("提交失败后事务仍活动，停止使用该连接并核查") from exc
                raise

    # ------------------------------------------------------------------ 建表
    #: 建表之后需要补的列（老库升级用）。``CREATE TABLE IF NOT EXISTS``
    #: 不会给已存在的表加列，因此新增字段必须在这里登记，否则老库上写入会报错。
    _ADDED_COLUMNS = (
        ("topic_reviews", "evidence_result", "TEXT"),
        ("topic_reviews", "evidence_event_id", "TEXT"),
        ("topic_reviews", "evidence_verified", "INTEGER NOT NULL DEFAULT 0"),
    )

    #: 本模块负责的四张表 + 需要向后兼容补齐的列。
    #: ``missing_schema()`` 用它判断"结构是否已就绪"。
    _REQUIRED_SCHEMA = (
        ("tasks", None),
        ("topic_reviews", ("evidence_result", "evidence_event_id", "evidence_verified")),
        ("official_notices", None),
        ("official_evidence", None),
    )

    def init_db(self) -> "TaskQueue":
        """建表建索引。可重复执行，不会破坏已有数据。

        注意：``executescript`` 会隐式提交，因此不能包在显式事务里，
        否则随后的 COMMIT 会报 "no transaction is active"。

        V4.1.4 / P0-5：**只有结构真的缺失时才执行 DDL**。
        结构已就绪 → 本方法只发 SELECT / PRAGMA，一个字节也不写。
        这样历史遗留的"每个命令顺手 init_db()"不再等于"顺手迁移生产库"。
        """
        from .. import db_guard

        from . import content_revision
        if db_guard.missing_schema(self.conn, self._REQUIRED_SCHEMA):
            # 真需要建表/补列：先过既有DDL授权。
            db_guard.assert_ddl_allowed(self.db_path)
            self.conn.executescript(SCHEMA)
            self._migrate()
        if not content_revision.schema_ready(self.conn):
            # 旧库只读诊断仍可用；读取新版本身份会明确拒绝。
            if self.read_only:
                return self
            db_guard.assert_ddl_allowed(self.db_path)
            with self._tx() as conn:
                content_revision.install(conn)
        return self

    def bind_generation_type(self, task_id: str, content_type: str, expected_revision):
        """Persist the chosen type once, against the selected input revision.

        Isolated budget workflows need this before their first model call.
        Repeated selection of the same type never creates a fresh attempt ID.
        """
        from .content_revision import TaskRevisionError
        if content_type not in ("article", "micro_post", "video"):
            raise TaskRevisionError("invalid generation type")
        with self._tx() as conn:
            current = self.get_task(task_id)
            if (current is None or current.status != st.SELECTED
                    or expected_revision is None
                    or self.get_content_revision(task_id) != expected_revision
                    or current.content_type not in (None, "", content_type)):
                raise TaskRevisionError("selected input or generation type changed")
            if current.content_type != content_type:
                conn.execute("UPDATE tasks SET content_type=?,updated_at=? WHERE task_id=?",
                             (content_type, self._now(), task_id))
            return self.get_task(task_id), self.get_content_revision(task_id)

    def get_content_revision(self, task_id: str):
        """Read the persisted material identity; never allocate on read."""
        from . import content_revision
        return content_revision.read(self.conn, task_id)

    def _migrate(self) -> None:
        """幂等补列：只加缺的，不动已有的。"""
        from .. import db_guard

        db_guard.assert_ddl_allowed(self.db_path)
        for table, column, decl in self._ADDED_COLUMNS:
            try:
                existing = {r["name"] for r in
                            self.conn.execute(f"PRAGMA table_info({table})").fetchall()}
            except sqlite3.Error:      # pragma: no cover - 表不存在时由 SCHEMA 负责
                continue
            if column in existing:
                continue
            self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")
        self.conn.commit()

    def _now(self) -> str:
        return now_iso(self.timezone)

    # -------------------------------------------------------------- 创建任务
    def create_task(
        self,
        *,
        task_type: str,
        dedup_key: str,
        title: Optional[str] = None,
        source: Optional[str] = None,
        source_url: Optional[str] = None,
        trend_id: Optional[str] = None,
        content_type: Optional[str] = None,
        payload: Optional[Dict[str, Any]] = None,
        status: str = st.COLLECTED,
        task_id: Optional[str] = None,
    ) -> Tuple[Task, bool]:
        """创建任务。

        :return: ``(task, created)``，当 ``dedup_key`` 已存在时返回已存在任务且
                 ``created=False``（幂等，不覆盖既有任务）。
        """
        status = st.validate_status(status)
        if not dedup_key or not str(dedup_key).strip():
            raise TaskQueueError("dedup_key 不能为空")
        if not task_type or not str(task_type).strip():
            raise TaskQueueError("task_type 不能为空")
        if status == st.SELECTED:
            # 直接以 SELECTED 入库等于绕过选题审核（F-01）。必须先 COLLECTED 再走闸门。
            raise TaskQueueError(
                "不允许直接以 SELECTED 创建任务：必须先入 COLLECTED，"
                "通过选题安全审核后才能流转到 SELECTED"
            )
        if isinstance(payload, dict):
            # V4.2-B2-1a-R：新建是"初始状态声明"，同样不接保留键 —— 否则
            # 把审计链换个入口塞进来照样能冒充"某年某月某人改过"。
            reserved = sorted(k for k in payload if k in RESERVED_PAYLOAD_KEYS)
            if reserved:
                raise TaskQueueError(
                    f"创建任务时不允许携带保留键：{', '.join(reserved)}。"
                    "授权历史只能由素材库的 upgrade_license() 追加。")

        tid = task_id or uuid.uuid4().hex
        ts = self._now()
        task = Task(
            task_id=tid,
            task_type=task_type,
            dedup_key=dedup_key,
            status=status,
            source=source,
            source_url=source_url,
            trend_id=trend_id,
            title=title,
            content_type=content_type,
            payload=payload or {},
            created_at=ts,
            updated_at=ts,
        )

        with self._tx():
            cur = self.conn.execute(
                """
                INSERT OR IGNORE INTO tasks
                (task_id, task_type, source, source_url, trend_id, title, content_type,
                 dedup_key, status, payload_json, created_at, updated_at, attempts, last_error)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,0,NULL)
                """,
                (
                    task.task_id, task.task_type, task.source, task.source_url,
                    task.trend_id, task.title, task.content_type, task.dedup_key,
                    task.status, task.payload_json, task.created_at, task.updated_at,
                ),
            )
            created = cur.rowcount == 1
            if not created:
                row = self.conn.execute(
                    "SELECT * FROM tasks WHERE dedup_key = ?", (task.dedup_key,)
                ).fetchone()
                if row is None:  # pragma: no cover - 理论不可达
                    raise TaskQueueError("插入被忽略但未找到既有任务")
                return Task.from_row(row), False
        return task, True

    # -------------------------------------------------------------- 查询任务
    def get_task(self, task_id: str) -> Optional[Task]:
        row = self.conn.execute(
            "SELECT * FROM tasks WHERE task_id = ?", (task_id,)
        ).fetchone()
        return Task.from_row(row) if row else None

    def get_by_dedup_key(self, dedup_key: str) -> Optional[Task]:
        row = self.conn.execute(
            "SELECT * FROM tasks WHERE dedup_key = ?", (dedup_key,)
        ).fetchone()
        return Task.from_row(row) if row else None

    def task_exists(self, dedup_key: str) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM tasks WHERE dedup_key = ? LIMIT 1", (dedup_key,)
        ).fetchone()
        return row is not None

    def list_tasks(
        self,
        *,
        status: Optional[str | Sequence[str]] = None,
        task_type: Optional[str] = None,
        limit: int = 100,
        offset: int = 0,
        order: str = "created_at ASC, rowid ASC",
    ) -> List[Task]:
        where: List[str] = []
        params: List[Any] = []
        if status:
            if isinstance(status, str):
                where.append("status = ?")
                params.append(st.validate_status(status))
            else:
                vals = [st.validate_status(s) for s in status]
                where.append(f"status IN ({','.join('?' * len(vals))})")
                params.extend(vals)
        if task_type:
            where.append("task_type = ?")
            params.append(task_type)
        order_sql = normalize_order(order)
        sql = "SELECT * FROM tasks"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += f" ORDER BY {order_sql} LIMIT ? OFFSET ?"
        params.extend([int(limit), int(offset)])
        return [Task.from_row(r) for r in self.conn.execute(sql, params).fetchall()]

    def count_by_status(self) -> Dict[str, int]:
        rows = self.conn.execute(
            "SELECT status, COUNT(*) AS c FROM tasks GROUP BY status"
        ).fetchall()
        counts = {s: 0 for s in st.TASK_STATUSES}
        for r in rows:
            counts[r["status"]] = r["c"]
        return counts

    def stats(self) -> Dict[str, Any]:
        counts = self.count_by_status()
        return {
            "total": sum(counts.values()),
            "by_status": counts,
            "db_path": str(self.db_path),
        }

    def get_pending(
        self, statuses: Iterable[str] = (st.READY,), limit: int = 100
    ) -> List[Task]:
        return self.list_tasks(status=list(statuses), limit=limit,
                               order="created_at ASC, rowid ASC")

    # ------------------------------------------------ 选题审核记录（V4.1.2 F-01）
    _TOPIC_REVIEW_COLUMNS = (
        "task_id", "status", "passed", "findings_json", "high_risk",
        "high_risk_categories", "source_status", "ruleset_version",
        "task_fingerprint", "checked_at", "adapter_key", "checker", "error",
        "evidence_result", "evidence_event_id", "evidence_verified",
    )

    def save_topic_review(self, record: Dict[str, Any]) -> None:
        """写入/覆盖一条选题审核记录（同一 task_id 保留最新一次）。"""
        task_id = str(record.get("task_id") or "")
        if not task_id:
            raise TaskQueueError("选题审核记录缺少 task_id")
        values = (
            task_id,
            str(record.get("status") or ""),
            1 if record.get("passed") else 0,
            json.dumps(record.get("findings") or [], ensure_ascii=False),
            1 if record.get("high_risk") else 0,
            ",".join(str(c) for c in (record.get("high_risk_categories") or [])),
            str(record.get("source_status") or ""),
            str(record.get("ruleset_version") or ""),
            str(record.get("task_fingerprint") or ""),
            str(record.get("checked_at") or self._now()),
            str(record.get("adapter_key") or ""),
            str(record.get("checker") or ""),
            str(record.get("error") or ""),
            str(record.get("evidence_result") or ""),
            str(record.get("evidence_event_id") or ""),
            1 if record.get("evidence_verified") else 0,
        )
        placeholders = ",".join("?" * len(self._TOPIC_REVIEW_COLUMNS))
        with self._tx():
            self.conn.execute(
                f"INSERT OR REPLACE INTO topic_reviews "
                f"({','.join(self._TOPIC_REVIEW_COLUMNS)}) VALUES ({placeholders})",
                values,
            )

    def get_topic_review(self, task_id: str) -> Optional[Dict[str, Any]]:
        row = self.conn.execute(
            "SELECT * FROM topic_reviews WHERE task_id = ?", (str(task_id),)
        ).fetchone()
        return self._topic_review_from_row(row) if row else None

    def list_topic_reviews(self, *, status: Optional[str] = None,
                           limit: int = 200) -> List[Dict[str, Any]]:
        sql = "SELECT * FROM topic_reviews"
        params: List[Any] = []
        if status:
            sql += " WHERE status = ?"
            params.append(str(status).upper())
        sql += " ORDER BY checked_at DESC LIMIT ?"
        params.append(int(limit))
        return [self._topic_review_from_row(r)
                for r in self.conn.execute(sql, params).fetchall()]

    @staticmethod
    def _topic_review_from_row(row: sqlite3.Row) -> Dict[str, Any]:
        try:
            findings = json.loads(row["findings_json"] or "[]")
        except (TypeError, ValueError):
            findings = []
        codes = sorted({str(f.get("code")) for f in findings
                        if isinstance(f, dict) and f.get("code")})
        return {
            "task_id": row["task_id"],
            "status": row["status"],
            "passed": bool(row["passed"]),
            "findings": findings,
            "finding_codes": codes,
            "high_risk": bool(row["high_risk"]),
            "high_risk_categories": [c for c in str(row["high_risk_categories"] or "").split(",") if c],
            "source_status": row["source_status"] or "",
            "ruleset_version": row["ruleset_version"] or "",
            "task_fingerprint": row["task_fingerprint"] or "",
            "checked_at": row["checked_at"] or "",
            "adapter_key": row["adapter_key"] or "",
            "checker": row["checker"] or "",
            "error": row["error"] or "",
            "evidence_result": row["evidence_result"] or "",
            "evidence_event_id": row["evidence_event_id"] or "",
            "evidence_verified": bool(row["evidence_verified"]),
        }

    # ------------------------------------------------- V4.1.3 官方通报证据库
    _OFFICIAL_NOTICE_COLUMNS = (
        "event_id", "adapter_key", "source_host", "official_source", "source_url",
        "title", "published_at", "collected_at", "excerpt", "involved_entity",
        "involved_role", "claim", "claim_code", "detail_status", "fingerprint",
    )

    def save_official_notice(self, record: Dict[str, Any]) -> Dict[str, Any]:
        """写入/覆盖一条官方通报（同一 event_id 保留最新一次采集结果）。

        ## V4.1.4 / P0-3：这里是 ``official_notices`` 的**唯一写入口**

        V4.1.3.1 审计发现：旧实现只校验 ``event_id`` 非空，于是任何脚本都能
        ``queue.save_official_notice({"official_source_url": "https://weibo.com/..."})``
        把转载站内容写进证据库，随后 ``topic_review.ensure()`` 判 PASS。

        现在写入前必须过 :func:`content_quality.official_trust.validate_notice`：
        适配器已登记 → 主机名在该适配器的白名单内 → ``event_id`` 与
        ``adapter_key``/链接自洽 → 内容指纹自洽。任一项不过就抛
        :class:`EvidenceWriteRefused`，**不做静默降级**。

        正常调用方（:func:`ttauto.queue.evidence.ingest`）在此之前已经校验过一遍，
        这里是"最后一道、也是唯一一道"无法绕过的闸门。
        """
        from content_quality import official_trust as trust

        event_id = str(record.get("event_id") or "")
        if not event_id:
            raise TaskQueueError("官方通报记录缺少 event_id")
        ok, reason = trust.validate_notice(record)
        if not ok:
            # 注意：不能只 warning 然后继续写 —— 那等于没拦。
            raise EvidenceWriteRefused(f"拒绝写入官方通报记录：{reason}")
        values = (
            event_id,
            str(record.get("adapter_key") or ""),
            str(record.get("source_host") or ""),
            str(record.get("official_source") or ""),
            str(record.get("source_url") or ""),
            str(record.get("title") or ""),
            str(record.get("published_at") or ""),
            str(record.get("collected_at") or self._now()),
            str(record.get("excerpt") or ""),
            str(record.get("involved_entity") or ""),
            str(record.get("involved_role") or ""),
            str(record.get("claim") or ""),
            str(record.get("claim_code") or ""),
            str(record.get("detail_status") or ""),
            str(record.get("fingerprint") or ""),
        )
        placeholders = ",".join("?" * len(self._OFFICIAL_NOTICE_COLUMNS))
        with self._tx():
            self.conn.execute(
                f"INSERT OR REPLACE INTO official_notices "
                f"({','.join(self._OFFICIAL_NOTICE_COLUMNS)}) VALUES ({placeholders})",
                values,
            )
        return record

    def get_official_notice(self, event_id: str) -> Optional[Dict[str, Any]]:
        row = self.conn.execute(
            "SELECT * FROM official_notices WHERE event_id = ?", (str(event_id),)
        ).fetchone()
        return self._official_notice_from_row(row) if row else None

    def list_official_notices(self, *, entity: Optional[str] = None,
                              limit: int = 200) -> List[Dict[str, Any]]:
        """按「涉案人员姓名」检索通报。``entity`` 为空则返回最近若干条。"""
        sql = "SELECT * FROM official_notices"
        params: List[Any] = []
        if entity:
            sql += " WHERE involved_entity = ?"
            params.append(str(entity))
        sql += " ORDER BY COALESCE(published_at, collected_at) DESC LIMIT ?"
        params.append(int(limit))
        return [self._official_notice_from_row(r)
                for r in self.conn.execute(sql, params).fetchall()]

    @staticmethod
    def _official_notice_from_row(row: sqlite3.Row) -> Dict[str, Any]:
        return {
            "event_id": row["event_id"],
            "adapter_key": row["adapter_key"] or "",
            "source_host": row["source_host"] or "",
            "official_source": row["official_source"] or "",
            "official_source_url": row["source_url"] or "",
            "source_url": row["source_url"] or "",
            "title": row["title"] or "",
            "published_at": row["published_at"] or "",
            "collected_at": row["collected_at"] or "",
            "excerpt": row["excerpt"] or "",
            "evidence_excerpt": row["excerpt"] or "",
            "involved_entity": row["involved_entity"] or "",
            "involved_role": row["involved_role"] or "",
            "claim": row["claim"] or "",
            "claim_code": row["claim_code"] or "",
            "detail_status": row["detail_status"] or "",
            "fingerprint": row["fingerprint"] or "",
        }

    _OFFICIAL_EVIDENCE_COLUMNS = (
        "evidence_id", "event_id", "task_id", "content_type", "involved_entity",
        "claim", "official_source", "official_source_url", "evidence_excerpt",
        "verification_result", "detail_json", "checked_at", "content_fingerprint",
    )

    #: ``official_evidence.verification_result`` 的合法取值。
    #: V4.1.4 / P0-3：写成枚举而不是"随便什么字符串"，是为了让
    #: "往表里塞一行 VERIFIED" 必须真的满足 VERIFIED 的结构前提。
    #: V4.2-A：新增 ``FINGERPRINT_STALE`` —— 指纹迁移后原结论作废，
    #: 用一个新的结论值表达"待重新核实"，而不是删除历史行（审计痕迹要留）。
    _EVIDENCE_RESULTS = frozenset({
        "VERIFIED", "NOT_SELECTED", "NO_EVIDENCE", "NO_ENTITY",
        "ENTITY_MISMATCH", "CLAIM_ESCALATED", "CLAIM_MISMATCH",
        "COUNT_UNVERIFIED", "TIME_MISMATCH", "EXCERPT_MISSING",
        "REPUTED_UNVERIFIED", "FINGERPRINT_STALE",
    })

    def save_official_evidence(self, record: Dict[str, Any]) -> Dict[str, Any]:
        """写入一条"官方证据 ↔ 内容"关联记录。

        ``evidence_id`` 由「内容指纹 + 事件 + 结论」决定，因此同一内容重复审核
        只会覆盖同一行，不会堆出几十条重复记录。

        V4.1.4 / P0-3：写入前校验结构不变量，防止"绕过检查器直接造一条
        VERIFIED 记录"：

        * ``verification_result`` 必须是已知结论枚举；
        * ``content_fingerprint`` 必须是 64 位十六进制（即真的算过指纹）；
        * ``evidence_id`` 必须是 ``oe-`` + 20 位十六进制；
        * ``VERIFIED`` 的记录必须能指回一条官方来源（``event_id`` 非空、
          链接落在官方域名内、带原文摘录）——否则"已核实"三个字没有依据。
        """
        evidence_id = str(record.get("evidence_id") or "")
        if not evidence_id:
            raise TaskQueueError("官方证据记录缺少 evidence_id")

        result = str(record.get("verification_result") or "")
        if result not in self._EVIDENCE_RESULTS:
            raise EvidenceWriteRefused(
                f"拒绝写入官方证据记录：未知的核实结论 {result!r}")

        fp = str(record.get("content_fingerprint") or "")
        if not (len(fp) == 64 and all(c in "0123456789abcdef" for c in fp)):
            raise EvidenceWriteRefused(
                "拒绝写入官方证据记录：content_fingerprint 不是有效的 SHA-256")

        if not (evidence_id.startswith("oe-") and len(evidence_id) == 23):
            raise EvidenceWriteRefused(
                f"拒绝写入官方证据记录：evidence_id 格式非法 {evidence_id!r}")

        if result == "VERIFIED":
            url = str(record.get("official_source_url") or "")
            if not str(record.get("event_id") or ""):
                raise EvidenceWriteRefused(
                    "拒绝写入 VERIFIED 证据记录：缺少 event_id，无法指回官方通报")
            if not url:
                raise EvidenceWriteRefused(
                    "拒绝写入 VERIFIED 证据记录：缺少官方来源链接")
            from content_quality import official_trust as trust
            if not trust.is_official_url(url):
                raise EvidenceWriteRefused(
                    f"拒绝写入 VERIFIED 证据记录：链接不在官方域名内 {url}")

        values = (
            evidence_id,
            str(record.get("event_id") or ""),
            str(record.get("task_id") or ""),
            str(record.get("content_type") or ""),
            str(record.get("involved_entity") or ""),
            str(record.get("claim") or ""),
            str(record.get("official_source") or ""),
            str(record.get("official_source_url") or ""),
            str(record.get("evidence_excerpt") or ""),
            str(record.get("verification_result") or ""),
            json.dumps(record.get("detail") or {}, ensure_ascii=False),
            str(record.get("checked_at") or self._now()),
            str(record.get("content_fingerprint") or ""),
        )
        placeholders = ",".join("?" * len(self._OFFICIAL_EVIDENCE_COLUMNS))
        with self._tx():
            self.conn.execute(
                f"INSERT OR REPLACE INTO official_evidence "
                f"({','.join(self._OFFICIAL_EVIDENCE_COLUMNS)}) VALUES ({placeholders})",
                values,
            )
        return record

    def list_official_evidence(self, *, task_id: Optional[str] = None,
                               result: Optional[str] = None,
                               limit: int = 200) -> List[Dict[str, Any]]:
        sql = "SELECT * FROM official_evidence"
        clauses: List[str] = []
        params: List[Any] = []
        if task_id:
            clauses.append("task_id = ?")
            params.append(str(task_id))
        if result:
            clauses.append("verification_result = ?")
            params.append(str(result))
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY checked_at DESC LIMIT ?"
        params.append(int(limit))
        return [self._official_evidence_from_row(r)
                for r in self.conn.execute(sql, params).fetchall()]

    @staticmethod
    def _official_evidence_from_row(row: sqlite3.Row) -> Dict[str, Any]:
        try:
            detail = json.loads(row["detail_json"] or "{}")
        except (TypeError, ValueError):
            detail = {}
        return {
            "evidence_id": row["evidence_id"],
            "event_id": row["event_id"] or "",
            "task_id": row["task_id"] or "",
            "content_type": row["content_type"] or "",
            "involved_entity": row["involved_entity"] or "",
            "claim": row["claim"] or "",
            "official_source": row["official_source"] or "",
            "official_source_url": row["official_source_url"] or "",
            "evidence_excerpt": row["evidence_excerpt"] or "",
            "verification_result": row["verification_result"] or "",
            "detail": detail,
            "checked_at": row["checked_at"] or "",
            "content_fingerprint": row["content_fingerprint"] or "",
        }

    # -------------------------------------------------------------- 更新状态
    def update_status(
        self,
        task_id: str,
        new_status: str,
        *,
        error: Optional[str] = None,
        payload: Optional[Dict[str, Any]] = None,
        content_type: Optional[str] = None,
        confirm_unknown: bool = False,
        clear_claim: bool = False,
        expected_revision: Any = None,
        now: Optional[Any] = None,
    ) -> Task:
        """更新任务状态，非法转换会抛 :class:`InvalidTransitionError`。

        ``content_type`` 非空时会同步写入 ``tasks.content_type`` 列——采集阶段
        入队的任务通常还没有体裁，直到生成阶段才能确定。不写这一列会让按体裁
        统计的报表全部归零（历史上就踩过这个坑）。
        """
        with self._tx():
            row = self.conn.execute(
                "SELECT * FROM tasks WHERE task_id = ?", (task_id,)
            ).fetchone()
            if row is None:
                raise TaskQueueError(f"任务不存在：{task_id}")
            current = Task.from_row(row)
            if expected_revision is not None:
                from .content_revision import TaskRevisionError
                if (current.status != st.SELECTED or new_status != st.CONTENT_GENERATED
                        or self.get_content_revision(task_id) != expected_revision):
                    raise TaskRevisionError("generation input changed before draft commit")
            target = st.assert_transition(
                current.status, new_status, confirm_unknown=confirm_unknown
            )
            # Serialize work-ID ownership and final status in this BEGIN IMMEDIATE.
            if target == st.PUBLISHED:
                saved = current.payload.get("publish")
                receipt = (payload or {}).get("publish", saved)
                if current.status == st.PUBLISHED and not (payload and "publish" in payload):
                    receipt = None
                elif current.status == st.PUBLISHED and saved is not None:
                    if receipt == saved and set(payload) == {"publish"}:
                        return current
                    raise st.InvalidTransitionError("已确认的发布回执不可替换")
                remote_id = receipt.get("remote_id") if isinstance(receipt, dict) else None
                if remote_id is not None:
                    owner = self.conn.execute(
                        "SELECT 1 FROM tasks WHERE status = ? AND task_id <> ? AND "
                        "trim(CAST(json_extract(payload_json, '$.publish.remote_id') AS TEXT)) = ? LIMIT 1",
                        (st.PUBLISHED, task_id, str(remote_id).strip()),
                    ).fetchone()
                    if owner:
                        target = st.assert_transition(current.status, st.UNKNOWN)
                        error = "作品编号已由其他任务确认，需人工核对"
                        payload = {**(payload or {}), "publish": {
                            "status": target, "ok": False, "verified": False, "retry_allowed": False,
                            "message": error, "reason_code": "duplicate_remote_id",
                            "conflicting_remote_id": str(remote_id), "remote_id": None,
                            "published_at": None, "real_publish_executed": False,
                            "source": receipt.get("source"),
                        }}
            # ---- V4.1.2 / F-01：进入 SELECTED 必须持有有效的选题审核 PASS 记录 ----
            # 这是最深的一道守卫：CLI、scheduler、pipeline、外部直接调用
            # update_status 全部经过这里，不存在只绕过某一层的可能。
            if target == st.SELECTED and current.status != st.SELECTED:
                topic_review.assert_enter_selected(self, current, now=now)
            if (target == current.status and error is None and payload is None
                    and not clear_claim and not content_type):
                return current

            sets = ["status = ?", "updated_at = ?"]
            params: List[Any] = [target, self._now()]
            if content_type:
                sets.append("content_type = ?")
                params.append(str(content_type))
            if error is not None:
                sets.append("last_error = ?")
                params.append(str(error)[:2000])
            if payload is not None:
                # V4.2-B1.2 / F-03：**不能**用顶层浅合并。
                # 见本模块顶部 ``merge_payload`` 的长注释：浅合并会让
                # ``{"news": {"fact_check_status": "OK"}}`` 把整个 news 块
                # （含 content / content_sha256 / published_at / source_key）
                # 替换成一个只有单个字段的对象，正文从此消失。
                new_payload = merge_payload(current.payload, payload)
                sets.append("payload_json = ?")
                params.append(
                    json.dumps(new_payload, ensure_ascii=False, sort_keys=True)
                )
            if clear_claim:
                sets.extend(["claimed_at = NULL", "claimed_by = NULL"])
            params.append(task_id)
            self.conn.execute(
                f"UPDATE tasks SET {', '.join(sets)} WHERE task_id = ?", params
            )
            updated = self.conn.execute(
                "SELECT * FROM tasks WHERE task_id = ?", (task_id,)
            ).fetchone()
            result = Task.from_row(updated)
            if expected_revision is not None:
                result.committed_revision = self.get_content_revision(task_id)
            return result

    def record_video_render(self, task_id: str, *, work_dir, output_mp4, registry) -> Dict[str, Any]:
        """核验本地成片回执并登记待终审状态，不晋级、不重新合成。"""
        from .video_render import record_video_render
        return record_video_render(self, task_id, work_dir=work_dir,
                                   output_mp4=output_mp4, registry=registry)

    def record_video_technical_review(self, task_id: str, *, work_dir, output_mp4, registry, ffmpeg_path="") -> Dict[str, Any]:
        """复核已登记成片的实际文件并保存技术证据，不代表终审或发布许可。"""
        from .video_technical_review import record_technical_review
        return record_technical_review(self, task_id, work_dir=work_dir,
                                       output_mp4=output_mp4, registry=registry, ffmpeg_path=ffmpeg_path)

    def unbind_media(
        self,
        task_id: str,
        *,
        reason: str,
        operator: str = "",
        keep_history: bool = True,
    ) -> Task:
        """**显式解绑**任务与素材的关联（唯一合法的解绑入口）。

        为什么要单独开一个方法：
            ``payload["media"]`` 被列入 :data:`PROTECTED_PAYLOAD_KEYS` 之后，
            普通 ``update_status(payload={"media": {}})`` 已经**无法**清空它。
            但"永远不能解绑"也不对 —— 素材被判定侵权、需要整体换图时，
            必须能解绑。两条要求同时成立的唯一做法，就是把解绑变成一个
            **有名字、有原因、有操作人、进审计**的独立操作，而不是某个空更新
            的副作用。

        纪律：
            * ``reason`` 必填 —— 无法解释的解绑等于掩盖；
            * 解绑**不改任务状态**，也不删任何证据，只在 ``payload["media"]``
              里留下 ``unbound_at`` / ``unbind_reason`` / ``unbind_operator``；
            * 历史的绑定内容压进 ``unbind_history``，可追溯"曾经绑过什么"。
        """
        why = str(reason or "").strip()
        if not why:
            raise TaskQueueError("解绑素材必须写明 reason（无法解释的解绑等于掩盖）")
        with self._tx():
            row = self.conn.execute(
                "SELECT * FROM tasks WHERE task_id = ?", (task_id,)
            ).fetchone()
            if row is None:
                raise TaskQueueError(f"任务不存在：{task_id}")
            current = Task.from_row(row)
            payload = dict(current.payload or {})
            media = payload.get("media")
            media = dict(media) if isinstance(media, dict) else {}
            ts = self._now()

            if keep_history:
                history = list(media.get("unbind_history") or [])
                history.append({
                    "at": ts,
                    "operator": operator,
                    "reason": why,
                    "previous": {k: v for k, v in media.items()
                                 if k != "unbind_history"},
                })
                new_media = {
                    "asset_ids": [],
                    "unbound_at": ts,
                    "unbind_reason": why,
                    "unbind_operator": operator,
                    # V4.2-B2-1a-R：不截断。旧实现 history[-20:] 会在第 21 次
                    # 解绑时静默丢掉最早的解绑审计，与 license_history 同属
                    # "不可察觉的证据销毁"，一并移除。
                    "unbind_history": history,
                }
            else:  # pragma: no cover - 审计优先，默认永不丢弃历史
                new_media = {"asset_ids": [], "unbound_at": ts,
                             "unbind_reason": why, "unbind_operator": operator}

            payload["media"] = new_media
            self.conn.execute(
                "UPDATE tasks SET payload_json = ?, updated_at = ? WHERE task_id = ?",
                (json.dumps(payload, ensure_ascii=False, sort_keys=True), ts, task_id),
            )
            updated = self.conn.execute(
                "SELECT * FROM tasks WHERE task_id = ?", (task_id,)
            ).fetchone()
            return Task.from_row(updated)

    def set_error(self, task_id: str, error: str) -> None:
        with self._tx():
            self.conn.execute(
                "UPDATE tasks SET last_error = ?, updated_at = ? WHERE task_id = ?",
                (str(error)[:2000], self._now(), task_id),
            )

    def increment_attempts(self, task_id: str) -> int:
        with self._tx():
            self.conn.execute(
                "UPDATE tasks SET attempts = attempts + 1, updated_at = ? WHERE task_id = ?",
                (self._now(), task_id),
            )
            row = self.conn.execute(
                "SELECT attempts FROM tasks WHERE task_id = ?", (task_id,)
            ).fetchone()
            return int(row["attempts"]) if row else 0

    # -------------------------------------------------------------- 领取任务
    def claim_next(
        self,
        *,
        status_from: str = st.READY,
        worker_id: Optional[str] = None,
        task_type: Optional[str] = None,
    ) -> Optional[Task]:
        """原子地领取下一条待执行任务并置为 RUNNING。

        使用 ``BEGIN IMMEDIATE`` + 事务内二次条件校验，确保多进程下
        同一条任务只会被一个领取者拿到。
        """
        src = st.validate_status(status_from)
        if src != st.READY:
            raise TaskQueueError("claim_next 只允许从 READY 领取任务")
        if not st.can_transition(src, st.RUNNING):  # pragma: no cover - 常量保证
            raise TaskQueueError("READY → RUNNING 不是合法转换")

        ts = self._now()
        worker = worker_id or f"worker-{uuid.uuid4().hex[:8]}"

        with self._tx():
            sql = "SELECT task_id FROM tasks WHERE status = ?"
            params: List[Any] = [src]
            if task_type:
                sql += " AND task_type = ?"
                params.append(task_type)
            sql += " ORDER BY created_at ASC, task_id ASC LIMIT 1"
            row = self.conn.execute(sql, params).fetchone()
            if row is None:
                return None
            tid = row["task_id"]
            cur = self.conn.execute(
                """
                UPDATE tasks
                   SET status = ?, claimed_at = ?, claimed_by = ?,
                       attempts = attempts + 1, updated_at = ?
                 WHERE task_id = ? AND status = ?
                """,
                (st.RUNNING, ts, worker, ts, tid, src),
            )
            if cur.rowcount != 1:
                # 已被其他进程领取
                return None
            updated = self.conn.execute(
                "SELECT * FROM tasks WHERE task_id = ?", (tid,)
            ).fetchone()
            return Task.from_row(updated)

    def release(self, task_id: str, *, to_status: str = st.READY, error: Optional[str] = None) -> Task:
        """释放任务（RUNNING → READY 等），并清空领取标记。"""
        return self.update_status(task_id, to_status, error=error, clear_claim=True)

    # --------------------------------------------------- 生成阶段的软租约
    # 说明：以下方法**不修改状态机**，只是把既有 claimed_by/claimed_at 字段
    # 当作生成阶段的租约使用，用于让多个调度实例互斥地处理同一条任务。
    def claim_for_processing(
        self,
        task_id: str,
        *,
        worker_id: str,
        statuses: Sequence[str] = (st.COLLECTED, st.SELECTED),
        lease_seconds: int = 900,
    ) -> bool:
        """原子领取一条「待生成」任务；成功返回 ``True``。

        只有 ``UPDATE`` 命中 1 行才算领取成功：任务已被其他 worker 占用且
        租约未过期时返回 ``False``（调用方应跳过该任务）。
        """
        if not worker_id:
            raise TaskQueueError("worker_id 不能为空")
        vals = [st.validate_status(s) for s in statuses]
        if not vals:
            raise TaskQueueError("statuses 不能为空")
        ts = self._now()
        stale_before = to_iso(parse_iso(ts) - timedelta(seconds=max(1, int(lease_seconds))))
        placeholders = ",".join("?" * len(vals))
        sql = (
            "UPDATE tasks SET claimed_by = ?, claimed_at = ?, updated_at = ? "
            f"WHERE task_id = ? AND status IN ({placeholders}) "
            "AND (claimed_by IS NULL OR claimed_by = '' OR claimed_by = ? "
            "OR claimed_at IS NULL OR claimed_at < ?)"
        )
        params: List[Any] = [worker_id, ts, ts, task_id, *vals, worker_id, stale_before]
        with self._tx():
            cur = self.conn.execute(sql, params)
            return cur.rowcount == 1

    def release_processing_claim(self, task_id: str, *, worker_id: str) -> bool:
        """释放自己持有的生成租约（只清自己占用的，不影响他人）。"""
        with self._tx():
            cur = self.conn.execute(
                "UPDATE tasks SET claimed_at = NULL, claimed_by = NULL, updated_at = ? "
                "WHERE task_id = ? AND claimed_by = ?",
                (self._now(), task_id, worker_id),
            )
            return cur.rowcount == 1

    def list_claimable(
        self,
        *,
        statuses: Sequence[str] = (st.COLLECTED, st.SELECTED),
        limit: int = 50,
        offset: int = 0,
        stale_seconds: int = 900,
    ) -> List[Task]:
        """列出可领取的任务（未被占用，或占用租约已过期）。"""
        vals = [st.validate_status(s) for s in statuses]
        placeholders = ",".join("?" * len(vals))
        stale_before = to_iso(
            parse_iso(self._now()) - timedelta(seconds=max(1, int(stale_seconds)))
        )
        sql = (
            "SELECT * FROM tasks "
            f"WHERE status IN ({placeholders}) "
            "AND (claimed_by IS NULL OR claimed_by = '' "
            "OR claimed_at IS NULL OR claimed_at < ?) "
            "ORDER BY created_at ASC, rowid ASC LIMIT ? OFFSET ?"
        )
        params: List[Any] = [*vals, stale_before, int(limit), int(offset)]
        return [Task.from_row(r) for r in self.conn.execute(sql, params).fetchall()]

    # -------------------------------------------------------------- 中断恢复
    def recover_interrupted(self, *, worker_id: Optional[str] = None) -> Dict[str, int]:
        """把中断遗留的任务恢复到安全状态。

        - RUNNING → ``recover_running_to``（默认 READY，可重跑）
        - PUBLISHING → ``recover_publishing_to``（默认 UNKNOWN，禁止自动重试）

        :param worker_id: 只恢复“不是本 worker 领取”的任务（本 worker 仍在跑的不动）。
        """
        result: Dict[str, int] = {}
        ts = self._now()
        plan = [
            (st.RUNNING, self.recover_running_to),
            (st.PUBLISHING, self.recover_publishing_to),
        ]
        for src, dst in plan:
            if src == dst or not st.can_transition(src, dst):
                result[f"{src}->{dst}"] = 0
                continue
            sql = "UPDATE tasks SET status = ?, claimed_at = NULL, claimed_by = NULL, updated_at = ?"
            params: List[Any] = [dst, ts]
            if dst == st.UNKNOWN:
                sql += ", last_error = COALESCE(NULLIF(last_error, ''), '') || ' [recovered: 发布结果未知，禁止自动重试]'"
            sql += " WHERE status = ?"
            params.append(src)
            if worker_id:
                sql += " AND (claimed_by IS NULL OR claimed_by != ?)"
                params.append(worker_id)
            with self._tx():
                cur = self.conn.execute(sql, params)
                result[f"{src}->{dst}"] = cur.rowcount
        return result


def resolve_content_type(task: "Task") -> str:
    """解析一条任务的体裁。

    优先 ``tasks.content_type`` 列；老数据这一列是空的（采集阶段还不知道体裁），
    于是退回 ``payload.content.content_type``。两处都没有就返回空串，由调用方
    决定记成 ``unknown`` 还是跳过——**不允许**瞎猜。
    """
    ct = str(getattr(task, "content_type", "") or "").strip()
    if ct:
        return ct
    payload = getattr(task, "payload", None) or {}
    if isinstance(payload, dict):
        content = payload.get("content")
        if isinstance(content, dict):
            return str(content.get("content_type") or "").strip()
    return ""


def count_by_content_type(
    queue: "TaskQueue", *, status: str
) -> Dict[str, int]:
    """按体裁统计某状态的任务数（体裁解析走 :func:`resolve_content_type`）。"""
    counts: Dict[str, int] = {}
    for task in queue.list_tasks(status=status, limit=100000):
        ct = resolve_content_type(task) or "unknown"
        counts[ct] = counts.get(ct, 0) + 1
    return counts


__all__ = [
    "TaskQueue", "TaskQueueError", "normalize_order", "ALLOWED_ORDER_COLUMNS",
    "resolve_content_type", "count_by_content_type",
]
