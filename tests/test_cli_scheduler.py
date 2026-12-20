"""阶段 3.5：scheduler CLI 子命令测试（离线，绝不触发真实发布 / 真实网络）。

覆盖：status / run-once / start / stop 的守门分支，以及 ``--config`` 前置写法。
"""
from __future__ import annotations

import json

import pytest

from ttauto.cli import EXIT_ERROR, EXIT_OK, _extract_config_arg, build_parser, main

BASE_CFG = """
app:
  mode: {mode}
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
{llm}
"""


def _write_config(tmp_path, *, mode: str = "dry_run", llm: str = "llm:\n  enabled: false\n", extra: str = "") -> str:
    db = (tmp_path / "tasks.db").as_posix()
    media = (tmp_path / "media").as_posix()
    text = BASE_CFG.format(mode=mode, db=db, media=media, llm=llm)
    if extra:
        if not text.endswith("\n"):
            text += "\n"
        text += extra if extra.endswith("\n") else extra + "\n"
    p = tmp_path / "config.yaml"
    p.write_text(text, encoding="utf-8")
    return str(p)


# ------------------------------------------------------------ --config 解析
def test_extract_config_arg_variants():
    assert _extract_config_arg(["--config", "a.yaml", "scheduler", "status"]) == "a.yaml"
    assert _extract_config_arg(["scheduler", "--config", "a.yaml"]) == "a.yaml"
    assert _extract_config_arg(["--config=a.yaml", "scheduler"]) == "a.yaml"
    assert _extract_config_arg(["scheduler", "status"]) is None
    assert _extract_config_arg(["--config"]) is None


def test_parser_resolves_config_before_subcommand():
    """回归：--config 写在子命令之前也必须能解析到（曾被二级子解析器清空）。"""
    parser = build_parser()
    cases = [
        ["scheduler", "status", "--config", "x.yaml"],
        ["--config", "x.yaml", "scheduler", "status"],
        ["--config", "x.yaml", "scheduler", "run-once"],
        ["--config", "x.yaml", "check"],
    ]
    for argv in cases:
        preset = _extract_config_arg(argv)
        ns = parser.parse_args(argv)
        if getattr(ns, "config", None) is None and preset is not None:
            ns.config = preset
        assert ns.config == "x.yaml", argv


# ------------------------------------------------------------------ status
def test_scheduler_status_runs(tmp_path, capsys):
    cfg = _write_config(tmp_path)
    assert main(["scheduler", "status", "--config", cfg]) == EXIT_OK
    out = capsys.readouterr().out
    assert "调度器状态" in out
    assert "当日配额完成情况" in out
    assert "真实发布：0" in out


def test_scheduler_status_with_leading_config(tmp_path, capsys):
    """端到端验证修复：--config 前置。"""
    cfg = _write_config(tmp_path)
    assert main(["--config", cfg, "scheduler", "status"]) == EXIT_OK
    out = capsys.readouterr().out
    assert "调度器状态" in out


def test_scheduler_status_json(tmp_path, capsys):
    cfg = _write_config(tmp_path)
    assert main(["scheduler", "status", "--config", cfg, "--json"]) == EXIT_OK
    payload = json.loads(capsys.readouterr().out)
    assert set(payload) >= {"scheduler", "plan", "counters", "queue"}
    assert payload["plan"]["daily_time"] == "09:00"
    assert payload["plan"]["timezone"] == "Asia/Shanghai"
    assert payload["scheduler"]["status"] == "STOPPED"
    assert payload["counters"]["quota"]["total"] == 5


# -------------------------------------------------------------- run-once
def test_run_once_blocked_when_model_disabled(tmp_path, capsys):
    # 显式打开调度开关，才能继续覆盖「模型不可用」这条既有守门；不放宽原断言。
    cfg = _write_config(tmp_path, extra="scheduler:\n  enabled: true\n")
    rc = main(["scheduler", "run-once", "--config", cfg])
    err = capsys.readouterr().err
    assert rc == EXIT_ERROR
    assert "BLOCKED" in err


def test_run_once_refuses_publish_config(tmp_path, capsys):
    # 显式打开调度开关，才能继续覆盖「publish 配置拒绝」这条既有守门；不放宽原断言。
    cfg = _write_config(tmp_path, mode="publish", extra="scheduler:\n  enabled: true\n")
    rc = main(["scheduler", "run-once", "--config", cfg])
    err = capsys.readouterr().err
    assert rc == EXIT_ERROR
    assert "只允许 dry_run" in err


