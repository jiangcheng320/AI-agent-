"""数据库写入守卫（V4.1.4 / P0-5）。

## 为什么需要这个模块

V4.1.3 期间发生过一次真实事故：验证 CLI 的脚本用正则改写 ``config.yaml`` 的
``database.path``，但配置文件里是**无引号**写法，正则 0 命中、静默失败，
于是 ``official collect`` 直接跑在真实库上，写进了 5 条记录。

根因不是"忘了改配置"，而是三层静默：

1. 配置改写失败不报错（外部脚本）；
2. 加载配置后**不校验"这是不是生产库"**（``_build_queue`` 直接开库）；
3. 打开库就执行 DDL（``init_db`` 无条件 ``CREATE TABLE`` / ``ALTER TABLE``）。

本模块把第 2、3 层堵掉：**任何写操作之前，先明确解析路径、判定角色、按角色授权。**

## 角色判定（不猜）

| 角色 | 判定条件 | 允许 DDL / 数据写入 |
|---|---|---|
| ``production`` | 规范化后等于 ``<repo>/data/tasks.db`` | **默认拒绝**：写入需 ``TTAUTO_DB_ROLE=production``，迁移需 ``TTAUTO_DB_ALLOW_PRODUCTION=1`` |
| ``test`` | 环境变量 ``TTAUTO_DB_ROLE=test`` **或** 同目录存在 ``<dbname>.ttauto-test`` 标记文件 | 允许 |
| ``unknown`` | 以上都不满足 | **默认拒绝**（除非 ``TTAUTO_DB_ALLOW_UNMARKED=1``） |

关键设计取舍：

* **生产库判定优先于一切**。即使设了 ``TTAUTO_DB_ROLE=test``，只要路径规范化后是
  生产库，仍然判 ``production`` —— 否则一个环境变量就能把真实库变成"测试库"。
* **"真实库默认只读"** 落到写入授权上：往生产库写数据，必须由**外部环境**显式
  声明生产上下文（``TTAUTO_DB_ROLE=production``）。这不是代码自声明——命令行
  自己说"我是生产命令"不算数，只有运维侧设置的环境变量/服务启动脚本才算。
* **未知角色默认拒绝**，而不是默认允许。宁可让新部署多写一行标记文件，也不能
  让"我以为这是临时库"成为写入授权。
* **路径无法解析时直接抛错**，绝不回退到默认生产路径（旧实现里
  ``resolve_project_path`` 对空值会返回项目根下的相对路径，等于静默指向生产库）。
* **结构已就绪时完全不执行 DDL**（见 :func:`missing_schema` 与
  ``TaskQueue.init_db``）。这样"只读命令顺带建表"这条老路径彻底消失：生产库
  上跑 ``status`` / ``report`` 只发 SELECT，不会触发任何迁移。
* 规范化 = ``Path.resolve()`` + Windows 大小写归一。这样 ``data/../data/tasks.db``、
  ``DATA/TASKS.DB``、软链接都指向同一个判定结果。
"""
from __future__ import annotations

import os
import pathlib
import sqlite3
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from .paths import PROJECT_ROOT

# --------------------------------------------------------------------- 常量
#: 生产库（唯一真身）。任何判定都以它为准。
PRODUCTION_DB: pathlib.Path = (PROJECT_ROOT / "data" / "tasks.db").resolve()

ROLE_PRODUCTION = "production"
ROLE_TEST = "test"
ROLE_UNKNOWN = "unknown"

#: 声明"当前进程在处理测试库"（或显式声明"我在生产上下文"）。
#: **只对非生产路径生效的 ``test``；生产路径必须显式写 ``production`` 才可写。**
ENV_ROLE = "TTAUTO_DB_ROLE"
#: 显式允许对生产库执行**结构变更**（迁移）。正常流程永远不该设置它。
ENV_ALLOW_PRODUCTION = "TTAUTO_DB_ALLOW_PRODUCTION"
#: 显式允许写角色未知的库（新部署初始化时用一次）。
ENV_ALLOW_UNMARKED = "TTAUTO_DB_ALLOW_UNMARKED"
#: 数据库路径覆盖（对应 CLI ``--db``）。**不走正则改 YAML**。
ENV_DB_PATH = "TTAUTO_DB_PATH"

