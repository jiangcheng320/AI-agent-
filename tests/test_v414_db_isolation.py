"""V4.1.4 / P0-5：数据库隔离与写入守卫回归测试。

本文件只验证"能不能写"这一层，不碰任何业务逻辑。全部使用临时库；
唯一接触真实库的方式是**只读**打开，并在结尾断言真实库字节未变。

对应 V4.1.3.1 审计发现 D-01 ~ D-05：

* D-01 真实库零守卫：``_build_queue`` 直接开库，任何命令都能写。
* D-02 27 处 ``init_db()`` 无条件执行 ``CREATE TABLE`` / ``ALTER TABLE``。
* D-03 只读命令（status/report/export）顺带触发迁移。
* D-04 验证脚本靠正则改 YAML 切换库，0 命中静默失败 → 写进真实库。
* D-05 路径为空时 ``resolve_project_path`` 返回项目根 → 静默指向生产目录。
"""
from __future__ import annotations

import hashlib
import os
import sqlite3
from pathlib import Path

import pytest

from ttauto import db_guard
from ttauto.db_guard import (
    DatabasePathError,
    DatabaseWriteRefused,
    ENV_ALLOW_PRODUCTION,
    ENV_ALLOW_UNMARKED,
    ENV_ROLE,
    PRODUCTION_DB,
)
from ttauto.queue import COLLECTED, TaskQueue


# ----------------------------------------------------------------- 工具
def _sig(path: Path) -> str:
    if not path.is_file():
        return "MISSING"
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _make_task(queue: TaskQueue, title: str = "张三被查"):
    return queue.create_task(
        task_type="hotspot",
        dedup_key=f"k-{title}-{os.urandom(4).hex()}",
        title=title,
        status=COLLECTED,
    )


@pytest.fixture
def undeclared_env(monkeypatch):
    """回到"什么都没声明"的默认状态：既不声明 test，也不声明 production。"""
    monkeypatch.delenv(ENV_ROLE, raising=False)
    monkeypatch.delenv(ENV_ALLOW_PRODUCTION, raising=False)
    monkeypatch.delenv(ENV_ALLOW_UNMARKED, raising=False)
    monkeypatch.delenv(db_guard.ENV_DB_PATH, raising=False)


# ------------------------------------------------- D-05 路径解析不回退
def test_empty_path_raises_instead_of_falling_back_to_production(undeclared_env):
    """空路径必须报错。旧实现会返回项目根 → 静默指向 data/tasks.db。"""
    for bad in ("", "   ", None):
        with pytest.raises(DatabasePathError):
            db_guard.resolve_db_path(bad)


def test_relative_path_is_resolved_against_project_root():
    assert db_guard.resolve_db_path("data/tasks.db") == PRODUCTION_DB


@pytest.mark.parametrize("variant", [
    "data/../data/tasks.db",
    "./data/tasks.db",
    "data//tasks.db",
])
def test_path_normalization_collapses_dot_segments(variant):
    """``data/../data/tasks.db`` 这类写法必须被识别为生产库，否则换个写法就绕过去了。"""
    assert db_guard.resolve_db_path(variant) == PRODUCTION_DB
    assert db_guard.role_of(variant) == db_guard.ROLE_PRODUCTION


@pytest.mark.skipif(os.name != "nt", reason="Windows 大小写不敏感")
def test_path_normalization_is_case_insensitive_on_windows():
    assert db_guard.resolve_db_path("DATA/TASKS.DB") == PRODUCTION_DB
    assert db_guard.role_of("DATA/TASKS.DB") == db_guard.ROLE_PRODUCTION


# --------------------------------------------- 角色判定：生产优先于一切
def test_production_role_beats_declared_test_role(monkeypatch):
    """即使声明 TTAUTO_DB_ROLE=test，生产路径仍然是 production。

    否则"一个环境变量把真实库变成测试库"就成了新的绕过口子。
    """
    monkeypatch.setenv(ENV_ROLE, "test")
    assert db_guard.role_of(PRODUCTION_DB) == db_guard.ROLE_PRODUCTION
    ok, reason = db_guard.write_policy(PRODUCTION_DB)
    assert ok is False
    assert "真实库默认只读" in reason


