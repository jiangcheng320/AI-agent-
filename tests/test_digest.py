"""运营摘要与通知回归（需求 §十一）。

要锁住的：
    * 摘要必须把「当日指标」和「全库快照」分开标注，不能让人误读；
    * 摘要是只读的，生成过程不改任务状态、不发网络请求；
    * 推送默认关闭；未配置 / 非 https 时必须跳过而不是「假装发成功」；
    * 纯文本摘要要能在一屏内看完（行数有上限）。
"""
from __future__ import annotations

import pytest

from ttauto.notify import (
    MAX_TEXT_LINES,
    Digest,
    build_digest,
    push_webhook,
    render_digest_markdown,
    render_digest_text,
)


def _digest(app_config, queue, media_registry=None):
    return build_digest(app_config, queue, media_registry=media_registry,
                        timezone="Asia/Shanghai")


def _to_ready(queue, task_id, *, content_type="micro_post"):
    """推进到 READY，并把体裁写进 content_type 列（否则统计会归到 unknown）。"""
    for status in ("SELECTED", "CONTENT_GENERATED", "QUALITY_PASSED", "READY"):
        queue.update_status(task_id, status, content_type=content_type)


# ======================================================================
# 1) 统计口径与标注
# ======================================================================
def test_digest_separates_today_and_all_time(app_config, queue, seed, media_registry):
    """全库 READY 与「当日可发」必须分别给出，并带时间基准说明。"""
    task = seed(queue, title="摘要热点甲")
    _to_ready(queue, task.task_id)

    d = _digest(app_config, queue, media_registry)
    data = d.to_dict()
    assert "ready_pool_by_type" in data["output"]
    assert data["output"]["date_basis"]["ready_pool_by_type"].startswith("全库")
    md = render_digest_markdown(d)
    assert "非当日" in md
    # 这条任务没有 generated_at（不是模型生成的），所以不算「今日可发」
    assert d.publishable_by_type.get("micro_post", 0) == 0
    assert d.ready_pool_by_type.get("micro_post", 0) == 1


def test_digest_target_comes_from_three_type_quota(app_config, queue):
    d = _digest(app_config, queue)
    assert d.target_total == (app_config.limits.article_target
                             + app_config.limits.micro_post_target
                             + app_config.limits.video_target)
    assert set(d.quota_by_type) == {"article", "micro_post", "video"}


def test_digest_publish_numbers_are_zero_without_receipt(app_config, queue, seed):
    task = seed(queue, title="摘要热点乙")
    _to_ready(queue, task.task_id)
    d = _digest(app_config, queue)
    assert d.published_today == 0
    assert d.publish_daily_cap == app_config.limits.publish_daily_cap


# ======================================================================
# 2) 摘要格式
# ======================================================================
def test_text_digest_fits_one_screen(app_config, queue):
    d = _digest(app_config, queue)
    text = render_digest_text(d)
    assert len(text.splitlines()) <= MAX_TEXT_LINES
    assert "真实发布数只认平台回执" in text


def test_digest_reports_scheduler_down_as_alarm(app_config, queue):
    """没有调度状态传入时不该瞎报；传入 STOPPED 状态必须报警。"""
    d_no_state = _digest(app_config, queue)
    assert d_no_state.scheduler_status == ""

    class _FakeState:
        def status(self):
            return {"status": "STOPPED", "owner": "", "heartbeat_age_seconds": 9999,
                    "last_run_at": "", "last_run_status": "",
                    "next_daily_run_at": ""}

    d = build_digest(app_config, queue, scheduler_state=_FakeState(),
                     timezone="Asia/Shanghai")
    assert d.scheduler_status == "STOPPED"
    assert any("调度器未运行" in a for a in d.alarms)
    assert d.healthy is False


def test_digest_flags_unknown_publish(app_config, queue, seed):
    task = seed(queue, title="摘要热点丙")
    _to_ready(queue, task.task_id)
    for status in ("RUNNING", "PUBLISHING", "UNKNOWN"):
        queue.update_status(task.task_id, status, content_type="micro_post")
    d = _digest(app_config, queue)
    assert d.publish_unknown == 1
    assert any("禁止直接重发" in a for a in d.alarms)


def test_digest_is_read_only(app_config, queue, seed):
    task = seed(queue, title="摘要热点丁")
    before = queue.get_task(task.task_id).status
    _digest(app_config, queue)
    assert queue.get_task(task.task_id).status == before