#: 测试库标记文件名后缀：``tasks.db`` → ``tasks.db.ttauto-test``
TEST_MARKER_SUFFIX = ".ttauto-test"


class DatabasePathError(Exception):
    """数据库路径无法可靠解析 —— 一律拒绝继续，不回退默认路径。"""


class DatabaseWriteRefused(Exception):
    """按角色判定不允许写入（生产库 / 未知角色 / 只读连接）。"""


# --------------------------------------------------------------------- 路径
def _cmp_key(path: pathlib.Path) -> str:
    """路径比较键：绝对化 + 解析软链接 + Windows 大小写归一。"""
    return os.path.normcase(str(path.resolve()))


def _same_resolved(a: pathlib.Path, b: pathlib.Path) -> bool:
    """Compare canonical paths and file identity, including hardlinks."""
    if _cmp_key(a) == _cmp_key(b):
        return True
    try:
        return a.samefile(b)
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise DatabasePathError("无法确认数据库文件身份") from exc


def resolve_db_path(value: Any) -> pathlib.Path:
    """把配置里的路径解析成绝对路径。

    空值、非字符串、解析异常一律抛 :class:`DatabasePathError`，
    **不会**回退到 ``data/tasks.db``。
    """
    raw = str(value or "").strip()
    if not raw:
        raise DatabasePathError(
            "数据库路径为空：拒绝继续（不接受“读不到配置就用默认生产库”的回退）")
    try:
        p = pathlib.Path(raw)
        if not p.is_absolute():
            p = PROJECT_ROOT / p
        return p.resolve()
    except (OSError, RuntimeError, ValueError) as exc:  # 软链接环、非法字符等
        raise DatabasePathError(f"数据库路径无法解析：{raw!r}（{exc}）") from exc


def marker_path(db_path: pathlib.Path) -> pathlib.Path:
    """测试库标记文件路径（与库同目录、同名前缀）。"""
    p = pathlib.Path(db_path)
    return p.with_name(p.name + TEST_MARKER_SUFFIX)


def mark_as_test(db_path: pathlib.Path) -> pathlib.Path:
    """给一个库打上"测试库"标记（创建标记文件）。

    只应在建临时库时调用；对生产库调用会抛错。
    """
    p = pathlib.Path(db_path).resolve()
    try:
        is_production = _same_resolved(p, PRODUCTION_DB)
    except DatabasePathError as exc:
        raise DatabaseWriteRefused("数据库身份未知，拒绝测试标记") from exc
    if is_production:
        raise DatabaseWriteRefused("拒绝对生产库打测试标记")
    m = marker_path(p)
    m.parent.mkdir(parents=True, exist_ok=True)
    try:
        with m.open("x", encoding="utf-8") as stream:
            stream.write("ttauto test database marker\n")
    except FileExistsError:
        # Never truncate an existing marker, which could be a link to a database.
        if m.is_symlink() or not m.is_file() or m.stat().st_nlink != 1:
            raise DatabaseWriteRefused("拒绝链接或非普通测试标记")
    return m


def role_of(db_path: Any) -> str:
    """判定数据库角色。判定顺序：生产 → 测试 → 未知。"""
    try:
        p = resolve_db_path(db_path)
    except DatabasePathError:
        return ROLE_UNKNOWN

    # ① 生产库优先：环境变量无法把真实库"变成"测试库
    if _same_resolved(p, PRODUCTION_DB):
        return ROLE_PRODUCTION

    # ② 进程级声明（只在非生产路径上生效）
    if str(os.environ.get(ENV_ROLE, "")).strip().lower() == ROLE_TEST:
        return ROLE_TEST

    # ③ 文件级标记
    if marker_path(p).is_file():
        return ROLE_TEST

    return ROLE_UNKNOWN


def _declared_role() -> str:
    return str(os.environ.get(ENV_ROLE, "")).strip().lower()


def is_read_only_role(role: str) -> bool:
    """非测试角色一律以只读连接打开（SQLite 层再加一道 ``query_only``）。"""
    return role != ROLE_TEST


