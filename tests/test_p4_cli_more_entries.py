"""P4：官方 CLI 其余入口的失败即拒绝锁死测试（云电脑第 3 步）。

覆盖 channels --write-report、export、official list / news list、official evidence、
check --network、init、asset-import、report、digest --push。

沿用已采信做法：只把已有 dry_run / enabled 守门前移，并在任何写库、写文件、联网、
推送之前调用已有 db_guard.assert_write_allowed（经 cli._assert_queue_write_allowed）。
不用 scheduler.enabled / collect_enabled 关这些入口；不放宽任何既有守门或断言。
只读命令（official list / news list / official evidence / report --latest /
不带 --write-report 的 channels）本就只走只读连接、不写文件、不联网，不强加守门，
这里锁死它们在未授权库上仍然零写入。

离线夹具：只用临时目录，monkeypatch 生产库判定与目录常量；不联网、不登录、
不读凭证；不对任何真实库设 TTAUTO_DB_ALLOW_PRODUCTION。
"""
from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from ttauto.cli import EXIT_ERROR, EXIT_OK, main

CFG = """
app:
  mode: dry_run
  timezone: Asia/Shanghai
  log_level: INFO
collector:
  timeout_seconds: 5
  max_retries: 1
  backoff_base_seconds: 0.0
database:
  path: "{db}"
  busy_timeout_ms: 3000
  journal_mode: WAL
media:
  dir: "{media}"
  download_enabled: false
  default_license: unknown
publisher:
  enabled: false
notify:
  enabled: {notify_enabled}
  webhook_url: "{webhook}"
"""


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _files(root: Path):
    return sorted(str(p.relative_to(root)) for p in root.rglob("*") if p.is_file())


def _cfg(root: Path, db: Path, *, notify_enabled=False, webhook="") -> str:
    p = root / "config.yaml"
    p.write_text(CFG.format(db=db.as_posix(), media=(root / "media").as_posix(),
                            notify_enabled=str(notify_enabled).lower(),
                            webhook=webhook), encoding="utf-8")
    return str(p)


class _Tree:
    def __init__(self, root, db, cfg, reports, spies):
        self.root, self.db, self.cfg, self.reports, self.spies = root, db, cfg, reports, spies


def _patch_dirs(monkeypatch, root: Path) -> Path:
    """cli 的目录常量全部指到临时树里尚不存在的位置，便于断言"没有建目录"。"""
    import ttauto.cli as cli_mod
    import ttauto.logging_setup as log_mod
    import ttauto.paths as paths_mod

    reports = root / "reports_never"
    for mod in (cli_mod, paths_mod):
        monkeypatch.setattr(mod, "DATA_DIR", root / "data_never", raising=False)
        monkeypatch.setattr(mod, "LOGS_DIR", root / "logs_never", raising=False)
        monkeypatch.setattr(mod, "MEDIA_DIR", root / "media_never", raising=False)
        monkeypatch.setattr(mod, "REPORTS_DIR", reports, raising=False)
    monkeypatch.setattr(log_mod, "LOGS_DIR", root / "logs_never")
    return reports


def _install_spies(monkeypatch):
    calls = {"network": 0, "push": 0, "MediaRegistry": 0, "build_digest": 0}

    import requests

    import ttauto.collector.http as http_mod
    import ttauto.collector.service as collector_mod
    import ttauto.media as media_mod
    import ttauto.notify as notify_mod

    def net(*a, **k):
        calls["network"] += 1
        raise AssertionError("network must not be touched")

    def build_adapters(self, *a, **k):
        calls["network"] += 1
        return []

    real_registry = media_mod.MediaRegistry

    def registry(*a, **k):
        calls["MediaRegistry"] += 1
        return real_registry(*a, **k)

    def push(*a, **k):
        calls["push"] += 1
        return {"ok": True, "skipped": False, "reason": "spy"}

    real_build_digest = notify_mod.build_digest

    def build_digest(*a, **k):
        calls["build_digest"] += 1
        return real_build_digest(*a, **k)

    monkeypatch.setattr(requests, "get", net)
    monkeypatch.setattr(requests, "post", net)
    monkeypatch.setattr(http_mod.HttpClient, "get", net)
    monkeypatch.setattr(collector_mod.CollectorService, "build_adapters", build_adapters)
    monkeypatch.setattr(media_mod, "MediaRegistry", registry)
    monkeypatch.setattr(notify_mod, "push_webhook", push)
    monkeypatch.setattr(notify_mod, "build_digest", build_digest)
    return calls