def test_production_write_requires_explicit_production_declaration(monkeypatch):
    """写生产库必须由**外部环境**声明生产上下文，代码自己说了不算。"""
    monkeypatch.delenv(ENV_ROLE, raising=False)
    assert db_guard.write_policy(PRODUCTION_DB)[0] is False

    monkeypatch.setenv(ENV_ROLE, "production")
    assert db_guard.write_policy(PRODUCTION_DB)[0] is True


def test_unknown_role_refused_by_default(tmp_path, undeclared_env):
    p = tmp_path / "nobody.db"
    assert db_guard.role_of(p) == db_guard.ROLE_UNKNOWN
    ok, reason = db_guard.write_policy(p)
    assert ok is False
    assert "角色未知" in reason


def test_test_marker_file_grants_write(tmp_path, undeclared_env):
    p = tmp_path / "marked.db"
    assert db_guard.write_policy(p)[0] is False
    marker = db_guard.mark_as_test(p)
    assert marker.is_file()
    assert db_guard.role_of(p) == db_guard.ROLE_TEST
    assert db_guard.write_policy(p)[0] is True


def test_mark_as_test_refuses_production():
    with pytest.raises(DatabaseWriteRefused):
        db_guard.mark_as_test(PRODUCTION_DB)


def test_allow_unmarked_is_an_explicit_escape_hatch(tmp_path, monkeypatch):
    monkeypatch.delenv(ENV_ROLE, raising=False)
    monkeypatch.delenv(ENV_ALLOW_UNMARKED, raising=False)
    p = tmp_path / "fresh.db"
    assert db_guard.write_policy(p)[0] is False
    monkeypatch.setenv(ENV_ALLOW_UNMARKED, "1")
    assert db_guard.write_policy(p)[0] is True


# ----------------------------------------- D-01 生产库写入被双层拦住
def test_production_queue_is_read_only_and_refuses_insert(undeclared_env):
    before = _sig(PRODUCTION_DB)
    q = TaskQueue(PRODUCTION_DB)
    try:
        assert q.read_only is True
        assert q.write_allowed is False
        with pytest.raises(DatabaseWriteRefused):
            _make_task(q)
    finally:
        q.close()
    assert _sig(PRODUCTION_DB) == before


def test_explicit_read_only_false_cannot_unlock_production(undeclared_env):
    """``read_only=False`` 是"请求"，不是"授权"：只能往更严格的方向收。"""
    before = _sig(PRODUCTION_DB)
    q = TaskQueue(PRODUCTION_DB, read_only=False)
    try:
        assert q.read_only is True
        with pytest.raises(DatabaseWriteRefused):
            q.set_error("t-x", "nope")
    finally:
        q.close()
    assert _sig(PRODUCTION_DB) == before


def test_query_only_pragma_blocks_raw_sql_even_if_app_layer_missed(undeclared_env, isolated_production_schema):
    """SQLite 层的第二道闸：绕过 ``_tx`` 直接执行 INSERT 也写不进去。"""
    before = _sig(PRODUCTION_DB)
    q = TaskQueue(PRODUCTION_DB)
    try:
        with pytest.raises(sqlite3.OperationalError):
            q.conn.execute(
                "INSERT INTO tasks(task_id, task_type, dedup_key, status, payload_json,"
                " attempts, created_at, updated_at) VALUES('x','hotspot','x','COLLECTED',"
                "'{}',0,'t','t')")
    finally:
        q.close()
    assert _sig(PRODUCTION_DB) == before


# ------------------------------------- D-02 / D-03 结构已就绪 → 零 DDL
def test_init_db_on_production_performs_no_ddl(undeclared_env, isolated_production_schema):
    """生产库结构已完整时，``init_db()`` 必须是纯读取的 no-op。"""
    before = _sig(PRODUCTION_DB)
    q = TaskQueue(PRODUCTION_DB)
    try:
        assert q.init_db() is q          # 不抛错
    finally:
        q.close()
    assert _sig(PRODUCTION_DB) == before


def test_init_db_refuses_ddl_on_unknown_database(tmp_path, undeclared_env):
    """空库 + 角色未知 → 需要建表 → 必须被拒绝。"""
    p = tmp_path / "blank.db"
    sqlite3.connect(str(p)).close()      # 建一个空文件，避免落到"文件不存在"
    q = TaskQueue(p)
    try:
        with pytest.raises(DatabaseWriteRefused):
            q.init_db()
    finally:
        q.close()
    # 表确实没被建出来
    conn = db_guard.open_readonly(p)
    try:
        names = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
    finally:
        conn.close()
    assert names == set()


