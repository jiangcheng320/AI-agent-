"""发布通道核验回归（需求 §十）。

核心纪律：
    * 文章 / 微头条 / 视频必须**分别**判定，不能因为微头条能发就推断别的能发；
    * 没有登录会话、没有平台回执时，任何一类都不允许出现 ``VERIFIED``；
    * 核验过程本身**不得**触发任何发布器（连 dry_run 的 publish() 都不该被调用）；
    * ``READY`` 是本地状态，永远不等于已发布。
"""
from __future__ import annotations

import pytest

from ttauto.publisher import DryRunPublisher, ToutiaoPublisher
from ttauto.publisher.channels import (
    BLOCKED,
    CHANNEL_SPECS,
    NEEDS_HUMAN,
    NOT_VERIFIED,
    VERIFIED,
    check_channels,
)
from ttauto.scheduler.quota import published_counts_by_type
from ttauto.writer import ARTICLE, MICRO_POST, VIDEO


def _channels(app_config, queue, tmp_path):
    return check_channels(
        app_config, queue=queue, project_dir=tmp_path, timezone="Asia/Shanghai"
    )


def _walk_to(queue, task_id, target, *, content_type=MICRO_POST):
    """沿合法路径推进到目标状态，并把体裁写进 content_type 列。

    采集阶段入队的任务没有体裁，到生成阶段才确定；不写这一列按体裁统计就会归零。
    """
    path = ["SELECTED", "CONTENT_GENERATED", "QUALITY_PASSED", "READY"]
    if target == "PUBLISHED":
        path += ["RUNNING", "PUBLISHING", "PUBLISHED"]
    for status in path:
        queue.update_status(task_id, status, content_type=content_type)
        if status == target:
            break


# ======================================================================
# 1) 三类通道分开判定，且默认全部不可用
# ======================================================================
def test_three_channels_are_checked_independently(app_config, queue, tmp_path):
    report = _channels(app_config, queue, tmp_path)
    assert [c.content_type for c in report.channels] == [ARTICLE, MICRO_POST, VIDEO]
    # 每条都有自己的入口与素材要求，不是一份结果套三个名字
    assert len({c.entry for c in report.channels}) == 3
    assert len({c.media_required for c in report.channels}) >= 2


def test_no_channel_verified_without_session(app_config, queue, tmp_path):
    report = _channels(app_config, queue, tmp_path)
    assert report.any_verified is False
    assert report.all_blocked is True
    for c in report.channels:
        assert c.status in (BLOCKED, NEEDS_HUMAN, NOT_VERIFIED), c.to_dict()
        assert c.status != VERIFIED
        assert c.can_publish_now is False
        assert c.published_today == 0
        assert c.session_present is False


def test_every_channel_lists_actionable_blockers(app_config, queue, tmp_path):
    report = _channels(app_config, queue, tmp_path)
    for c in report.channels:
        joined = " ".join(c.blockers)
        assert "dry_run" in joined
        assert "publisher.enabled=false" in joined
        assert "未找到登录会话" in joined
        # 必须有可执行的人工兜底路径
        assert "main.py export" in c.manual_fallback
        assert c.next_human_action


# ======================================================================
# 2) 核验过程绝不触发发布器
# ======================================================================
def test_check_channels_never_calls_any_publisher(
        app_config, queue, tmp_path, monkeypatch):
    calls = []

    def _boom(self, content_type, payload):  # pragma: no cover - 不该被调用
        calls.append(content_type)
        raise AssertionError("通道核验竟然调用了发布器")

    monkeypatch.setattr(ToutiaoPublisher, "publish", _boom)
    monkeypatch.setattr(DryRunPublisher, "publish", _boom)

    report = _channels(app_config, queue, tmp_path)
    assert calls == []
    assert report.real_publisher_enabled is False


