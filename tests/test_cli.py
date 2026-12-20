"""CLI 测试：init 幂等（要求 A）、状态、dry_run 拦截（要求 I）。"""
from __future__ import annotations

import json

import pytest

from ttauto.cli import EXIT_ERROR, EXIT_OK, main
from ttauto.config import load_config
from ttauto.queue import TaskQueue


def _cfg(path):
    return load_config(path, use_env=False)


# ------------------------------------------------------------------ A
def test_init_is_idempotent_and_preserves_data(make_config, capsys):
    cfg_path = make_config()
    cfg = _cfg(cfg_path)

    assert main(["init", "--config", str(cfg_path)]) == EXIT_OK

    q = TaskQueue(cfg.db_path)
    q.init_db()
    q.create_task(task_type="hotspot", dedup_key="cli-1", title="CLI 热点")
    q.close()

    assert main(["init", "--config", str(cfg_path)]) == EXIT_OK

    q2 = TaskQueue(cfg.db_path)
    q2.init_db()
    assert q2.stats()["total"] == 1
    assert q2.get_by_dedup_key("cli-1") is not None
    q2.close()

    assert "初始化完成" in capsys.readouterr().out


def test_init_multiple_times_no_error(make_config):
    cfg_path = make_config()
    for _ in range(3):
        assert main(["init", "--config", str(cfg_path)]) == EXIT_OK


def test_config_flag_before_subcommand_also_works(make_config):
    cfg_path = make_config()
    assert main(["--config", str(cfg_path), "init"]) == EXIT_OK


# ------------------------------------------------------------ status / json
def test_status_json_output(make_config, capsys):
    cfg_path = make_config()
    cfg = _cfg(cfg_path)
    main(["init", "--config", str(cfg_path)])
    q = TaskQueue(cfg.db_path)
    q.init_db()
    q.create_task(task_type="hotspot", dedup_key="s-1", title="状态热点")
    q.close()

    capsys.readouterr()  # 清掉 init 的输出
    assert main(["status", "--config", str(cfg_path), "--json"]) == EXIT_OK
    payload = json.loads(capsys.readouterr().out)
    assert payload["total"] == 1
    assert payload["by_status"]["COLLECTED"] == 1


def test_status_without_json_prints_table(make_config, capsys):
    cfg_path = make_config()
    main(["init", "--config", str(cfg_path)])
    assert main(["status", "--config", str(cfg_path)]) == EXIT_OK
    assert "任务队列状态" in capsys.readouterr().out


# ------------------------------------------------------------------ I
def test_run_refuses_publish_mode_without_flag(make_config, capsys):
    cfg_path = make_config(mode="publish")
    rc = main(["run", "--config", str(cfg_path)])
    assert rc == EXIT_ERROR
    assert "只允许 dry_run" in capsys.readouterr().err


def test_dry_run_publisher_is_used(app_config):
    from ttauto.publisher import DryRunPublisher, get_publisher

    pub = get_publisher(app_config)
    assert isinstance(pub, DryRunPublisher)
    result = pub.publish("article", {"title": "t", "body": "b"})
    assert result.status == "DRY_RUN"
    assert result.dry_run is True
    assert result.verified is False
    assert len(pub.calls) == 1
    # dry_run 发布器不持有任何网络会话
    assert not hasattr(pub, "session")


def test_publish_mode_but_disabled_still_dry_run(make_config):
    from ttauto.publisher import DryRunPublisher, get_publisher

    cfg = load_config(make_config(mode="publish"), use_env=False)
    cfg.publisher.enabled = False
    assert isinstance(get_publisher(cfg), DryRunPublisher)


def test_real_publisher_blocks_when_channel_unverified(make_config):
    from ttauto.publisher import PublishBlockedError, ToutiaoPublisher, get_publisher

    cfg = load_config(make_config(mode="publish"), use_env=False)
    cfg.publisher.enabled = True
    pub = get_publisher(cfg)
    assert isinstance(pub, ToutiaoPublisher)
    with pytest.raises(PublishBlockedError):
        pub.publish("article", {"title": "t"})


def test_check_command_runs(make_config, capsys):
    cfg_path = make_config()
    rc = main(["check", "--config", str(cfg_path)])
    out = capsys.readouterr().out
    assert "环境检查报告" in out
    assert rc in (EXIT_OK, EXIT_ERROR)


def test_report_command_writes_status_report(make_config, capsys):
    cfg_path = make_config()
    main(["init", "--config", str(cfg_path)])
    assert main(["report", "--config", str(cfg_path)]) == EXIT_OK
    assert "系统状态" in capsys.readouterr().out