def write_policy(db_path: Any) -> Tuple[bool, str]:
    """返回 ``(是否允许写数据, 原因)``。**不抛错**，供连接层决定 ``query_only``。

    这是唯一的数据写入判定口径，``assert_write_allowed`` 与
    ``TaskQueue._open_conn`` 都走它，避免"连接可写但事务被拒"或反之的不一致。
    """
    try:
        ident = identity(db_path)
    except DatabasePathError:
        return False, "数据库文件身份无法确认，拒绝写入"

    if ident.role == ROLE_PRODUCTION:
        if _cmp_key(ident.path) != _cmp_key(PRODUCTION_DB):
            return False, "拒绝通过生产库硬链接写入；请使用规范路径"
        if _declared_role() == ROLE_PRODUCTION or _env_flag(ENV_ALLOW_PRODUCTION):
            return True, f"生产库写入已由外部环境显式声明：{ident.path}"
        return False, (
            f"真实库默认只读：{ident.path}；"
            f"确需在生产库写入，请由运维侧设置 {ENV_ROLE}=production")

    if ident.role == ROLE_TEST:
        return True, f"测试库允许写入：{ident.path}"

    if _env_flag(ENV_ALLOW_UNMARKED):
        return True, f"角色未知但已显式放行：{ident.path}"

    return False, (
        f"数据库角色未知，默认拒绝写入：{ident.path}；"
        f"测试库请设置 {ENV_ROLE}=test 或创建标记文件 "
        f"{marker_path(ident.path).name}")


@dataclass(frozen=True)
class DbIdentity:
    """一次判定结果（供日志、报告、断言使用）。"""

    path: pathlib.Path
    role: str
    read_only: bool
    is_production: bool

    def to_dict(self) -> Dict[str, Any]:
        return {
            "path": str(self.path),
            "role": self.role,
            "read_only": self.read_only,
            "is_production": self.is_production,
        }


def identity(db_path: Any) -> DbIdentity:
    try:
        p = resolve_db_path(db_path)
    except DatabasePathError:
        p = pathlib.Path(str(db_path or "")).absolute()
    role = role_of(p)
    return DbIdentity(path=p, role=role,
                      read_only=is_read_only_role(role),
                      is_production=role == ROLE_PRODUCTION)


# --------------------------------------------------------------------- 授权
def _env_flag(name: str) -> bool:
    return str(os.environ.get(name, "")).strip().lower() in {"1", "true", "yes", "on"}


def assert_ddl_allowed(db_path: Any) -> DbIdentity:
    """DDL（建表 / 加列 / 迁移）授权检查。

    生产库的 DDL **永远**需要 ``TTAUTO_DB_ALLOW_PRODUCTION=1``，与
    ``TTAUTO_DB_ROLE=production`` 分开：日常运行可以写数据，但结构变更必须是一次
    显式、单独授权、且先在备份副本上验证过的动作。
    """
    try:
        ident = identity(db_path)
    except DatabasePathError as exc:
        raise DatabaseWriteRefused("数据库文件身份无法确认，拒绝结构变更") from exc
    if ident.role == ROLE_PRODUCTION and _cmp_key(ident.path) != _cmp_key(PRODUCTION_DB):
        raise DatabaseWriteRefused("拒绝通过生产库硬链接执行结构变更")
    if ident.role == ROLE_PRODUCTION and not _env_flag(ENV_ALLOW_PRODUCTION):
        raise DatabaseWriteRefused(
            f"拒绝在生产库执行结构变更：{ident.path}。"
            f"迁移须显式授权：请先在备份副本上验证，再设置 {ENV_ALLOW_PRODUCTION}=1")
    if ident.role == ROLE_UNKNOWN and not _env_flag(ENV_ALLOW_UNMARKED):
        raise DatabaseWriteRefused(
            f"数据库角色未知，拒绝执行结构变更：{ident.path}。"
            f"测试库请设置 {ENV_ROLE}=test 或创建标记文件 "
            f"{marker_path(ident.path).name}")
    return ident


