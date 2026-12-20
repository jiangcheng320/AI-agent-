"""D-059b 第 3 项（负责人 01:53 授权）：media-supersede 在生产角色下 dry run 与 --apply 都直接拒绝，
且在打开任何数据库连接之前拒绝——不在生产库旁生成 -shm / -wal 文件。
全部离线：库与审核目录都在 tmp_path；生产路径用 monkeypatch 指到临时库。
"""
from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from ttauto import db_guard
from test_p5_d059_supersede import _cfg, _cli_world, _run, _sha, _status


def _wal_world(tmp_path):
    w, audit = _cli_world(tmp_path)
    c = sqlite3.connect(str(w.db))
    assert c.execute("PRAGMA journal_mode=WAL").fetchone()[0].lower() == "wal"
    c.close()
    db = Path(w.db)
    for suf in ("-wal", "-shm"):
        assert not Path(str(db) + suf).exists()
    return w, audit, db


def _forbid_connections(monkeypatch):
    calls = []
    real = sqlite3.connect

    def no_connect(*a, **k):
        calls.append(a[0] if a else k.get("database"))
        raise AssertionError("生产角色下不得打开任何 sqlite 连接")

    def no_open(*a, **k):
        calls.append(("open_readonly", a))
        raise AssertionError("生产角色下不得调用 db_guard.open_readonly")

    monkeypatch.setattr(sqlite3, "connect", no_connect)
    monkeypatch.setattr(db_guard, "open_readonly", no_open)
    return calls, real


@pytest.mark.parametrize("declared", ["", "production", "test"])
@pytest.mark.parametrize("mode", [[], ["--apply"]], ids=["dry_run", "apply"])
def test_production_role_refused_before_any_connection(tmp_path, monkeypatch, capsys, declared, mode):
    w, audit, db = _wal_world(tmp_path)
    before = _sha(db)
    monkeypatch.setattr(db_guard, "PRODUCTION_DB", db.resolve())
    monkeypatch.setenv("TTAUTO_DB_ROLE", declared)
    calls, real = _forbid_connections(monkeypatch)
    rc, data, err = _run(monkeypatch, capsys, _cfg(db, audit), w.tid, *mode)
    assert rc != 0 and data is None
    assert "数据库安全守卫拒绝执行" in err and "生产角色库" in err
    assert calls == []                                   # 没有打开任何连接
    for suf in ("-wal", "-shm", "-journal"):
        assert not Path(str(db) + suf).exists()          # 生产库旁没有生成 -wal / -shm
    monkeypatch.setattr(sqlite3, "connect", real)
    assert _sha(db) == before and _status(db, w.olds[0])[0] == "VERIFIED"


def test_production_dry_run_refused_even_without_task_ids(tmp_path, monkeypatch, capsys):
    w, audit, db = _wal_world(tmp_path)
    monkeypatch.setattr(db_guard, "PRODUCTION_DB", db.resolve())
    calls, _ = _forbid_connections(monkeypatch)
    monkeypatch.setattr("ttauto.cli.load_config", lambda *_a, **_k: _cfg(db, audit))
    import argparse
    from ttauto import cli
    # 解析器要求 task_id，这里直接调用：拒绝须先于「缺 task_id」检查与任何连接
    with pytest.raises(db_guard.DatabaseWriteRefused):
        cli.cmd_media_supersede(argparse.Namespace(config=None, apply=False, task_ids=[], json=True))
    assert calls == [] and not Path(str(db) + "-shm").exists() and not Path(str(db) + "-wal").exists()


def test_control_non_production_dry_run_does_open_readonly(tmp_path, monkeypatch, capsys):
    # 对照：非生产（测试角色）下 dry run 照常只读打开并出报告——证明上面的「未打开」探针有效
    w, audit, db = _wal_world(tmp_path)
    before = _sha(db)
    seen = []
    real_open = db_guard.open_readonly
    monkeypatch.setattr(db_guard, "open_readonly", lambda p: (seen.append(p), real_open(p))[1])
    rc, data, _ = _run(monkeypatch, capsys, _cfg(db, audit), w.tid)
    assert rc == 0 and data["apply"] is False and data["results"][0]["eligible"] is True
    assert len(seen) == 1 and _sha(db) == before
