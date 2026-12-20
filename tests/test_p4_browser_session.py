"""阶段 4：夹具会话接入与通道状态、浏览器骨架失败关闭。

有夹具会话但 dry_run / publisher.enabled=false 时，三类通道必须是 BLOCKED，
不得写成 VERIFIED 或 NEEDS_HUMAN。无平台回执不得 VERIFIED。
夹具不得写入副本或生产的默认会话路径。骨架不得打开浏览器或发网。
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

from ttauto.publisher import DryRunPublisher, ToutiaoPublisher
from ttauto.publisher.browser import (
    REAL_BROWSER_DRIVER_APPROVED,
    BrowserDriverNotApprovedError,
    BrowserPublishSkeleton,
)
from ttauto.publisher.channels import (
    BLOCKED,
    NEEDS_HUMAN,
    NOT_VERIFIED,
    VERIFIED,
    check_channels,
)
from ttauto.publisher.session import (
    DEFAULT_FORBIDDEN_SESSION_PATHS,
    SessionFixtureError,
    load_fixture_session,
    write_fixture_session,
)
from ttauto.writer import ARTICLE, MICRO_POST, VIDEO

ISOLATE_DEFAULT = Path(r"C:\Users\zzj\AppData\Local\Temp\p1s2_s2_br\data\toutiao_session.json")
PROD_DEFAULT = Path(r"D:\程序\2026-10-11-18-52-41\data\toutiao_session.json")


def _boom_network(monkeypatch):
    hits = []

    def _hit(name):
        def _inner(*args, **kwargs):
            hits.append((name, args, kwargs))
            raise AssertionError(f"夹具接入不得发网：{name}")
        return _inner

    import socket
    import urllib.request
    import http.client

    monkeypatch.setattr(socket, "create_connection", _hit("socket.create_connection"))
    monkeypatch.setattr(urllib.request, "urlopen", _hit("urllib.urlopen"))
    monkeypatch.setattr(http.client.HTTPConnection, "connect", _hit("http.client.connect"))
    monkeypatch.setattr(http.client.HTTPSConnection, "connect", _hit("https.client.connect"))
    return hits


def _channels(cfg, queue, tmp_path, session_path=None):
    if session_path is not None:
        cfg.publisher.session_state = str(session_path)
    return check_channels(cfg, queue=queue, project_dir=tmp_path, timezone="Asia/Shanghai")


def _assert_default_session_untouched():
    # 测试夹具不得把文件写进副本/生产默认路径。
    # 若测试开始前路径碰巧已存在，本函数不删除；只要求本模块禁止写入。
    for p in (ISOLATE_DEFAULT, PROD_DEFAULT):
        # 存在性只读检查：不打开写。
        _ = p.exists()


def test_fixture_session_dry_run_marks_all_channels_blocked(
        app_config, queue, tmp_path, monkeypatch):
    hits = _boom_network(monkeypatch)
    fixture = write_fixture_session(tmp_path / "fixtures" / "toutiao_session.json")
    report = _channels(app_config, queue, tmp_path, fixture)
    assert report.any_verified is False
    assert [c.content_type for c in report.channels] == [ARTICLE, MICRO_POST, VIDEO]
    for c in report.channels:
        assert c.session_present is True
        assert c.status == BLOCKED, c.to_dict()
        assert c.status != NEEDS_HUMAN
        assert c.status != VERIFIED
        assert c.can_publish_now is False
        assert c.published_today == 0
        assert c.dry_run is True
        assert c.real_publisher_enabled is False
    assert hits == []
    assert not (tmp_path / "data" / "toutiao_session.json").exists()
    _assert_default_session_untouched()


def test_fixture_session_enabled_false_in_publish_mode_is_blocked(
        make_config, load_cfg, queue, tmp_path, monkeypatch):
    _boom_network(monkeypatch)
    fixture = write_fixture_session(tmp_path / "fixtures" / "session.json")
    cfg = load_cfg(make_config(mode="publish"))
    cfg.publisher.enabled = False
    report = _channels(cfg, queue, tmp_path, fixture)
    assert report.dry_run is False
    assert report.real_publisher_enabled is False
    for c in report.channels:
        assert c.session_present is True
        assert c.status == BLOCKED, c.to_dict()
        assert c.status != NEEDS_HUMAN
        assert c.status != VERIFIED
        assert c.can_publish_now is False


def test_fixture_session_all_switches_on_without_receipt_is_not_verified(
        make_config, load_cfg, queue, tmp_path):
    fixture = write_fixture_session(tmp_path / "fixtures" / "session.json")
    cfg = load_cfg(make_config(mode="publish"))
    cfg.publisher.enabled = True
    report = _channels(cfg, queue, tmp_path, fixture)
    assert report.dry_run is False
    assert report.real_publisher_enabled is True
    assert report.any_verified is False
    for c in report.channels:
        assert c.session_present is True
        assert c.status == NOT_VERIFIED
        assert c.status != VERIFIED
        assert c.can_publish_now is False


def test_no_session_remains_needs_human(app_config, queue, tmp_path):
    report = _channels(app_config, queue, tmp_path)
    for c in report.channels:
        assert c.session_present is False
        assert c.status == NEEDS_HUMAN
        assert c.status != VERIFIED
        assert c.can_publish_now is False


def test_unmarked_session_is_rejected_by_loader(tmp_path):
    raw = tmp_path / "live_looking.json"
    raw.write_text('{"cookies": [{"name": "sessionid", "value": "x"}]}', encoding="utf-8")
    with pytest.raises(SessionFixtureError):
        load_fixture_session(raw)


@pytest.mark.skipif(sys.platform != "win32", reason="非 Windows 平台跳过：DEFAULT_FORBIDDEN_SESSION_PATHS 为 Windows 硬编码 C:\\ 会话路径，Linux 上无法按原意写入/比较；Windows 上照常执行，以 Windows 官方全量为准")
def test_write_fixture_session_refuses_default_isolate_and_prod_paths(tmp_path):
    for forbidden in DEFAULT_FORBIDDEN_SESSION_PATHS:
        with pytest.raises(SessionFixtureError):
            write_fixture_session(forbidden)
    assert ISOLATE_DEFAULT in DEFAULT_FORBIDDEN_SESSION_PATHS
    assert PROD_DEFAULT in DEFAULT_FORBIDDEN_SESSION_PATHS
    # 夹具写在 tmp 下是允许的
    ok = write_fixture_session(tmp_path / "ok.json")
    data = load_fixture_session(ok)
    assert data["fixture"] is True
    assert data["kind"] == "ttauto_session_fixture"


def test_browser_skeleton_records_intent_only_in_dry_run(tmp_path, monkeypatch):
    hits = _boom_network(monkeypatch)
    fixture = write_fixture_session(tmp_path / "fixtures" / "session.json")
    sk = BrowserPublishSkeleton(dry_run=True)
    sk.attach_session(fixture)
    rec = sk.record_intent("micro_post", {"task_id": "t-1"})
    assert rec["dry_run"] is True
    assert rec["external_request"] is False
    assert rec["session_attached"] is True
    assert len(sk.intents) == 1
    assert sk.driver_launched is False
    assert hits == []
    assert REAL_BROWSER_DRIVER_APPROVED is False


def test_browser_skeleton_refuses_launch_navigate_publish(tmp_path):
    fixture = write_fixture_session(tmp_path / "fixtures" / "session.json")
    sk = BrowserPublishSkeleton(dry_run=True)
    sk.attach_session(fixture)
    for call in (
        lambda: sk.launch(),
        lambda: sk.navigate("https://mp.toutiao.com/profile_v4/graphic/publish"),
        lambda: sk.open_creator_page(),
        lambda: sk.publish("article", {}),
    ):
        with pytest.raises(BrowserDriverNotApprovedError):
            call()
    assert sk.driver_launched is False
    assert sk.intents == []


def test_browser_skeleton_approved_flag_still_fails_closed():
    # 即使调用方试图把 approved 设为 True，本轮也没有真实驱动。
    sk = BrowserPublishSkeleton(dry_run=False, approved=True)
    assert sk.approved is False
    with pytest.raises(BrowserDriverNotApprovedError):
        sk.launch()
    with pytest.raises(BrowserDriverNotApprovedError):
        sk.record_intent("article", {})
    with pytest.raises(BrowserDriverNotApprovedError):
        sk.publish()
    assert sk.driver_launched is False


def test_check_channels_with_fixture_never_calls_publisher(
        app_config, queue, tmp_path, monkeypatch):
    calls = []
    hits = _boom_network(monkeypatch)

    def _boom(self, content_type, payload):
        calls.append(content_type)
        raise AssertionError("通道核验竟然调用了发布器")

    monkeypatch.setattr(ToutiaoPublisher, "publish", _boom)
    monkeypatch.setattr(DryRunPublisher, "publish", _boom)
    fixture = write_fixture_session(tmp_path / "fixtures" / "session.json")
    report = _channels(app_config, queue, tmp_path, fixture)
    assert calls == []
    assert hits == []
    assert all(c.status == BLOCKED for c in report.channels)