def test_init_db_creates_schema_on_test_database(tmp_path):
    """正向用例：测试库照常建表，说明守卫没有把正常开发流程一起卡死。"""
    q = TaskQueue(tmp_path / "ok.db")
    try:
        q.init_db()
        _make_task(q)
        assert q.stats()["total"] == 1
    finally:
        q.close()


def test_production_ddl_requires_the_migration_flag(monkeypatch):
    monkeypatch.delenv(ENV_ROLE, raising=False)
    monkeypatch.delenv(ENV_ALLOW_PRODUCTION, raising=False)
    with pytest.raises(DatabaseWriteRefused):
        db_guard.assert_ddl_allowed(PRODUCTION_DB)

    # 声明"我在生产上下文"还不够：结构变更要另一把钥匙
    monkeypatch.setenv(ENV_ROLE, "production")
    with pytest.raises(DatabaseWriteRefused):
        db_guard.assert_ddl_allowed(PRODUCTION_DB)

    monkeypatch.setenv(ENV_ALLOW_PRODUCTION, "1")
    assert db_guard.assert_ddl_allowed(PRODUCTION_DB).is_production is True


# ------------------------------------------- 素材表与队列共用同一判定
def test_media_registry_inherits_the_same_policy(tmp_path, monkeypatch, isolated_production_schema):
    from ttauto.media import MediaRegistry

    # ① 生产库：只读，直写被 SQLite 层挡住
    monkeypatch.delenv(ENV_ROLE, raising=False)
    reg = MediaRegistry(PRODUCTION_DB)
    try:
        assert reg.read_only is True
        with pytest.raises(sqlite3.OperationalError):
            reg.conn.execute(
                "INSERT INTO media_assets(asset_id, source_url, media_type, created_at,"
                " updated_at) VALUES('a','u','image','t','t')")
    finally:
        reg.close()

    # ② 测试库：照常可写（守卫没有把正常开发流程一起卡死）
    monkeypatch.setenv(ENV_ROLE, "test")
    ok = MediaRegistry(tmp_path / "media.db")
    try:
        ok.init_db()
        assert ok.read_only is False
    finally:
        ok.close()


# --------------------------------------------------- CLI 显式路径覆盖
def test_cli_db_flag_overrides_config_path(tmp_path, monkeypatch):
    """``--db`` 是显式参数，替代"正则改 YAML"这种静默做法。"""
    from ttauto import cli

    target = tmp_path / "from_cli.db"
    monkeypatch.delenv(db_guard.ENV_DB_PATH, raising=False)
    assert cli.main(["--db", str(target), "status"]) in (0, 1)
    assert target.is_file(), "--db 指向的库应当被创建"
    assert db_guard.ENV_DB_PATH not in os.environ


def test_cli_db_override_restored_after_error(tmp_path, monkeypatch):
    from ttauto import cli
    previous = str(tmp_path / "previous.db")
    target = str(tmp_path / "override.db")
    monkeypatch.setenv(db_guard.ENV_DB_PATH, previous)

    def fail(args):
        assert os.environ[db_guard.ENV_DB_PATH] == target
        raise RuntimeError("fixture error")

    monkeypatch.setattr(cli, "cmd_status", fail)
    with pytest.raises(RuntimeError, match="fixture error"):
        cli.main(["--db", target, "status"])
    assert os.environ[db_guard.ENV_DB_PATH] == previous


def test_cli_extract_db_arg_handles_prefix_and_equals():
    from ttauto.cli import _extract_db_arg

    assert _extract_db_arg(["--db", "a.db", "status"]) == "a.db"
    assert _extract_db_arg(["--db=a.db", "status"]) == "a.db"
    assert _extract_db_arg(["status"]) is None


# ------------------------------------------------------- 指纹工具
def test_fingerprint_matches_baseline_table_set(undeclared_env, isolated_production_schema):
    """指纹只读采集，且不改变文件内容。"""
    before = _sig(PRODUCTION_DB)
    fp = db_guard.fingerprint(PRODUCTION_DB)
    assert _sig(PRODUCTION_DB) == before
    assert {"tasks", "topic_reviews", "official_notices", "official_evidence"} <= set(fp)
    for table, info in fp.items():
        assert info["rows"] >= 0
        assert info["columns"], f"{table} 没有列？"