# ======================================================================
# 3) 推送：默认关闭、非 https 拒绝、失败不假装成功
# ======================================================================
class _FakeNotify:
    def __init__(self, enabled: bool, url: str = ""):
        self.enabled = enabled
        self.webhook_url = url
        self.timeout_seconds = 5
        self.events = ["daily_summary"]


def test_push_skipped_when_disabled(app_config):
    app_config.notify = _FakeNotify(False, "https://example.com/hook")
    res = push_webhook(app_config, "hello")
    assert res["ok"] is False
    assert res["skipped"] is True
    assert "enabled=false" in res["reason"]


def test_push_skipped_without_url(app_config):
    app_config.notify = _FakeNotify(True, "")
    res = push_webhook(app_config, "hello")
    assert res["skipped"] is True
    assert "webhook_url" in res["reason"]


def test_push_rejects_non_https(app_config):
    app_config.notify = _FakeNotify(True, "http://example.com/hook")
    res = push_webhook(app_config, "hello")
    assert res["skipped"] is True
    assert "https" in res["reason"]


def test_push_reports_real_failure(app_config, monkeypatch):
    """网络异常必须如实返回失败，不能吞掉当成功。"""
    app_config.notify = _FakeNotify(True, "https://example.invalid/hook")

    import requests

    def _boom(*a, **k):
        raise requests.ConnectionError("no route")

    monkeypatch.setattr(requests, "post", _boom)
    res = push_webhook(app_config, "hello")
    assert res["ok"] is False
    assert res["skipped"] is False
    assert "ConnectionError" in res["reason"]


def test_digest_default_dataclass_is_healthy():
    d = Digest(generated_at="2026-10-25T00:00:00+08:00", timezone="Asia/Shanghai",
               day="2026-10-25")
    assert d.healthy is True
    assert "2026-10-25" in render_digest_markdown(d)


# ======================================================================
# 4) 因素材被拦的候选（BLOCKED）必须单独成行，不能被算进「质量通过」
# ======================================================================
def test_blocked_candidates_are_reported_separately(app_config, queue, seed):
    """真实事故回归：素材闸门缺陷导致 article/video 假通过，纠偏后应为 BLOCKED。

    BLOCKED 的任务**不是**质量通过，也不该混进「今日可发」，
    必须在摘要里单独一行暴露出来，否则数字对不上又看不出原因。
    """
    task = seed(queue, title="被素材拦下的文章热点", trend_id=None)
    _to_ready(queue, task.task_id, content_type="article")
    queue.update_status(task.task_id, "BLOCKED", error="缺授权素材")

    d = _digest(app_config, queue)
    assert d.blocked_candidates_by_type.get("article") == 1
    assert d.publishable_by_type.get("article", 0) == 0
    assert d.quality_ok_by_type.get("article", 0) == 0

    text = render_digest_text(d)
    assert "因素材被拦的候选" in text
    assert "article=1" in text
    assert len(text.splitlines()) <= MAX_TEXT_LINES

    md = render_digest_markdown(d)
    assert "因素材被拦（BLOCKED）" in md
    assert "blocked_candidates_by_type" in d.to_dict()["output"]


# ======================================================================
# 4) 因素材被拦的候选（BLOCKED）必须单独成行，不能被算进「质量通过」
# ======================================================================
def test_blocked_candidates_are_reported_separately(app_config, queue, seed):
    """真实事故回归：素材闸门缺陷导致 article/video 假通过，纠偏后应为 BLOCKED。

    BLOCKED 的任务**不是**质量通过，也不该混进「今日可发」，
    必须在摘要里单独一行暴露出来，否则数字对不上又看不出原因。
    """
    task = seed(queue, title="被素材拦下的文章热点", trend_id=None)
    _to_ready(queue, task.task_id, content_type="article")
    queue.update_status(task.task_id, "BLOCKED", error="缺授权素材")

    d = _digest(app_config, queue)
    assert d.blocked_candidates_by_type.get("article") == 1
    assert d.publishable_by_type.get("article", 0) == 0
    assert d.quality_ok_by_type.get("article", 0) == 0

    text = render_digest_text(d)
    assert "因素材被拦的候选" in text
    assert "article=1" in text
    assert len(text.splitlines()) <= MAX_TEXT_LINES

    md = render_digest_markdown(d)
    assert "因素材被拦（BLOCKED）" in md
    assert "blocked_candidates_by_type" in d.to_dict()["output"]