def _make_schema_db(db: Path) -> None:
    """在会话 TTAUTO_DB_ROLE=test 下先建好结构（此时它还不是"生产库"）。"""
    from ttauto.media import MediaRegistry
    from ttauto.queue import TaskQueue

    db.parent.mkdir(parents=True, exist_ok=True)
    q = TaskQueue(db)
    q.init_db()
    q.close()
    r = MediaRegistry(db)
    r.init_db()
    r.close()


def _unauthorized(tmp_path, monkeypatch, *, with_db=True, db_rel="data/tasks.db", **cfg_kw):
    """临时树内 data/tasks.db 伪装成生产库，并撤掉测试会话的写库声明。"""
    root = tmp_path / "tree"
    root.mkdir()
    (root / "media").mkdir()
    db = root / db_rel
    if with_db:
        _make_schema_db(db)
    cfg = _cfg(root, db, **cfg_kw)

    import ttauto.db_guard as guard
    import ttauto.paths as paths_mod

    monkeypatch.setattr(paths_mod, "PROJECT_ROOT", root)
    monkeypatch.setattr(guard, "PROJECT_ROOT", root)
    monkeypatch.setattr(guard, "PRODUCTION_DB", db.resolve())
    for name in ("TTAUTO_DB_ROLE", "TTAUTO_DB_ALLOW_PRODUCTION",
                 "TTAUTO_DB_ALLOW_UNMARKED", "TTAUTO_DB_PATH"):
        monkeypatch.delenv(name, raising=False)
    reports = _patch_dirs(monkeypatch, root)
    return _Tree(root, db, cfg, reports, _install_spies(monkeypatch))


def _authorized(tmp_path, monkeypatch, **cfg_kw):
    """已授权测试库：不是树内 data/tasks.db，沿用会话 TTAUTO_DB_ROLE=test。"""
    root = tmp_path / "auth"
    root.mkdir()
    (root / "media").mkdir()
    db = root / "tasks.db"
    _make_schema_db(db)
    cfg = _cfg(root, db, **cfg_kw)
    reports = _patch_dirs(monkeypatch, root)
    return _Tree(root, db, cfg, reports, _install_spies(monkeypatch))


def _refused(tree, argv, capsys, *, what):
    before_files = _files(tree.root)
    before_db = _sha256(tree.db) if tree.db.exists() else None
    rc = main(argv + ["--config", tree.cfg])
    err = capsys.readouterr().err
    assert rc == EXIT_ERROR
    assert "数据库安全守卫拒绝执行" in err
    assert what in err
    assert _files(tree.root) == before_files
    if before_db is None:
        assert not tree.db.exists()
    else:
        assert _sha256(tree.db) == before_db
    assert not tree.reports.exists()
    assert tree.spies["network"] == 0
    assert tree.spies["push"] == 0


# ---------------------------------------------------------------- 写入口
def test_init_refused_before_any_dir_or_db(tmp_path, monkeypatch, capsys):
    t = _unauthorized(tmp_path, monkeypatch, with_db=False, db_rel="newdata/tasks.db")
    _refused(t, ["init"], capsys, what="初始化（init）")
    assert not (t.root / "newdata").exists()
    for d in ("data_never", "logs_never", "media_never"):
        assert not (t.root / d).exists()


def test_check_network_refused_before_dir_db_and_network(tmp_path, monkeypatch, capsys):
    t = _unauthorized(tmp_path, monkeypatch, with_db=False, db_rel="newdata/tasks.db")
    _refused(t, ["check", "--network"], capsys, what="联网探测（check --network）")
    assert not (t.root / "newdata").exists()


def test_check_network_authorized_still_probes(tmp_path, monkeypatch, capsys):
    t = _authorized(tmp_path, monkeypatch)
    main(["check", "--network", "--config", t.cfg])
    assert t.spies["network"] == 1


def test_asset_import_refused_before_registry(tmp_path, monkeypatch, capsys):
    t = _unauthorized(tmp_path, monkeypatch)
    _refused(t, ["asset-import", "--source-url", "https://example.invalid/a.jpg",
                 "--media-type", "image"], capsys, what="素材登记（asset-import）")
    assert t.spies["MediaRegistry"] == 0