# ======================================================================
# 3) READY ≠ 已发布
# ======================================================================
def test_ready_task_is_counted_as_local_ready_not_published(
        app_config, queue, tmp_path, seed):
    task = seed(queue, title="通道核验热点甲")
    _walk_to(queue, task.task_id, "READY")

    report = _channels(app_config, queue, tmp_path)
    chk = report.by_type(MICRO_POST)
    assert chk is not None
    assert chk.ready_count == 1, "本地 READY 必须被数到"
    assert chk.published_today == 0, "READY 不等于已发布，真实发布数必须为 0"
    assert chk.status != VERIFIED


def test_published_count_requires_platform_receipt(queue, seed):
    """状态是 PUBLISHED 但缺 payload.publish.published_at → 真实发布数仍为 0。"""
    task = seed(queue, title="通道核验热点乙")
    _walk_to(queue, task.task_id, "PUBLISHED")
    assert queue.get_task(task.task_id).status == "PUBLISHED"
    assert published_counts_by_type(queue) == {}


def test_published_count_reads_receipt(queue, seed):
    """有平台回执（published_at + 成功状态）才计入，且按体裁分组。"""
    task = seed(queue, title="通道核验热点丙")
    _walk_to(queue, task.task_id, "PUBLISHED")
    queue.update_status(
        task.task_id, "PUBLISHED",
        payload={"publish": {"status": "PUBLISHED",
                             "published_at": "2026-10-11T10:00:00+08:00",
                             "remote_id": "fake-123"}},
    )
    assert published_counts_by_type(queue) == {MICRO_POST: 1}
    # 指定日期只算当日
    assert published_counts_by_type(queue, day="2099-01-01") == {}


# ======================================================================
# 4) 有会话文件也不能凭空 VERIFIED
# ======================================================================
def test_session_file_alone_does_not_verify_channel(
        app_config, queue, tmp_path):
    sess = tmp_path / "data" / "toutiao_session.json"
    sess.parent.mkdir(parents=True, exist_ok=True)
    sess.write_text('{"cookies": []}', encoding="utf-8")

    report = _channels(app_config, queue, tmp_path)
    assert report.any_verified is False, "有会话文件 ≠ 通道已验证，仍需真实发布回执"
    for c in report.channels:
        assert c.session_present is True
        assert c.status in (BLOCKED, NOT_VERIFIED)
        assert c.published_today == 0


def test_enabled_publisher_without_receipt_is_not_verified(
        make_config, load_cfg, queue, tmp_path):
    """配置全开（mode=publish + enabled=true）但没做过真实演练 → NOT_VERIFIED。"""
    sess = tmp_path / "data" / "toutiao_session.json"
    sess.parent.mkdir(parents=True, exist_ok=True)
    sess.write_text("{}", encoding="utf-8")

    cfg = load_cfg(make_config(mode="publish"))
    cfg.publisher.enabled = True

    report = _channels(cfg, queue, tmp_path)
    assert report.dry_run is False
    assert report.real_publisher_enabled is True
    assert report.any_verified is False
    for c in report.channels:
        assert c.status == NOT_VERIFIED
        assert c.can_publish_now is False


# ======================================================================
# 5) 报表数据结构完整性
# ======================================================================
def test_channel_specs_cover_all_content_types():
    assert set(CHANNEL_SPECS) == {ARTICLE, MICRO_POST, VIDEO}
    for ct in (ARTICLE, MICRO_POST, VIDEO):
        spec = CHANNEL_SPECS[ct]
        assert spec["channel"] and spec["entry"].startswith("https://mp.toutiao.com")
        assert spec["media_required"]


def test_report_to_dict_is_json_friendly(app_config, queue, tmp_path):
    import json

    report = _channels(app_config, queue, tmp_path)
    data = report.to_dict()
    text = json.dumps(data, ensure_ascii=False)
    assert "channels" in data and len(data["channels"]) == 3
    assert data["any_verified"] is False
    assert "READY" in text or "已发布" in " ".join(data["notes"])
