"""P4：scheduler serve / run-once 在 enabled=false 时必须失败关闭，且无启动副作用。

离线夹具测试：只用临时配置与临时库，不改副本/生产 config.yaml，不写副本/生产 tasks.db，
不真正 spawn 脱离进程，不获取真实调度锁，不做 B-005 存活核验，不真实采集或发布。
已落地的 scheduler start 守门与既有断言由 test_p4_t21_scheduler_start / test_cli_scheduler 继续锁死，本文件不放宽。
"""
from __future__ import annotations

import hashlib
from pathlib import Path

from ttauto.cli import EXIT_ERROR, main

BASE_CFG = """
app:
  mode: dry_run
  timezone: Asia/Shanghai
  log_level: INFO
collector:
  timeout_seconds: 5
  max_retries: 1
  backoff_base_seconds: 0.0
  max_items_per_source: 100
database:
  path: "{db}"
  busy_timeout_ms: 3000
  journal_mode: WAL
queue:
  max_attempts: 3
limits:
  daily_target: 5
  article_target: 2
  micro_post_target: 2
  video_target: 1
media:
  dir: "{media}"
  download_enabled: false
  default_license: unknown
publisher:
  enabled: false
llm:
  enabled: false
{scheduler}
"""


def _write_config(tmp_path: Path, *, scheduler: str, db_path: Path | None = None) -> str:
    db = (db_path or (tmp_path / "tasks.db")).as_posix()
    media = (tmp_path / "media").as_posix()
    text = BASE_CFG.format(db=db, media=media, scheduler=scheduler)
    p = tmp_path / "config.yaml"
    p.write_text(text, encoding="utf-8")
    return str(p)


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _install_spies(monkeypatch):
    """钩住模型工厂/构造、Popen、serve、run_once、采集、建库与抢锁；被调用只记账，不执行真实副作用。"""
    calls = {
        "build_model_client": 0,
        "OpenAIChatClient.__init__": 0,
        "MockModelClient.__init__": 0,
        "_build_runner": 0,
        "Popen": 0,
        "Popen_detached": 0,
        "serve": 0,
        "SchedulerDaemon.__init__": 0,
        "DailyRunner.run_once": 0,
        "CollectorService.collect": 0,
        "SchedulerState.init_db": 0,
        "SchedulerState.acquire": 0,
        "TaskQueue.init_db": 0,
    }
    popen_kwargs = []

    import ttauto.cli as cli_mod
    import ttauto.collector.service as collector_mod
    import ttauto.scheduler.daemon as daemon_mod
    import ttauto.scheduler.runtime as runtime_mod
    import ttauto.writer.model_client as model_mod
    from ttauto.queue import TaskQueue

    real_build = model_mod.build_model_client
    real_openai_init = model_mod.OpenAIChatClient.__init__
    real_mock_init = model_mod.MockModelClient.__init__
    real_build_runner = cli_mod._build_runner
    real_popen = cli_mod.subprocess.Popen
    real_serve = daemon_mod.SchedulerDaemon.serve
    real_daemon_init = daemon_mod.SchedulerDaemon.__init__
    real_state_init = runtime_mod.SchedulerState.init_db
    real_acquire = runtime_mod.SchedulerState.acquire
    real_q_init = TaskQueue.init_db
    real_collect = collector_mod.CollectorService.collect

    def build_model_client(*args, **kwargs):
        calls["build_model_client"] += 1
        return real_build(*args, **kwargs)

    def openai_init(self, *args, **kwargs):
        calls["OpenAIChatClient.__init__"] += 1
        return real_openai_init(self, *args, **kwargs)

    def mock_init(self, *args, **kwargs):
        calls["MockModelClient.__init__"] += 1
        return real_mock_init(self, *args, **kwargs)

    def build_runner(*args, **kwargs):
        calls["_build_runner"] += 1
        return real_build_runner(*args, **kwargs)

    def popen(*args, **kwargs):
        calls["Popen"] += 1
        flags = int(kwargs.get("creationflags") or 0)
        detached = int(getattr(cli_mod.subprocess, "DETACHED_PROCESS", 0) or 0)
        if detached and (flags & detached):
            calls["Popen_detached"] += 1
        popen_kwargs.append({"args": args, "kwargs": dict(kwargs), "creationflags": flags})
        raise AssertionError("subprocess.Popen must not be called when scheduler.enabled=false")

    def serve(self, *args, **kwargs):
        calls["serve"] += 1
        raise AssertionError("SchedulerDaemon.serve() must not be called when scheduler.enabled=false")

    def daemon_init(self, *args, **kwargs):
        calls["SchedulerDaemon.__init__"] += 1
        raise AssertionError("SchedulerDaemon must not be constructed when scheduler.enabled=false")

    def state_init(self, *args, **kwargs):
        calls["SchedulerState.init_db"] += 1
        return real_state_init(self, *args, **kwargs)

    def acquire(self, *args, **kwargs):
        calls["SchedulerState.acquire"] += 1
        return real_acquire(self, *args, **kwargs)

    def q_init(self, *args, **kwargs):
        calls["TaskQueue.init_db"] += 1
        return real_q_init(self, *args, **kwargs)

    def collect(self, *args, **kwargs):
        calls["CollectorService.collect"] += 1
        raise AssertionError("CollectorService.collect must not be called when scheduler.enabled=false")

    monkeypatch.setattr(model_mod, "build_model_client", build_model_client)
    monkeypatch.setattr(model_mod.OpenAIChatClient, "__init__", openai_init)
    monkeypatch.setattr(model_mod.MockModelClient, "__init__", mock_init)
    monkeypatch.setattr(cli_mod, "_build_runner", build_runner)
    monkeypatch.setattr(cli_mod.subprocess, "Popen", popen)
    monkeypatch.setattr(daemon_mod.SchedulerDaemon, "serve", serve)
    monkeypatch.setattr(daemon_mod.SchedulerDaemon, "__init__", daemon_init)
    monkeypatch.setattr(runtime_mod.SchedulerState, "init_db", state_init)
    monkeypatch.setattr(runtime_mod.SchedulerState, "acquire", acquire)
    monkeypatch.setattr(TaskQueue, "init_db", q_init)
    monkeypatch.setattr(collector_mod.CollectorService, "collect", collect)

    import ttauto.scheduler.runner as runner_mod

    real_run_once = runner_mod.DailyRunner.run_once

    def run_once(self, *args, **kwargs):
        calls["DailyRunner.run_once"] += 1
        raise AssertionError("DailyRunner.run_once must not be called when scheduler.enabled=false")

    monkeypatch.setattr(runner_mod.DailyRunner, "run_once", run_once)

    return calls, popen_kwargs


