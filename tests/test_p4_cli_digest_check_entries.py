"""P4：digest（不带 --push）写文件与普通 check 建目录的失败即拒绝锁死测试。

沿用已采信做法（见 test_p4_cli_more_entries.py）：
* digest --out（默认 DIGEST.md）写 reports/<out> 之前先过 db_guard；
  纯 stdout 只读用法 ``--out ""`` 保留，锁死零写入。
* 普通 check（不带 --network）库目录缺失时：未获写入授权只报告 BLOCKED、不创建目录；
  已授权（同一 write_policy 口径）照旧建目录。目录已存在时行为不变。

离线夹具：只用临时目录；不联网、不登录、不读凭证；不对真实库设 TTAUTO_DB_ALLOW_PRODUCTION。
"""
from __future__ import annotations

import hashlib
from pathlib import Path

from ttauto.cli import EXIT_ERROR, EXIT_OK, main
from test_p4_cli_more_entries import (  # noqa: E402  同目录夹具复用
    _authorized,
    _files,
    _refused,
    _unauthorized,
)


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _add_scheduler_state(db: Path) -> None:
    """在会话 TTAUTO_DB_ROLE=test 下先建好 scheduler_state（此时还不是"生产库"）。"""
    from ttauto.queue import TaskQueue
    from ttauto.scheduler import SchedulerState

    q = TaskQueue(db)
    q.init_db()
    SchedulerState(q).init_db()
    q.close()


# ---------------------------------------------------------------- digest --out
def test_digest_default_out_refused_on_unauthorized_db(tmp_path, monkeypatch, capsys):
    t = _unauthorized(tmp_path, monkeypatch)
    _refused(t, ["digest"], capsys, what="写摘要文件（digest --out）")
    assert t.spies["build_digest"] == 0
    assert t.spies["MediaRegistry"] == 0


def test_digest_explicit_out_refused_on_unauthorized_db(tmp_path, monkeypatch, capsys):
    t = _unauthorized(tmp_path, monkeypatch)
    _refused(t, ["digest", "--out", "X.md", "--markdown"], capsys,
             what="写摘要文件（digest --out）")
    assert t.spies["build_digest"] == 0


def test_digest_stdout_only_is_read_only_on_unauthorized_db(tmp_path, monkeypatch, capsys):
    # 先在授权状态下于树外建好全部结构，再按字节拷入伪装成生产库的位置
    from test_p4_cli_more_entries import _make_schema_db

    pre = tmp_path / "pre" / "tasks.db"
    _make_schema_db(pre)
    _add_scheduler_state(pre)
    t = _unauthorized(tmp_path, monkeypatch, with_db=False)
    db = t.db
    db.parent.mkdir(parents=True)
    db.write_bytes(pre.read_bytes())
    before_db = _sha256(db)
    before = _files(t.root)
    rc = main(["digest", "--out", "", "--config", t.cfg])
    assert rc == EXIT_OK
    assert capsys.readouterr().out.strip() != ""
    assert _sha256(db) == before_db
    assert not t.reports.exists()
    after = [f for f in _files(t.root) if not f.endswith(("-wal", "-shm"))]
    assert after == [f for f in before if not f.endswith(("-wal", "-shm"))]
    assert t.spies["push"] == 0
    assert t.spies["network"] == 0


def test_digest_default_out_authorized_still_writes(tmp_path, monkeypatch, capsys):
    t = _authorized(tmp_path, monkeypatch)
    assert main(["digest", "--config", t.cfg]) == EXIT_OK
    assert (t.reports / "DIGEST.md").is_file()
    assert t.spies["push"] == 0


# ---------------------------------------------------------------- 普通 check
def test_plain_check_does_not_create_missing_db_dir_when_unauthorized(tmp_path, monkeypatch, capsys):
    t = _unauthorized(tmp_path, monkeypatch, with_db=False, db_rel="newdata/tasks.db")
    rc = main(["check", "--config", t.cfg])
    out = capsys.readouterr().out
    assert rc == EXIT_ERROR
    assert "库目录不存在，未获写入授权，不创建" in out
    assert not (t.root / "newdata").exists()
    assert not t.db.exists()
    assert t.spies["network"] == 0


def test_plain_check_creates_missing_db_dir_when_authorized(tmp_path, monkeypatch, capsys):
    t = _authorized(tmp_path, monkeypatch)
    from test_p4_cli_more_entries import _cfg

    db = t.root / "newdata" / "tasks.db"
    cfg = _cfg(t.root, db)
    main(["check", "--config", cfg])
    assert (t.root / "newdata").is_dir()
    assert db.is_file()
    assert t.spies["network"] == 0


def test_plain_check_on_existing_unauthorized_db_writes_nothing(tmp_path, monkeypatch, capsys):
    t = _unauthorized(tmp_path, monkeypatch)
    before_db = _sha256(t.db)
    main(["check", "--config", t.cfg])
    assert "环境检查报告" in capsys.readouterr().out
    assert _sha256(t.db) == before_db
    assert not t.reports.exists()
    assert t.spies["network"] == 0
