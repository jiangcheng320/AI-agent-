"""D-051 配图项：cq review 取素材的键与闸门对齐为 trend_id or task_id（全部离线替身）。"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

import content_quality
import ttauto.cli as cli


class _Registry:
    def __init__(self):
        self.keys = []

    def list_by_trend(self, key):
        self.keys.append(key)
        return []

    def close(self):
        pass


class _Queue:
    def init_db(self):
        pass


class _Orch:
    captured = None

    def __init__(self, **kw):
        pass

    def review(self, ctx):
        _Orch.captured = ctx
        return SimpleNamespace(releases=False, to_dict=lambda: {"ok": False})


@pytest.mark.parametrize("trend_id,expect", [("", "task-abc"), (None, "task-abc"), ("tr-9", "tr-9")])
def test_cq_review_media_key_trend_or_task(monkeypatch, tmp_path, capsys, trend_id, expect):
    reg = _Registry()
    cfg = SimpleNamespace(app=SimpleNamespace(log_level="INFO", timezone="Asia/Shanghai", mode="dry_run"),
                          quality=None)
    task = SimpleNamespace(task_id="task-abc", trend_id=trend_id, content_type="article",
                           payload={"content": {"content_type": "article", "title": "t",
                                                "body": "正文。"}})
    monkeypatch.setattr(cli, "load_config", lambda *_a, **_k: cfg)
    monkeypatch.setattr(cli, "setup_logging", lambda *a, **k: None)
    monkeypatch.setattr(cli, "resolve_project_path", lambda p: tmp_path / "review", raising=False)
    monkeypatch.setattr(cli, "_build_queue", lambda c: _Queue())
    monkeypatch.setattr(cli, "_find_task", lambda q, tid: task)
    monkeypatch.setattr(cli, "_build_media_service",
                        lambda c: (reg, SimpleNamespace(requires_media=lambda ct: True)))
    monkeypatch.setattr(cli, "_cq_review_topic", lambda t, a=None: {"title": "t"})
    monkeypatch.setattr(cli, "adapter_key_by_name", lambda c: {})
    monkeypatch.setattr(content_quality, "ReviewOrchestrator", _Orch)
    monkeypatch.setattr(content_quality, "AuditRecorder", lambda *a, **k: SimpleNamespace())
    import ttauto.paths as paths
    monkeypatch.setattr(paths, "resolve_project_path", lambda p: tmp_path / "review")
    args = SimpleNamespace(config=None, cq_action="review", task_id="task-abc", json=True, now="")
    cli.cmd_cq(args)
    capsys.readouterr()
    assert reg.keys == [expect]
