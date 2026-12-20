"""素材登记表（SQLite）。

与任务队列共用同一个数据库文件也可以，但表与连接独立管理，互不干扰。

去重规则（需求 6.11）：
    * 有文件（sha256 非空）→ 按 ``sha256`` 唯一；
    * 无文件（仅登记链接）→ 按 ``(source_url, trend_id, media_type)`` 唯一。
"""
from __future__ import annotations

import sqlite3
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from ..sqliteconn import ThreadLocalSQLite
from ..timeutil import now_iso
from .payload_integrity import PayloadIntegrityError, decode_payload, encode_payload

# 下载状态
NOT_ATTEMPTED = "NOT_ATTEMPTED"
DOWNLOADED = "DOWNLOADED"
FAILED = "FAILED"
SKIPPED_NO_RIGHTS = "SKIPPED_NO_RIGHTS"
LINK_ONLY = "LINK_ONLY"

# 权益状态
RIGHTS_UNKNOWN = "unknown"
RIGHTS_OWNED = "owned"
RIGHTS_LICENSED = "licensed"
RIGHTS_PUBLIC_DOMAIN = "public_domain"
RIGHTS_CC0 = "cc0"
RIGHTS_ALLOWED = frozenset({RIGHTS_OWNED, RIGHTS_LICENSED, RIGHTS_PUBLIC_DOMAIN, RIGHTS_CC0})
ALL_RIGHTS = frozenset({RIGHTS_UNKNOWN, *RIGHTS_ALLOWED})

#: 核验资格已取消（不在 {VERIFIED, DEFERRED} 内，故 publish_candidate 为 False）。
#: 仅由 :meth:`MediaRegistry.disqualify_verification` 写入；不改 rights_status。
VERIFICATION_DISQUALIFIED = "DISQUALIFIED"
#: D-059 第 2 项：被新 AI 配图替换的旧图（不在 VERIFIED/DEFERRED 内 → 不是发布候选）
VERIFICATION_SUPERSEDED = "SUPERSEDED"

#: V4.2-B2-1a：12 个授权扩展列的**规范名与顺序**。
#:
#: 这 12 列是 V3.3 通过 ``scripts/migrate_media_rights_v33.py`` 单独迁进生产库的，
#: 但没有进过本文件的 ``SCHEMA`` —— 于是长期存在「测试库 19 列 / 生产库 31 列」
#: 的结构分裂：所有测试跑在 19 列库上，写这 12 列的代码永远不会被测到。
#:
#: 本轮把列补进 ``SCHEMA``（新建库直接 31 列），同时**保留**列探测逻辑：
#: 生产上未迁移的旧库、以及专门用来验证降级行为的 19 列夹具，仍然要能安全运行。
LICENSE_COLUMNS: Tuple[str, ...] = (
    "rights_holder",
    "license_type",
    "license_source",
    "license_document_path",
    "license_document_sha256",
    "license_valid_from",
    "license_valid_until",
    "license_territory",
    "allowed_uses",
    "attribution_required",
    "attribution_text",
    "portrait_rights_status",
)

#: 素材 ``payload_json`` 的**保留键**：任何普通 payload 写入入口都不得触碰。
#:
#: * ``license_history`` —— V4.2-B2-1a-R：此前 ``set_payload()`` 是浅合并，
#:   ``set_payload(aid, {"license_history": []})`` 能把整段审计抹成空；把伪造
#:   条目塞进去还能冒充"某年某月某人改过"。审计历史一旦可被普通写入入口改写，
#:   "台账不可否认"就无从谈起。它**只允许** :meth:`MediaRegistry.upgrade_license`
#:   追加，其余入口一律拒绝。
#: * ``media`` —— 任务级素材绑定写在 ``tasks.payload["media"]``，
#:   素材自身的 payload 里出现同名键没有任何读者，却可能被后来的代码误读成绑定。
#:   堵在入口比事后区分便宜。
RESERVED_PAYLOAD_KEYS: Tuple[str, ...] = ("license_history", "media")