def _assert_fail_closed(rc, err, calls, popen_kwargs, tmp_path: Path, db_path: Path,
                        *, phrase: str, before_hash=None, existed_before=False):
    assert rc == EXIT_ERROR
    assert "scheduler.enabled=false" in err
    assert phrase in err
    assert calls["build_model_client"] == 0
    assert calls["OpenAIChatClient.__init__"] == 0
    assert calls["MockModelClient.__init__"] == 0
    assert calls["_build_runner"] == 0
    assert calls["Popen"] == 0
    assert calls["Popen_detached"] == 0
    assert popen_kwargs == []
    assert calls["serve"] == 0
    assert calls["SchedulerDaemon.__init__"] == 0
    assert calls["DailyRunner.run_once"] == 0
    assert calls["CollectorService.collect"] == 0
    assert calls["SchedulerState.init_db"] == 0
    assert calls["SchedulerState.acquire"] == 0
    assert calls["TaskQueue.init_db"] == 0
    if existed_before:
        assert db_path.is_file()
        assert _sha256(db_path) == before_hash
    else:
        assert not db_path.exists()
    leftover = [
        p for p in tmp_path.rglob("*")
        if p.is_file()
        and p.name not in {"config.yaml"}
        and p.suffix not in {".yaml"}
        and p != db_path
        and "media" not in p.parts
    ]
    unexpected = [
        p for p in leftover
        if p != db_path and (
            "lock" in p.name.lower()
            or "scheduler" in p.name.lower()
            or p.suffix in {".db", ".db-wal", ".db-shm", ".json"}
        )
    ]
    assert unexpected == [], f"unexpected side-effect files: {unexpected}"


def test_serve_refuses_when_scheduler_section_omitted(tmp_path, capsys, monkeypatch):
    """配置省略 scheduler 段时默认 enabled=false，serve 必须拒绝且不碰库。"""
    db_path = tmp_path / "tasks.db"
    cfg = _write_config(tmp_path, scheduler="")
    calls, popen_kwargs = _install_spies(monkeypatch)
    rc = main(["scheduler", "serve", "--config", cfg])
    err = capsys.readouterr().err
    _assert_fail_closed(rc, err, calls, popen_kwargs, tmp_path, db_path,
                        phrase="拒绝启动调度循环", existed_before=False)


def test_serve_refuses_when_scheduler_disabled(tmp_path, capsys, monkeypatch):
    """显式 enabled=false 的 serve：拒绝，且既有 tasks.db 哈希不变，不得进入 serve()。"""
    db_path = tmp_path / "tasks.db"
    db_path.write_bytes(b"P4SE-PREEXISTING-DB-MARKER\n" * 8)
    before = _sha256(db_path)
    cfg = _write_config(
        tmp_path,
        scheduler="scheduler:\n  enabled: false\n  collect_enabled: false\n",
        db_path=db_path,
    )
    calls, popen_kwargs = _install_spies(monkeypatch)
    rc = main(["scheduler", "serve", "--config", cfg])
    err = capsys.readouterr().err
    _assert_fail_closed(rc, err, calls, popen_kwargs, tmp_path, db_path,
                        phrase="拒绝启动调度循环", before_hash=before, existed_before=True)


def test_run_once_refuses_when_scheduler_section_omitted(tmp_path, capsys, monkeypatch):
    """配置省略 scheduler 段时默认 enabled=false，run-once 必须拒绝且不碰库。"""
    db_path = tmp_path / "tasks.db"
    cfg = _write_config(tmp_path, scheduler="")
    calls, popen_kwargs = _install_spies(monkeypatch)
    rc = main(["scheduler", "run-once", "--config", cfg])
    err = capsys.readouterr().err
    _assert_fail_closed(rc, err, calls, popen_kwargs, tmp_path, db_path,
                        phrase="拒绝执行一次调度", existed_before=False)


def test_run_once_refuses_when_scheduler_disabled(tmp_path, capsys, monkeypatch):
    """显式 enabled=false 的 run-once（含 --collect）：拒绝，不采集，既有 tasks.db 哈希不变。"""
    db_path = tmp_path / "tasks.db"
    db_path.write_bytes(b"P4SE-PREEXISTING-DB-MARKER\n" * 8)
    before = _sha256(db_path)
    cfg = _write_config(
        tmp_path,
        scheduler="scheduler:\n  enabled: false\n  collect_enabled: false\n",
        db_path=db_path,
    )
    calls, popen_kwargs = _install_spies(monkeypatch)
    rc = main(["scheduler", "run-once", "--config", cfg, "--collect"])
    err = capsys.readouterr().err
    _assert_fail_closed(rc, err, calls, popen_kwargs, tmp_path, db_path,
                        phrase="拒绝执行一次调度", before_hash=before, existed_before=True)