def test_report_refused_before_writing_status_files(tmp_path, monkeypatch, capsys):
    t = _unauthorized(tmp_path, monkeypatch)
    _refused(t, ["report"], capsys, what="写状态报告（report）")


def test_export_refused_before_creating_out_dir(tmp_path, monkeypatch, capsys):
    t = _unauthorized(tmp_path, monkeypatch)
    out = t.root / "drafts_out"
    _refused(t, ["export", "--out", str(out)], capsys, what="导出草稿（export）")
    assert not out.exists()


def test_channels_write_report_refused(tmp_path, monkeypatch, capsys):
    t = _unauthorized(tmp_path, monkeypatch)
    _refused(t, ["channels", "--write-report"], capsys,
             what="写通道核验报告（channels --write-report）")


def test_channels_write_report_authorized_still_writes(tmp_path, monkeypatch, capsys):
    t = _authorized(tmp_path, monkeypatch)
    assert main(["channels", "--write-report", "--config", t.cfg]) == EXIT_OK
    assert (t.reports / "PUBLISH_CHANNELS.md").is_file()


# ---------------------------------------------------------------- digest --push
def test_digest_push_refused_when_notify_disabled_before_anything(tmp_path, monkeypatch, capsys):
    # 即使是已授权测试库，notify.enabled=false 也在生成摘要/写文件/推送之前拒绝
    t = _authorized(tmp_path, monkeypatch, notify_enabled=False)
    before = _files(t.root)
    rc = main(["digest", "--push", "--config", t.cfg])
    err = capsys.readouterr().err
    assert rc == EXIT_ERROR
    assert "notify.enabled=false" in err
    assert t.spies["build_digest"] == 0
    assert t.spies["push"] == 0
    assert _files(t.root) == before
    assert not t.reports.exists()


def test_digest_push_json_also_refused_when_notify_disabled(tmp_path, monkeypatch, capsys):
    t = _authorized(tmp_path, monkeypatch, notify_enabled=False)
    assert main(["digest", "--push", "--json", "--config", t.cfg]) == EXIT_ERROR
    assert t.spies["push"] == 0


def test_digest_push_refused_on_unauthorized_db_even_if_notify_enabled(
        tmp_path, monkeypatch, capsys):
    t = _unauthorized(tmp_path, monkeypatch, notify_enabled=True,
                      webhook="https://example.invalid/hook")
    _refused(t, ["digest", "--push"], capsys, what="推送摘要（digest --push）")
    assert t.spies["build_digest"] == 0


def test_digest_push_authorized_and_enabled_still_pushes(tmp_path, monkeypatch, capsys):
    t = _authorized(tmp_path, monkeypatch, notify_enabled=True,
                    webhook="https://example.invalid/hook")
    assert main(["digest", "--push", "--config", t.cfg]) == EXIT_OK
    assert t.spies["push"] == 1


# ---------------------------------------------------------------- 只读入口：不强加守门，但锁死零写入
@pytest.mark.parametrize("argv", [
    ["official", "list"],
    ["official", "evidence"],
    ["news", "list"],
    ["channels"],
])
def test_read_only_entries_run_on_unauthorized_db_without_writes(tmp_path, monkeypatch, capsys, argv):
    t = _unauthorized(tmp_path, monkeypatch)
    before_db = _sha256(t.db)
    rc = main(argv + ["--config", t.cfg])
    assert rc == EXIT_OK
    assert _sha256(t.db) == before_db
    assert not t.reports.exists()
    assert t.spies["network"] == 0
    assert t.spies["push"] == 0


def test_report_latest_is_read_only_on_unauthorized_db(tmp_path, monkeypatch, capsys):
    t = _unauthorized(tmp_path, monkeypatch)
    latest = tmp_path / "latest.md"
    latest.write_text("# 最近报告\n", encoding="utf-8")
    import ttauto.reports as reports_mod

    monkeypatch.setattr(reports_mod, "latest_report", lambda *a, **k: latest)
    before_db = _sha256(t.db)
    assert main(["report", "--latest", "--config", t.cfg]) == EXIT_OK
    assert "最近报告" in capsys.readouterr().out
    assert _sha256(t.db) == before_db
    assert not t.reports.exists()