#: 19 列基础结构（迁移脚本用 ``EXPECTED_EXISTING`` 固化的同一份清单）
BASE_COLUMNS: Tuple[str, ...] = (
    "asset_id", "trend_id", "source_url", "local_path", "media_type", "sha256",
    "content_type", "size_bytes", "download_status", "rights_status",
    "license_evidence", "usage_restrictions", "verification_status",
    "verification_notes", "failure_reason", "source_platform",
    "payload_json", "created_at", "updated_at",
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS media_assets (
    asset_id             TEXT PRIMARY KEY,
    trend_id             TEXT,
    source_url           TEXT NOT NULL,
    local_path           TEXT,
    media_type           TEXT NOT NULL,
    sha256               TEXT,
    content_type         TEXT,
    size_bytes           INTEGER,
    download_status      TEXT NOT NULL,
    rights_status        TEXT NOT NULL,
    license_evidence     TEXT,
    usage_restrictions   TEXT,
    verification_status  TEXT,
    verification_notes   TEXT,
    failure_reason       TEXT,
    source_platform      TEXT,
    payload_json         TEXT,
    created_at           TEXT NOT NULL,
    updated_at           TEXT NOT NULL,
    -- V4.2-B2-1a：12 个授权扩展列（与生产库 ALTER TABLE 后的顺序一致）
    rights_holder            TEXT,
    license_type             TEXT,
    license_source           TEXT,
    license_document_path    TEXT,
    license_document_sha256  TEXT,
    license_valid_from       TEXT,
    license_valid_until      TEXT,
    license_territory        TEXT,
    allowed_uses             TEXT,
    attribution_required     INTEGER,
    attribution_text         TEXT,
    portrait_rights_status   TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_media_sha
    ON media_assets(sha256) WHERE sha256 IS NOT NULL AND sha256 != '';
CREATE UNIQUE INDEX IF NOT EXISTS ux_media_source
    ON media_assets(source_url, IFNULL(trend_id, ''), media_type);
CREATE INDEX IF NOT EXISTS ix_media_trend ON media_assets(trend_id);
CREATE INDEX IF NOT EXISTS ix_media_rights ON media_assets(rights_status);
"""


class MediaRegistryError(Exception):
    """素材登记层错误。"""


class RegistryPayloadError(MediaRegistryError, PayloadIntegrityError):
    """A single stored payload is invalid; never replace it implicitly."""


def _decode_registry_payload(raw: Any) -> Dict[str, Any]:
    try:
        return decode_payload(raw)
    except PayloadIntegrityError as exc:
        raise RegistryPayloadError("素材payload损坏，需人工核验；禁止覆盖") from exc


def _encode_registry_payload(value: Dict[str, Any]) -> str:
    try:
        return encode_payload(value)
    except PayloadIntegrityError as exc:
        raise MediaRegistryError("素材payload不合法，拒绝写入") from exc


def _normalize_attribution(value: Any) -> Optional[int]:
    """Reject ambiguous values before SQLite affinity can erase their type."""
    if value is None:
        return None
    if type(value) is int and value in (0, 1):
        return value
    if type(value) is str and value in ("0", "1"):
        return int(value)
    raise MediaRegistryError("attribution_required 必须是整数0/1、精确文本0/1或NULL")


def _blank_value(value: Any) -> bool:
    """授权字段的"空"判定。``0`` 与 ``False`` **不算空**（``attribution_required=0``
    是"明确不要求署名"这一条真实结论，不是"没填"）。"""
    if value is None:
        return True
    if isinstance(value, str):
        return not value.strip()
    return False


@dataclass
class MediaAssetRecord:
    asset_id: str
    trend_id: Optional[str]
    source_url: str
    media_type: str
    download_status: str
    rights_status: str
    local_path: Optional[str] = None
    sha256: Optional[str] = None
    content_type: str = ""
    size_bytes: int = 0
    license_evidence: str = ""
    usage_restrictions: str = ""
    verification_status: str = ""
    verification_notes: str = ""
    failure_reason: str = ""
    source_platform: str = ""
    payload: Dict[str, Any] = field(default_factory=dict)
    created_at: str = ""
    updated_at: str = ""

    # ---- V4.2-B2-1a：12 个授权扩展字段 ----
    # 默认**全部为 None**，语义是"没有记录"，而不是"没有限制"。
    # 任何消费方都必须把 None 读成 UNKNOWN 并拒绝放行，绝不允许自动补齐。
    rights_holder: Optional[str] = None
    license_type: Optional[str] = None
    license_source: Optional[str] = None
    license_document_path: Optional[str] = None
    license_document_sha256: Optional[str] = None
    license_valid_from: Optional[str] = None
    license_valid_until: Optional[str] = None
    license_territory: Optional[str] = None
    allowed_uses: Optional[str] = None
    attribution_required: Optional[int] = None
    attribution_text: Optional[str] = None
    portrait_rights_status: Optional[str] = None

    @property
    def rights_allowed(self) -> bool:
        return str(self.rights_status or "").lower() in RIGHTS_ALLOWED

    @property
    def file_present(self) -> bool:
        return bool(self.local_path) and str(self.download_status) == DOWNLOADED

    @property
    def publish_candidate(self) -> bool:
        """是否可以进入发布候选：权益通过 + 文件已校验通过。

        **V4.2-B2-1a 起这个属性不再等于"可以发布"。** 它只覆盖 19 列基础结构
        能表达的三件事（权益枚举 / 文件在位 / 校验状态），完全不看授权台账。
        真正的放行判定见 :func:`content_quality.license_policy.structured_publish_candidate`。

        保留旧语义是为了不破坏既有调用方与测试契约；新逻辑只能**在它之上收紧**，
        不允许任何地方用它把结构化判定的拒绝结果翻回通过。
        """
        return (
            self.rights_allowed
            and self.file_present
            and self.verification_status in ("VERIFIED", "DEFERRED")
        )

    @property
    def license_ledger_present(self) -> bool:
        """12 个授权扩展列里是否有任何一项被真正填写过。

        返回 ``False`` 才是常态：生产存量素材这 12 列全为 NULL。
        **本属性只回答"有没有填"，不回答"填得对不对"**，不得单独作为放行依据。
        """
        return any(getattr(self, name) is not None for name in LICENSE_COLUMNS)

    def license_fields(self) -> Dict[str, Any]:
        """12 个授权扩展字段的裸取值（供策略层消费，不做任何推断）。"""
        return {name: getattr(self, name) for name in LICENSE_COLUMNS}

    def to_dict(self) -> Dict[str, Any]:
        return {
            "asset_id": self.asset_id,
            "trend_id": self.trend_id,
            "source_url": self.source_url,
            "local_path": self.local_path,
            "media_type": self.media_type,
            "sha256": self.sha256,
            "content_type": self.content_type,
            "size_bytes": self.size_bytes,
            "download_status": self.download_status,
            "rights_status": self.rights_status,
            "rights_allowed": self.rights_allowed,
            "license_evidence": self.license_evidence,
            "usage_restrictions": self.usage_restrictions,
            "verification_status": self.verification_status,
            "verification_notes": self.verification_notes,
            "failure_reason": self.failure_reason,
            "source_platform": self.source_platform,
            "file_present": self.file_present,
            "publish_candidate": self.publish_candidate,
            "license_ledger_present": self.license_ledger_present,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "payload": dict(self.payload),
            **self.license_fields(),
        }

    @classmethod
    def from_row(cls, row: Any) -> "MediaAssetRecord":
        d = dict(row)
        payload = _decode_registry_payload(d.get("payload_json"))
        # 19 列旧库的 row 里没有这 12 个键 → ``d.get`` 返回 None，
        # 语义正好等于"无记录"。**不能**用下标访问，否则 19 列库直接 KeyError。
        # 保留 SQLite 的原始读取值，禁止把历史非法值转换为合法署名标记。
        attribution = d.get("attribution_required")
        return cls(
            asset_id=d["asset_id"],
            trend_id=d.get("trend_id"),
            source_url=d["source_url"],
            local_path=d.get("local_path"),
            media_type=d["media_type"],
            sha256=d.get("sha256"),
            content_type=d.get("content_type") or "",
            size_bytes=int(d.get("size_bytes") or 0),
            download_status=d["download_status"],
            rights_status=d["rights_status"],
            license_evidence=d.get("license_evidence") or "",
            usage_restrictions=d.get("usage_restrictions") or "",
            verification_status=d.get("verification_status") or "",
            verification_notes=d.get("verification_notes") or "",
            failure_reason=d.get("failure_reason") or "",
            source_platform=d.get("source_platform") or "",
            payload=payload,
            created_at=d.get("created_at") or "",
            updated_at=d.get("updated_at") or "",
            # attribution_required 保留原始读取值，供授权判定拒绝非法历史值
            **{name: d.get(name) for name in LICENSE_COLUMNS
               if name != "attribution_required"},
            attribution_required=attribution,
        )


class MediaRegistry:
    """素材登记表访问层。"""

    def __init__(
        self,
        db_path: str | Path,
        *,
        busy_timeout_ms: int = 5000,
        journal_mode: str = "WAL",
        timezone: str = "Asia/Shanghai",
    ) -> None:
        # V4.1.4 / P0-5：与 TaskQueue 共用同一套角色判定，避免"队列只读、素材表可写"
        # 这种半开状态（两者通常指向同一个库文件）。
        from .. import db_guard

        self.db_path = db_guard.resolve_db_path(db_path)
        self.db_identity = db_guard.identity(self.db_path)
        allowed, reason = db_guard.write_policy(self.db_path)
        self.write_allowed = allowed
        self.write_refusal_reason = reason
        self.read_only = not allowed
        self.busy_timeout_ms = int(busy_timeout_ms)
        self.journal_mode = journal_mode.upper()
        self.timezone = timezone
        # 每线程一条连接：调度器的工作线程也会读写素材表，单连接会跨线程报错。
        self._db = ThreadLocalSQLite(self._open_conn)
        #: 授权扩展列的探测缓存（``None`` = 还没探过）
        self._license_cols: Optional[frozenset] = None

    # ------------------------------------------------------------ 连接
    def _open_conn(self) -> sqlite3.Connection:
        from .. import db_guard

        if self.read_only:
            if not self.db_path.exists():
                raise db_guard.DatabasePathError(
                    f"只读打开失败：数据库不存在 {self.db_path}")
            conn = sqlite3.connect(
                f"file:{self.db_path.as_posix()}?mode=ro", uri=True,
                timeout=self.busy_timeout_ms / 1000.0, isolation_level=None,
            )
        else:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(
                str(self.db_path), timeout=self.busy_timeout_ms / 1000.0,
                isolation_level=None,
            )
        conn.row_factory = sqlite3.Row
        conn.execute(f"PRAGMA busy_timeout = {self.busy_timeout_ms}")
        if self.read_only:
            # SQLite 层兜底：素材表的全部 INSERT/UPDATE 都被挡住。
            conn.execute("PRAGMA query_only = ON")
        else:
            conn.execute(f"PRAGMA journal_mode = {self.journal_mode}")
        return conn

    @property
    def conn(self) -> sqlite3.Connection:
        return self._db.conn

    def close(self) -> None:
        self._db.close()

    def __enter__(self) -> "MediaRegistry":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    def init_db(self) -> "MediaRegistry":
        """V4.1.4 / P0-5：结构已就绪时零 DDL（只发 SELECT / PRAGMA）。"""
        from .. import db_guard

        if not db_guard.missing_schema(self.conn, (("media_assets", None),)):
            return self
        db_guard.assert_ddl_allowed(self.db_path)
        self.conn.executescript(SCHEMA)
        # 表刚建出来 → 之前探测到的「无此列」结论作废
        self._license_cols = None
        return self

    # ------------------------------------------------------- 列探测（降级基础）
    def available_license_columns(self) -> frozenset:
        """当前库里**真实存在**的授权扩展列集合。

        返回 ``frozenset()`` 意味着这是一张 19 列的旧表：12 列一列都没有，
        授权台账在结构上就无处可存。调用方必须据此拒绝放行，
        而不是把"读不到"当成"没有限制"。
        """
        if self._license_cols is None:
            try:
                cols = {row[1] for row in self.conn.execute(
                    "PRAGMA table_info(media_assets)")}
            except sqlite3.Error:
                cols = set()
            self._license_cols = frozenset(c for c in LICENSE_COLUMNS if c in cols)
        return self._license_cols

    def _now(self) -> str:
        return now_iso(self.timezone)

    # ------------------------------------------------------------ 写入
    def register(
        self,
        *,
        source_url: str,
        media_type: str,
        trend_id: Optional[str] = None,
        local_path: Optional[str] = None,
        sha256: Optional[str] = None,
        content_type: str = "",
        size_bytes: int = 0,
        download_status: str = NOT_ATTEMPTED,
        rights_status: str = RIGHTS_UNKNOWN,
        license_evidence: str = "",
        usage_restrictions: str = "",
        verification_status: str = "",
        verification_notes: str = "",
        failure_reason: str = "",
        source_platform: str = "",
        payload: Optional[Dict[str, Any]] = None,
        # ---- V4.2-B2-1a：12 个授权扩展字段，全部 keyword-only 且默认 None ----
        rights_holder: Optional[str] = None,
        license_type: Optional[str] = None,
        license_source: Optional[str] = None,
        license_document_path: Optional[str] = None,
        license_document_sha256: Optional[str] = None,
        license_valid_from: Optional[str] = None,
        license_valid_until: Optional[str] = None,
        license_territory: Optional[str] = None,
        allowed_uses: Optional[str] = None,
        attribution_required: Optional[int] = None,
        attribution_text: Optional[str] = None,
        portrait_rights_status: Optional[str] = None,
    ) -> Tuple[MediaAssetRecord, bool]:
        """登记一条素材。重复登记（同 sha256 或同来源）返回已存在记录，``created=False``。

        12 个授权字段默认 ``None``：**不给默认值、不做推断、不自动补齐**。
        传了值但目标库没有这些列时抛 :class:`MediaRegistryError` ——
        静默丢弃授权证据比不登记更危险（会让人以为"已经登记过了"）。
        """
        attribution_required = _normalize_attribution(attribution_required)
        if not source_url:
            raise MediaRegistryError("source_url 不能为空")
        if not media_type:
            raise MediaRegistryError("media_type 不能为空")
        if payload is not None and not isinstance(payload, dict):
            raise MediaRegistryError("登记素材payload必须为字典")
        if isinstance(payload, dict):
            # V4.2-B2-1a-R：登记是"初始状态声明"，同样不接保留键 ——
            # 否则 ``register(payload={"license_history": [...]})`` 就成了绕过
            # upgrade_license() 写审计的第二条路。
            reserved = sorted(k for k in payload if k in RESERVED_PAYLOAD_KEYS)
            if reserved:
                raise MediaRegistryError(
                    f"登记素材时不允许携带保留键：{', '.join(reserved)}。"
                    "授权历史只能由 upgrade_license() 追加。")

        existing = self.find_existing(source_url=source_url, trend_id=trend_id,
                                      media_type=media_type, sha256=sha256)
        if existing is not None:
            return existing, False

        ts = self._now()
        record = MediaAssetRecord(
            asset_id=uuid.uuid4().hex,
            trend_id=trend_id,
            source_url=source_url,
            local_path=local_path,
            media_type=media_type,
            sha256=sha256,
            content_type=content_type,
            size_bytes=int(size_bytes or 0),
            download_status=download_status,
            rights_status=(rights_status or RIGHTS_UNKNOWN).lower(),
            license_evidence=license_evidence,
            usage_restrictions=usage_restrictions,
            verification_status=verification_status,
            verification_notes=verification_notes,
            failure_reason=failure_reason,
            source_platform=source_platform,
            payload=payload or {},
            created_at=ts,
            updated_at=ts,
            rights_holder=rights_holder,
            license_type=license_type,
            license_source=license_source,
            license_document_path=license_document_path,
            license_document_sha256=license_document_sha256,
            license_valid_from=license_valid_from,
            license_valid_until=license_valid_until,
            license_territory=license_territory,
            allowed_uses=allowed_uses,
            attribution_required=attribution_required,
            attribution_text=attribution_text,
            portrait_rights_status=portrait_rights_status,
        )

        cols: List[str] = ["asset_id", "trend_id", "source_url", "local_path",
                           "media_type", "sha256", "content_type", "size_bytes",
                           "download_status", "rights_status", "license_evidence",
                           "usage_restrictions", "verification_status",
                           "verification_notes", "failure_reason", "source_platform",
                           "payload_json", "created_at", "updated_at"]
        values: List[Any] = [
            record.asset_id, record.trend_id, record.source_url, record.local_path,
            record.media_type, record.sha256, record.content_type, record.size_bytes,
            record.download_status, record.rights_status, record.license_evidence,
            record.usage_restrictions, record.verification_status,
            record.verification_notes, record.failure_reason, record.source_platform,
            _encode_registry_payload(record.payload),
            record.created_at, record.updated_at,
        ]

        available = self.available_license_columns()
        supplied = {name: getattr(record, name) for name in LICENSE_COLUMNS
                    if getattr(record, name) is not None}
        missing = sorted(set(supplied) - available)
        if missing:
            raise MediaRegistryError(
                "目标库 media_assets 缺少授权扩展列，无法保存授权证据："
                f"{', '.join(missing)}。拒绝静默丢弃（fail closed）。")
        for name in LICENSE_COLUMNS:
            if name in available:
                cols.append(name)
                values.append(getattr(record, name))

        placeholders = ",".join("?" for _ in cols)
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            try:
                self.conn.execute(
                    f"INSERT INTO media_assets ({','.join(cols)}) VALUES ({placeholders})",
                    tuple(values),
                )
            except sqlite3.IntegrityError:
                if self.conn.in_transaction:
                    self.conn.execute("ROLLBACK")
                again = self.find_existing(source_url=source_url, trend_id=trend_id,
                                           media_type=media_type, sha256=sha256)
                if again is None:
                    raise
                return again, False
            self.conn.execute("COMMIT")
        except BaseException:
            if self.conn.in_transaction:
                self.conn.execute("ROLLBACK")
            raise
        return record, True

    def upgrade_license(
        self,
        asset_id: str,
        *,
        fields: Dict[str, Any],
        operator: str = "",
        reason: str = "",
        allow_clear: bool = False,
    ) -> MediaAssetRecord:
        """给已登记素材补录/更新授权台账（12 列）。**唯一的授权写入入口。**

        纪律（V4.2-B2-1a 立，V4.2-B2-1a-R 加固）：

        1. **只写这 12 列**，绝不顺带改 ``rights_status`` —— 补台账不等于改权益结论；
        2. 已存在的非空证据**不允许**被空值擦掉（``allow_clear=False`` 时直接拒绝）；
        3. 每次写入都在 ``payload["license_history"]`` **追加**一条审计，含
           ``event_id`` / ``at`` / ``operator`` / ``reason`` / ``changed`` /
           ``before`` / ``after``。``before`` 与 ``after`` 保存**实际取值**，
           不能只记字段名 —— 否则事后无法回答"从什么改成了什么"；
        4. 历史**不截断**。旧实现 `history[-20:]` 会在第 21 次写入时静默丢掉
           最早的记录，那是无法察觉的证据销毁；
        5. 目标库缺列 → 抛错，不静默降级；
        6. ``operator`` 必填。这是**身份声明**，不是身份认证：它让审计可读，
           但无法阻止有数据库写权限的人绕过本方法直接改库（见模块文档）；
        7. 整个"取锁 → 读最新 → 校验 → 生成 before/after → 追加 → 提交"
           在**同一个** ``BEGIN IMMEDIATE`` 事务内完成。旧实现先 ``get()``
           再开事务，两个线程会各自基于同一份旧 payload 写回，后提交者的
           审计条目覆盖先提交者（实测 30/30 轮丢记录）。
        """
        if not isinstance(fields, dict) or not fields:
            raise MediaRegistryError("fields 不能为空")
        unknown = sorted(set(fields) - set(LICENSE_COLUMNS))
        if unknown:
            raise MediaRegistryError(
                f"不认识的授权字段：{', '.join(unknown)}（只能写 12 个授权扩展列）")
        fields = dict(fields)
        if "attribution_required" in fields:
            fields["attribution_required"] = _normalize_attribution(fields["attribution_required"])
        op = str(operator or "").strip()
        if not op:
            raise MediaRegistryError(
                "operator 必填：授权变更必须记录操作者，拒绝匿名写入授权台账")

        available = self.available_license_columns()
        missing = sorted(set(fields) - available)
        if missing:
            raise MediaRegistryError(
                f"目标库缺少授权扩展列，无法写入：{', '.join(missing)}")

        ts = self._now()
        # 先取写锁，再读 —— 顺序不能颠倒，否则读到的历史随时会被别的写者替换
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            row = self.conn.execute(
                "SELECT * FROM media_assets WHERE asset_id = ?", (asset_id,)
            ).fetchone()
            if row is None:
                raise MediaRegistryError(f"素材不存在：{asset_id}")
            current = MediaAssetRecord.from_row(row)

            changes: Dict[str, Any] = {}
            before_values: Dict[str, Any] = {}
            cleared: List[str] = []
            for name, value in fields.items():
                old = getattr(current, name)
                if _blank_value(value) and not _blank_value(old):
                    if not allow_clear:
                        raise MediaRegistryError(
                            f"拒绝用空值擦除已有授权字段 {name}"
                            "（需要显式清空请传 allow_clear=True）")
                    cleared.append(name)
                if value == old:
                    continue
                changes[name] = value
                before_values[name] = old
            if not changes:
                self.conn.execute("COMMIT")
                return current

            history = list((current.payload or {}).get("license_history") or [])
            history.append({
                "event_id": uuid.uuid4().hex,
                "at": ts,
                "operator": op,
                "reason": str(reason or ""),
                "changed": sorted(changes),
                "before": {k: before_values[k] for k in sorted(changes)},
                "after": {k: changes[k] for k in sorted(changes)},
                "cleared": sorted(cleared),
            })
            audit_payload = dict(current.payload or {})
            # 不截断：完整保留。需要归档时必须另做可验证的归档机制，不能悄悄丢。
            audit_payload["license_history"] = history

            updates: Dict[str, Any] = dict(changes)
            updates["updated_at"] = ts
            updates["payload_json"] = _encode_registry_payload(audit_payload)
            assignments = ", ".join(f"{name} = ?" for name in updates)
            params: List[Any] = list(updates.values()) + [asset_id]
            self.conn.execute(
                f"UPDATE media_assets SET {assignments} WHERE asset_id = ?",
                tuple(params),
            )
            self.conn.execute("COMMIT")
        except BaseException:
            if self.conn.in_transaction:
                self.conn.execute("ROLLBACK")
            raise

        updated = self.get(asset_id)
        if updated is None:  # pragma: no cover - 同一事务内不可能
            raise MediaRegistryError(f"写入后读不回：{asset_id}")
        return updated

    def set_payload(self, asset_id: str, patch: Dict[str, Any]) -> MediaAssetRecord:
        """浅合并写入素材的 ``payload_json``（**只加键，不删键**）。

        存在的理由是 ``license_binding`` 需要 ``payload["authorization"]`` 的写入口：
        V3.3 引入哈希绑定后，全项目**没有任何地方写过这个键**，于是
        ``verify_binding()`` 在生产里恒为 ``NO_RECORD`` —— 那道防线从未生效。

        V4.2-B2-1a-R：**拒绝**写入 :data:`RESERVED_PAYLOAD_KEYS` 里的键。
        浅合并意味着"名字对就能整体替换"，所以 ``{"license_history": []}``
        能抹掉审计、``{"license_history": [伪造条目]}`` 能伪造审计 ——
        这两件事都实测成功过。审计历史只能由 :meth:`upgrade_license` 追加。

        同样重要的是**读的位置**：``payload_json`` 是整列覆盖写，若在读之后才
        取写锁，另一线程刚追加的审计条目会被这份陈旧快照覆盖掉 —— 等于换个
        入口丢证据。所以整段"取锁 → 读最新 payload → 合并 → 写回"必须在同一个
        ``BEGIN IMMEDIATE`` 内。
        """
        if not isinstance(patch, dict) or not patch:
            raise MediaRegistryError("patch 不能为空")
        reserved = sorted(k for k in patch if k in RESERVED_PAYLOAD_KEYS)
        if reserved:
            raise MediaRegistryError(
                f"拒绝通过 set_payload 写入保留键：{', '.join(reserved)}。"
                "授权历史只能由 upgrade_license() 追加；任务级媒体绑定只能由"
                "队列的显式绑定/解绑接口维护。")
        ts = self._now()
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            row = self.conn.execute(
                "SELECT * FROM media_assets WHERE asset_id = ?", (asset_id,)
            ).fetchone()
            if row is None:
                raise MediaRegistryError(f"素材不存在：{asset_id}")
            payload = dict(MediaAssetRecord.from_row(row).payload or {})
            payload.update(patch)
            self.conn.execute(
                "UPDATE media_assets SET payload_json = ?, updated_at = ? "
                "WHERE asset_id = ?",
                (_encode_registry_payload(payload), ts, asset_id),
            )
            self.conn.execute("COMMIT")
        except BaseException:
            if self.conn.in_transaction:
                self.conn.execute("ROLLBACK")
            raise
        updated = self.get(asset_id)
        if updated is None:  # pragma: no cover
            raise MediaRegistryError(f"写入后读不回：{asset_id}")
        return updated

    # ------------------------------------------------------------ 查询

    def supersede_assets(
        self,
        old_ids: Sequence[str],
        *,
        by: str,
        reason: str,
        by_review_record: Optional[Dict[str, Any]] = None,
        review_config: Any = None,
        today: Any = None,
    ) -> List[str]:
        """D-059 第 2 项：在**同一个** ``BEGIN IMMEDIATE`` 事务里把被替换的旧 AI 图标为 superseded。

        事务内先核对：替换它们的新图 ``by`` 存在、不是 superseded；每张旧图存在、与新图同一 trend_id、
        是 AI 配图（source_platform=ai_illustration 且 source_url 以 ai-illustration:// 开头）、不是新图本身。
        任一条不满足整批回滚、抛错（失败关闭）。已是 superseded 的跳过（幂等），返回本次实际改动的 id。
        只改 ``verification_status`` / ``verification_notes`` / ``failure_reason`` / ``payload_json``
        （加 ``superseded`` 键）/ ``updated_at``，不改 ``rights_status`` 与 12 个授权扩展列。

        D-060 第 4 项：同一事务内、写入前再校验新图 ``by``——必须是图片（media_type），并满足 D-059
        「已通过」（复用 ``supersede.check_asset_passed``：不是 superseded、可发布候选、结构化授权与
        license_checker 放行、文件哈希一致、``by_review_record`` 里视觉 VISION_OK 且文件哈希一致）。
        ``by_review_record`` 须是稿件当前内容哈希对应的审核记录；不给即视觉不通过。不满足整批回滚、抛错。
        """
        new_id = str(by or "").strip()
        reason = str(reason or "").strip()
        ids = [str(x or "").strip() for x in (old_ids or [])]
        if not new_id or not reason or not ids or any(not x for x in ids):
            raise MediaRegistryError("标记 superseded 必须给出旧图 id、新图 id 与原因")
        if new_id in ids:
            raise MediaRegistryError("新图不能替换自己")
        ts = self._now()
        changed: List[str] = []
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            new_row = self.conn.execute(
                "SELECT * FROM media_assets WHERE asset_id = ?", (new_id,)).fetchone()
            if new_row is None:
                raise MediaRegistryError(f"替换用的新图不存在：{new_id}")
            new_rec = MediaAssetRecord.from_row(new_row)
            if str(new_rec.verification_status or "").upper() == VERIFICATION_SUPERSEDED:
                raise MediaRegistryError(f"替换用的新图本身已被替换：{new_id}")
            from .supersede import _IMAGE_TYPES, check_asset_passed
            if str(new_rec.media_type or "").strip().lower() not in _IMAGE_TYPES:
                raise MediaRegistryError(f"替换用的新图不是图片（media_type={new_rec.media_type!r}）：{new_id}")
            passed = check_asset_passed(
                new_rec, review_record=by_review_record,
                license_columns=self.available_license_columns(),
                review_config=review_config, today=today)
            if not passed.get("passed"):
                failed = [k for k in ("superseded",) if passed.get(k)] + [
                    k for k in ("publish_candidate", "structured_license_ok", "license_checker_ok",
                                "hash_ok", "vision_ok") if not passed.get(k)]
                raise MediaRegistryError(
                    f"替换用的新图未达「已通过」（{', '.join(failed)}）：{new_id}，整批不标")
            for aid in ids:
                row = self.conn.execute(
                    "SELECT * FROM media_assets WHERE asset_id = ?", (aid,)).fetchone()
                if row is None:
                    raise MediaRegistryError(f"待标记的旧图不存在：{aid}")
                rec = MediaAssetRecord.from_row(row)
                if (rec.trend_id or "") != (new_rec.trend_id or ""):
                    raise MediaRegistryError(f"旧图 {aid} 与新图不在同一 trend_id 下")
                if not (rec.source_platform == "ai_illustration"
                        and str(rec.source_url or "").startswith("ai-illustration://")):
                    raise MediaRegistryError(f"{aid} 不是 AI 配图，不得标为 superseded")
                if str(rec.verification_status or "").upper() == VERIFICATION_SUPERSEDED:
                    continue
                payload = dict(rec.payload or {})
                payload["superseded"] = {"by": new_id, "at": ts, "reason": reason,
                                         "previous_verification_status": rec.verification_status}
                self.conn.execute(
                    "UPDATE media_assets SET verification_status = ?, verification_notes = ?, "
                    "failure_reason = ?, payload_json = ?, updated_at = ? WHERE asset_id = ?",
                    (VERIFICATION_SUPERSEDED, f"superseded_by={new_id}", reason,
                     _encode_registry_payload(payload), ts, aid))
                changed.append(aid)
            self.conn.execute("COMMIT")
        except BaseException:
            if self.conn.in_transaction:
                self.conn.execute("ROLLBACK")
            raise
        for aid in changed:
            rec = self.get(aid)
            if rec is None or rec.publish_candidate or rec.verification_status != VERIFICATION_SUPERSEDED:
                raise MediaRegistryError(f"标记 superseded 后核对失败：{aid}，失败关闭")
        return changed

    def disqualify_verification(
        self,
        asset_id: str,
        *,
        reason: str,
        notes: str = "",
        status: str = VERIFICATION_DISQUALIFIED,
    ) -> "MediaAssetRecord":
        """取消核验资格，使 ``publish_candidate`` 为 False。

        **只改** ``verification_status`` / ``verification_notes`` /
        ``failure_reason`` / ``updated_at``，绝不改 ``rights_status``
        与 12 个授权扩展列。写入的状态必须不在 ``{VERIFIED, DEFERRED}``
        内，否则后续 ``readiness()`` 仍会把它收为候选。
        """
        aid = str(asset_id or "").strip()
        if not aid:
            raise MediaRegistryError("取消核验资格必须提供 asset_id")
        reason = str(reason or "").strip()
        if not reason:
            raise MediaRegistryError("取消核验资格必须写明原因")
        status = str(status or VERIFICATION_DISQUALIFIED).strip() or VERIFICATION_DISQUALIFIED
        if status in ("VERIFIED", "DEFERRED"):
            raise MediaRegistryError(
                "取消核验不得写入仍可发布的核验状态（VERIFIED/DEFERRED）")
        note = str(notes or "").strip() or reason
        ts = self._now()

        self.conn.execute("BEGIN IMMEDIATE")
        try:
            row = self.conn.execute(
                "SELECT * FROM media_assets WHERE asset_id = ?", (aid,)
            ).fetchone()
            if row is None:
                raise MediaRegistryError(f"素材不存在：{aid}")
            current = MediaAssetRecord.from_row(row)
            rights_before = current.rights_status
            self.conn.execute(
                "UPDATE media_assets SET verification_status = ?, "
                "verification_notes = ?, failure_reason = ?, updated_at = ? "
                "WHERE asset_id = ?",
                (status, note, reason, ts, aid),
            )
            self.conn.execute("COMMIT")
        except BaseException:
            if self.conn.in_transaction:
                self.conn.execute("ROLLBACK")
            raise

        updated = self.get(aid)
        if updated is None:
            raise MediaRegistryError(f"取消核验后读不回：{aid}")
        if updated.rights_status != rights_before:
            raise MediaRegistryError(
                "取消核验资格不得改动授权标记（rights_status）")
        if updated.publish_candidate:
            raise MediaRegistryError(
                "取消核验资格后记录仍是发布候选，失败关闭")
        if updated.verification_status in ("VERIFIED", "DEFERRED"):
            raise MediaRegistryError(
                "取消核验资格后核验状态仍可发布，失败关闭")
        return updated

    def find_existing(
        self,
        *,
        source_url: str,
        media_type: str,
        trend_id: Optional[str] = None,
        sha256: Optional[str] = None,
    ) -> Optional[MediaAssetRecord]:
        if sha256:
            row = self.conn.execute(
                "SELECT * FROM media_assets WHERE sha256 = ?", (sha256,)
            ).fetchone()
            if row:
                return MediaAssetRecord.from_row(row)
        row = self.conn.execute(
            """SELECT * FROM media_assets
               WHERE source_url = ? AND IFNULL(trend_id,'') = IFNULL(?,'') AND media_type = ?
               LIMIT 1""",
            (source_url, trend_id, media_type),
        ).fetchone()
        return MediaAssetRecord.from_row(row) if row else None

    def get(self, asset_id: str) -> Optional[MediaAssetRecord]:
        row = self.conn.execute(
            "SELECT * FROM media_assets WHERE asset_id = ?", (asset_id,)
        ).fetchone()
        return MediaAssetRecord.from_row(row) if row else None

    def list_by_trend(self, trend_id: str) -> List[MediaAssetRecord]:
        rows = self.conn.execute(
            "SELECT * FROM media_assets WHERE trend_id = ? ORDER BY created_at ASC",
            (trend_id,),
        ).fetchall()
        return [MediaAssetRecord.from_row(r) for r in rows]

    def list_all(
        self, *, media_type: Optional[str] = None, rights_status: Optional[str] = None,
        limit: int = 200,
    ) -> List[MediaAssetRecord]:
        where, params = [], []
        if media_type:
            where.append("media_type = ?")
            params.append(media_type)
        if rights_status:
            where.append("rights_status = ?")
            params.append(rights_status)
        sql = "SELECT * FROM media_assets"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY created_at ASC, rowid ASC LIMIT ?"
        params.append(int(limit))
        return [MediaAssetRecord.from_row(r) for r in self.conn.execute(sql, params).fetchall()]

    def list_created_on(self, day: str, *, limit: int = 1000) -> List[MediaAssetRecord]:
        """列出某一天（``YYYY-MM-DD``，按 ``created_at`` 前缀）登记的素材。"""
        rows = self.conn.execute(
            "SELECT * FROM media_assets WHERE substr(created_at, 1, 10) = ? "
            "ORDER BY created_at ASC, rowid ASC LIMIT ?",
            (str(day), int(limit)),
        ).fetchall()
        return [MediaAssetRecord.from_row(r) for r in rows]

    def count_created_on(self, day: str) -> int:
        row = self.conn.execute(
            "SELECT COUNT(*) c FROM media_assets WHERE substr(created_at, 1, 10) = ?",
            (str(day),),
        ).fetchone()
        return int(row["c"]) if row else 0

    def count_rights_blocked(self) -> int:
        """全库仍处于「授权不放行」状态的素材份数。

        这是**存量**告警指标（不限当日），与「当日登记且被拦」的
        ``count_created_on`` 口径分开统计，两者不能互相替代。
        """
        allowed = sorted(RIGHTS_ALLOWED)
        placeholders = ",".join("?" for _ in allowed)
        row = self.conn.execute(
            f"SELECT COUNT(*) c FROM media_assets "
            f"WHERE lower(coalesce(rights_status,'')) NOT IN ({placeholders})",
            tuple(allowed),
        ).fetchone()
        return int(row["c"]) if row else 0

    def stats(self) -> Dict[str, Any]:
        by_rights = {r["rights_status"]: r["c"] for r in self.conn.execute(
            "SELECT rights_status, COUNT(*) c FROM media_assets GROUP BY rights_status"
        ).fetchall()}
        by_type = {r["media_type"]: r["c"] for r in self.conn.execute(
            "SELECT media_type, COUNT(*) c FROM media_assets GROUP BY media_type"
        ).fetchall()}
        total = self.conn.execute("SELECT COUNT(*) c FROM media_assets").fetchone()["c"]
        candidates = self.conn.execute(
            """SELECT COUNT(*) c FROM media_assets
               WHERE rights_status IN ('owned','licensed','public_domain','cc0')
                 AND download_status = 'DOWNLOADED'
                 AND verification_status IN ('VERIFIED','DEFERRED')"""
        ).fetchone()["c"]
        return {
            "total": total,
            "by_rights_status": by_rights,
            "by_media_type": by_type,
            "publish_candidates": candidates,
            "db_path": str(self.db_path),
        }


__all__ = [
    "MediaRegistry", "MediaRegistryError", "RegistryPayloadError", "MediaAssetRecord",
    "NOT_ATTEMPTED", "DOWNLOADED", "FAILED", "SKIPPED_NO_RIGHTS", "LINK_ONLY",
    "RIGHTS_UNKNOWN", "RIGHTS_OWNED", "RIGHTS_LICENSED",
    "RIGHTS_PUBLIC_DOMAIN", "RIGHTS_CC0", "RIGHTS_ALLOWED", "ALL_RIGHTS",
    "VERIFICATION_DISQUALIFIED",
    "LICENSE_COLUMNS", "BASE_COLUMNS", "RESERVED_PAYLOAD_KEYS",
]