def assert_write_allowed(db_path: Any, *, what: str = "数据写入") -> DbIdentity:
    """数据写入（INSERT/UPDATE/DELETE）授权检查。"""
    ok, reason = write_policy(db_path)
    if not ok:
        raise DatabaseWriteRefused(f"拒绝{what}：{reason}")
    return identity(db_path)


# --------------------------------------------------------------- 结构完整性
def missing_schema(
    conn: sqlite3.Connection,
    required: Iterable[Tuple[str, Optional[Sequence[str]]]],
) -> List[str]:
    """探测缺失的表与列，返回缺失项清单（为空表示结构已就绪）。

    ``required`` 形如 ``[("tasks", None), ("topic_reviews", ["evidence_result"])]``：
    表名为第二项为 ``None`` 时只校验表存在，给了列清单则逐列校验。

    **本函数只发 SELECT / PRAGMA**，除非调用方显式在缺失时执行 DDL，否则整条
    路径不会产生任何写操作——这正是"只读命令不得触发迁移"的实现方式。
    """
    try:
        existing = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
    except sqlite3.Error:  # pragma: no cover - 连接异常交由上层处理
        return [f"table:{t}" for t, _ in required]

    out: List[str] = []
    for table, columns in required:
        if table not in existing:
            out.append(f"table:{table}")
            continue
        if not columns:
            continue
        try:
            have = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
        except sqlite3.Error:  # pragma: no cover
            out.append(f"table:{table}")
            continue
        out.extend(f"column:{table}.{c}" for c in columns if c not in have)
    return out


# --------------------------------------------------------------------- 便捷
def open_readonly(db_path: Any) -> sqlite3.Connection:
    """只读连接（``mode=ro``）。审计脚本统一用它。"""
    p = resolve_db_path(db_path)
    conn = sqlite3.connect(p.as_uri() + "?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def fingerprint(db_path: Any) -> Dict[str, Any]:
    """只读指纹：每表行数 + 主键集合 sha256 + 列清单。

    用于"操作前后是否被改过"的比对；不打开可写连接。
    """
    import hashlib

    conn = open_readonly(db_path)
    try:
        tables = [r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
        out: Dict[str, Any] = {}
        for t in tables:
            cols = [r["name"] for r in conn.execute(f"PRAGMA table_info({t})")]
            ids = sorted(str(r[0]) for r in conn.execute(f"SELECT {cols[0]} FROM {t}"))
            out[t] = {
                "rows": len(ids),
                "pk": hashlib.sha256("|".join(ids).encode()).hexdigest()[:16],
                "columns": cols,
            }
        return out
    finally:
        conn.close()


def same_file(a: Any, b: Any) -> bool:
    """两个路径是否指向同一个库（包括硬链接）；身份查询失败不得视为不同库。"""
    try:
        p, q = resolve_db_path(a), resolve_db_path(b)
    except DatabasePathError:
        return False
    return _same_resolved(p, q)


def describe() -> Dict[str, Any]:
    """当前环境的守卫配置摘要（写进报告/日志）。"""
    return {
        "production_db": str(PRODUCTION_DB),
        "env_role": os.environ.get(ENV_ROLE, ""),
        "env_db_path": os.environ.get(ENV_DB_PATH, ""),
        "allow_production": _env_flag(ENV_ALLOW_PRODUCTION),
        "allow_unmarked": _env_flag(ENV_ALLOW_UNMARKED),
        "test_marker_suffix": TEST_MARKER_SUFFIX,
    }


__all__ = [
    "PRODUCTION_DB", "ROLE_PRODUCTION", "ROLE_TEST", "ROLE_UNKNOWN",
    "ENV_ROLE", "ENV_ALLOW_PRODUCTION", "ENV_ALLOW_UNMARKED", "ENV_DB_PATH",
    "TEST_MARKER_SUFFIX",
    "DatabasePathError", "DatabaseWriteRefused", "DbIdentity",
    "resolve_db_path", "marker_path", "mark_as_test", "role_of",
    "is_read_only_role", "write_policy", "identity",
    "assert_ddl_allowed", "assert_write_allowed", "missing_schema",
    "open_readonly", "fingerprint", "same_file", "describe",
]