def test_run_once_refuses_publish_mode_flag(tmp_path, capsys):
    # 显式打开调度开关，才能继续覆盖「--mode publish 拒绝」这条既有守门；不放宽原断言。
    cfg = _write_config(tmp_path, extra="scheduler:\n  enabled: true\n")
    rc = main(["scheduler", "run-once", "--config", cfg, "--mode", "publish"])
    err = capsys.readouterr().err
    assert rc == EXIT_ERROR
    assert "只允许 --mode dry_run" in err


def test_run_once_with_injected_runner(tmp_path, capsys, monkeypatch):
    """注入受控 runner，验证 run-once 的输出与「真实发布=0」约束。"""
    from ttauto.media import MediaRegistry
    from ttauto.queue import TaskQueue
    from ttauto.scheduler.runner import RunReport
    from ttauto.writer.model_client import MockModelClient

    cfg = _write_config(tmp_path, extra="scheduler:\n  enabled: true\n")

    report = RunReport(run_id="cli-test-run", mode="dry_run", timezone="Asia/Shanghai",
                       trigger="manual", started_at="2026-10-11T09:00:00+08:00")
    report.finished_at = "2026-10-11T09:00:02+08:00"
    report.publish_channel = "DRY_RUN"
    report.real_publish_executed = False
    report.budget = {"max_model_calls": 5, "used": 0, "remaining": 5, "exhausted": False}
    report.quota_completion = {
        t: {"target": tgt, "done": 0, "deficit": tgt}
        for t, tgt in (("article", 2), ("micro_post", 2), ("video", 1))
    }

    class _FakeRunner:
        def run_once(self, **kwargs):
            return report

    queue = TaskQueue(tmp_path / "tasks.db", busy_timeout_ms=2000)
    queue.init_db()
    registry = MediaRegistry(tmp_path / "tasks.db", timezone="Asia/Shanghai")
    registry.init_db()
    client = MockModelClient([])

    def _fake_build_runner(config, *, worker_id=None):
        return _FakeRunner(), queue, registry, client

    monkeypatch.setattr("ttauto.cli._build_runner", _fake_build_runner)

    rc = main(["scheduler", "run-once", "--config", cfg, "--mode", "dry_run"])
    out = capsys.readouterr().out
    assert rc == EXIT_OK
    assert "本次运行结果" in out
    assert "真实发布：否" in out
    assert "DRY_RUN" in out
    queue.close()


def test_run_once_json_output(tmp_path, capsys, monkeypatch):
    from ttauto.media import MediaRegistry
    from ttauto.queue import TaskQueue
    from ttauto.scheduler.runner import RunReport
    from ttauto.writer.model_client import MockModelClient

    cfg = _write_config(tmp_path, extra="scheduler:\n  enabled: true\n")
    report = RunReport(run_id="cli-json", mode="dry_run", timezone="Asia/Shanghai",
                       trigger="manual", started_at="2026-10-11T09:00:00+08:00",
                       publish_channel="BLOCKED", real_publish_executed=False)

    class _FakeRunner:
        def run_once(self, **kwargs):
            return report

    queue = TaskQueue(tmp_path / "tasks.db", busy_timeout_ms=2000)
    queue.init_db()
    registry = MediaRegistry(tmp_path / "tasks.db", timezone="Asia/Shanghai")
    registry.init_db()

    monkeypatch.setattr(
        "ttauto.cli._build_runner",
        lambda config, *, worker_id=None: (_FakeRunner(), queue, registry, MockModelClient([])),
    )
    rc = main(["scheduler", "run-once", "--config", cfg, "--json"])
    payload = json.loads(capsys.readouterr().out)
    assert rc == EXIT_OK
    assert payload["real_publish_executed"] is False
    assert payload["run_id"] == "cli-json"
    queue.close()


# ---------------------------------------------------------- start / stop
def test_start_blocked_when_model_disabled(tmp_path, capsys):
    # 显式打开调度开关，才能继续覆盖「模型不可用」这条既有守门；不放宽原断言。
    cfg = _write_config(tmp_path, extra="scheduler:\n  enabled: true\n")
    rc = main(["scheduler", "start", "--config", cfg])
    err = capsys.readouterr().err
    assert rc == EXIT_ERROR
    assert "BLOCKED" in err


def test_stop_when_not_running_is_ok(tmp_path, capsys):
    cfg = _write_config(tmp_path)
    rc = main(["scheduler", "stop", "--config", cfg])
    out = capsys.readouterr().out
    assert rc == EXIT_OK
    assert "未在运行" in out
