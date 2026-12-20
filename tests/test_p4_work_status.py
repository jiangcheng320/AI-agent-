"""阶段 4：发布后真实作品状态核验（未知标记 UNKNOWN，禁止盲目重试）。

全部用夹具覆盖，不依赖真实发布，不调用真实发布器，不打开后台。
"""
from __future__ import annotations

import json

import pytest

from ttauto.publisher import DryRunPublisher, PublishResult, ToutiaoPublisher, get_publisher
from ttauto.publisher.work_status import (
    WORK_FAILED,
    WORK_PUBLISHED,
    WORK_UNKNOWN,
    WorkStatusRetryForbidden,
    apply_work_status,
    can_auto_retry,
    interpret_publish_result,
    parse_platform_receipt,
    real_publish_executed,
    refuse_blind_retry,
)


def _boom_network(monkeypatch):
    hits = []

    def _hit(name):
        def _inner(*args, **kwargs):
            hits.append((name, args, kwargs))
            raise AssertionError(f"作品状态核验不得发网：{name}")
        return _inner

    import socket
    import urllib.request
    import http.client

    monkeypatch.setattr(socket, "create_connection", _hit("socket.create_connection"))
    monkeypatch.setattr(urllib.request, "urlopen", _hit("urllib.urlopen"))
    monkeypatch.setattr(http.client.HTTPConnection, "connect", _hit("http.client.connect"))
    monkeypatch.setattr(http.client.HTTPSConnection, "connect", _hit("https.client.connect"))
    return hits


def _walk_to_publishing(queue, task_id, *, content_type="micro_post"):
    path = ["SELECTED", "CONTENT_GENERATED", "QUALITY_PASSED", "READY", "RUNNING", "PUBLISHING"]
    for status in path:
        queue.update_status(task_id, status, content_type=content_type)


def test_success_receipt_marks_published(monkeypatch):
    hits = _boom_network(monkeypatch)
    ws = parse_platform_receipt({
        "status": "PUBLISHED",
        "ok": True,
        "published_at": "2026-11-13T21:00:00+08:00",
        "remote_id": "item-success-1",
    })
    assert ws.status == WORK_PUBLISHED
    assert ws.ok is True
    assert ws.verified is True
    assert ws.retry_allowed is False
    assert ws.remote_id == "item-success-1"
    assert hits == []
    assert real_publish_executed is False


@pytest.mark.parametrize("change", [
    {"remote_id": None}, {"remote_id": True}, {"remote_id": []}, {"remote_id": "0"},
    {"item_id": "different"}, {"publish_time": "2026-11-13T22:00:00+08:00"},
    {"published_at": None}, {"published_at": "yesterday"}, {"published_at": "2026-11-13"},
    {"status": "SUCCESS"}, {"status": "OK"}, {"work_status": "FAILED"},
    {"ok": "false"}, {"dry_run": True}, {"verified": False}, {"retry_allowed": True},
])
def test_incomplete_or_conflicting_publication_is_unknown(change):
    receipt = {"status": "PUBLISHED", "remote_id": "id1",
               "published_at": "2026-11-13T21:00:00+08:00", **change}
    result = parse_platform_receipt(receipt)
    assert result.is_unknown and not result.verified and not result.retry_allowed


def test_duplicate_receipts_and_mismatched_ids():
    data = {"status": "PUBLISHED", "item_id": 123, "publish_time": "2026-11-13T21:00:00Z"}
    assert parse_platform_receipt(data).remote_id == "123"
    assert parse_platform_receipt('{"status":"FAILED",' + json.dumps(data)[1:]).is_unknown
    assert interpret_publish_result({"receipt": data, "remote_id": "wrong"}).is_unknown
    assert interpret_publish_result({"receipt": data, "extra": {"receipt": {}}}).is_unknown


def test_serialized_status_cannot_bypass_receipt_validation(queue, seed):
    task = seed(queue, title="序列化状态复核")
    _walk_to_publishing(queue, task.task_id)
    updated = apply_work_status(queue, task.task_id, {
        "status": "PUBLISHED", "ok": True, "verified": True, "retry_allowed": False,
        "reason_code": "success_receipt", "remote_id": "id1"})
    assert updated.status == WORK_UNKNOWN
    assert updated.payload["publish"]["verified"] is False


def test_failure_receipt_marks_failed(monkeypatch):
    hits = _boom_network(monkeypatch)
    ws = parse_platform_receipt({
        "status": "FAILED",
        "ok": False,
        "error": "平台拒绝：标题不合规",
        "remote_id": "item-fail-1",
    })
    assert ws.status == WORK_FAILED
    assert ws.ok is False
    assert ws.verified is False
    assert ws.retry_allowed is False
    assert "不合规" in ws.message
    assert hits == []


@pytest.mark.parametrize(
    "receipt,code",
    [
        ({"status": "TIMEOUT"}, "timeout"),
        ({"status": "TIMED_OUT"}, "timeout"),
        ({"status": "PENDING"}, "no_clear_status"),
        ({"status": "UNKNOWN"}, "unknown_status"),
        ({}, "missing_status"),
        (None, "missing_receipt"),
        ("<<<<<<<<not-json", "unparseable"),
        (b"\xff\xfe not utf8", "unparseable"),
        ({"status": "PUBLISHED", "ok": True}, "missing_receipt_fields"),
        ({"status": "PUBLISHED", "ok": False, "remote_id": "x",
          "published_at": "2026-11-13T21:00:00+08:00"}, "ambiguous"),
        ({"status": "WEIRD_STATE"}, "unrecognized_status"),
        ("", "empty_receipt"),
    ],
    ids=[
        "timeout", "timed_out", "pending", "unknown_status", "missing_status",
        "missing_receipt", "unparseable_text", "unparseable_bytes",
        "success_without_ids", "ambiguous_ok", "unrecognized", "empty",
    ],
)
def test_unknown_results_mark_unknown(receipt, code, monkeypatch):
    hits = _boom_network(monkeypatch)
    ws = parse_platform_receipt(receipt)
    assert ws.status == WORK_UNKNOWN, ws.to_dict()
    assert ws.ok is False
    assert ws.verified is False
    assert ws.retry_allowed is False
    assert ws.reason_code == code
    assert can_auto_retry(task_status="PUBLISHING", work_status=ws.status) is False
    assert hits == []
    assert real_publish_executed is False


def test_apply_success_failure_unknown_from_publishing(queue, seed, monkeypatch):
    hits = _boom_network(monkeypatch)
    cases = [
        ("热点成功回执", {
            "status": "PUBLISHED",
            "published_at": "2026-11-13T21:00:00+08:00",
            "remote_id": "ok-1",
        }, "PUBLISHED"),
        ("热点失败回执", {"status": "FAILED", "error": "rejected"}, "FAILED"),
        ("热点超时未知", {"status": "TIMEOUT"}, "UNKNOWN"),
    ]
    for title, receipt, expected in cases:
        task = seed(queue, title=title, trend_id=title)
        _walk_to_publishing(queue, task.task_id)
        updated = apply_work_status(queue, task.task_id, receipt)
        assert updated.status == expected
        pub = (updated.payload or {}).get("publish") or {}
        assert pub.get("status") == expected
        assert pub.get("real_publish_executed") is False
        if expected == "UNKNOWN":
            assert pub.get("retry_allowed") is False
    assert hits == []
    assert real_publish_executed is False


def test_already_unknown_forbids_blind_retry(queue, seed, monkeypatch):
    hits = _boom_network(monkeypatch)
    task = seed(queue, title="未知后不得重试")
    _walk_to_publishing(queue, task.task_id)
    apply_work_status(queue, task.task_id, {"status": "TIMEOUT"})
    current = queue.get_task(task.task_id)
    assert current.status == "UNKNOWN"

    # 即便后续夹具假装成功，也不得自动改写或重试。
    success = {
        "status": "PUBLISHED",
        "published_at": "2026-11-13T21:00:00+08:00",
        "remote_id": "should-not-apply",
    }
    with pytest.raises(WorkStatusRetryForbidden):
        apply_work_status(queue, task.task_id, success)
    with pytest.raises(WorkStatusRetryForbidden):
        refuse_blind_retry(task_status="UNKNOWN", work_status="UNKNOWN")
    assert can_auto_retry(task_status="UNKNOWN", work_status="PUBLISHED") is False
    assert can_auto_retry(task_status="UNKNOWN", work_status="UNKNOWN") is False
    assert queue.get_task(task.task_id).status == "UNKNOWN"
    assert "should-not-apply" not in json.dumps(queue.get_task(task.task_id).payload or {})
    assert hits == []


def test_unknown_result_forbids_auto_retry():
    assert can_auto_retry(task_status="PUBLISHING", work_status="UNKNOWN") is False
    assert can_auto_retry(task_status="READY", work_status="UNKNOWN") is False
    assert can_auto_retry(task_status="FAILED", work_status="FAILED") is False
    assert can_auto_retry(task_status="PUBLISHED", work_status="PUBLISHED") is False
    with pytest.raises(WorkStatusRetryForbidden):
        refuse_blind_retry(task_status="PUBLISHING", work_status="UNKNOWN")


def test_apply_does_not_call_publisher(queue, seed, monkeypatch):
    hits = _boom_network(monkeypatch)
    calls = []

    class _Spy:
        def publish(self, *args, **kwargs):
            calls.append((args, kwargs))
            raise AssertionError("作品状态核验不得调用发布器")

    task = seed(queue, title="核验不调发布器")
    _walk_to_publishing(queue, task.task_id)
    apply_work_status(
        queue, task.task_id,
        {"status": "TIMEOUT"},
        publisher=_Spy(),
    )
    assert calls == []
    assert hits == []
    assert queue.get_task(task.task_id).status == "UNKNOWN"


def test_toutiao_verify_uses_fixture_not_network(monkeypatch):
    hits = _boom_network(monkeypatch)
    pub = ToutiaoPublisher(enabled=True)
    result = PublishResult(
        ok=False,
        status="PUBLISHING",
        content_type="article",
        message="awaiting receipt",
        dry_run=False,
        extra={"platform_receipt": {
            "status": "PUBLISHED",
            "published_at": "2026-11-13T21:00:00+08:00",
            "remote_id": "verify-1",
        }},
    )
    verified = pub.verify(result)
    assert verified.status == "PUBLISHED"
    assert verified.verified is True
    assert verified.ok is True
    assert verified.remote_id == "verify-1"
    assert verified.extra["work_status"]["retry_allowed"] is False

    unknown = pub.verify(PublishResult(
        ok=False, status="PUBLISHING", content_type="article",
        extra={"platform_receipt": {"status": "TIMEOUT"}},
    ))
    assert unknown.status == "UNKNOWN"
    assert unknown.verified is False
    assert unknown.ok is False
    assert unknown.extra["work_status"]["retry_allowed"] is False
    assert hits == []
    assert real_publish_executed is False


def test_dry_run_verify_never_marks_published(app_config, monkeypatch):
    hits = _boom_network(monkeypatch)
    pub = DryRunPublisher()
    result = pub.publish("micro_post", {"task_id": "t-dry"})
    verified = pub.verify(result)
    assert verified.dry_run is True
    assert verified.verified is False
    assert verified.status == "DRY_RUN"
    # 即使夹具里塞了成功回执，dry_run 也不能变成已发布
    stuffed = PublishResult(
        ok=True, status="DRY_RUN", content_type="article", dry_run=True,
        extra={"platform_receipt": {
            "status": "PUBLISHED",
            "published_at": "2026-11-13T21:00:00+08:00",
            "remote_id": "should-ignore",
        }},
    )
    still = pub.verify(stuffed)
    assert still.verified is False
    assert still.status != "PUBLISHED"
    assert interpret_publish_result(stuffed).status == WORK_UNKNOWN
    via = get_publisher(app_config)
    assert isinstance(via, DryRunPublisher)
    assert hits == []
    assert real_publish_executed is False


def test_remote_id_cannot_be_counted_for_two_tasks(queue, seed):
    receipt = {"status": "PUBLISHED", "item_id": 123,
               "published_at": "2026-11-13T21:00:00+08:00"}
    first, second = [seed(queue, title=name, trend_id=name) for name in ("甲队回执", "乙队回执")]
    for task in (first, second):
        _walk_to_publishing(queue, task.task_id)
    original = apply_work_status(queue, first.task_id, receipt)
    assert original.status == WORK_PUBLISHED
    duplicate = apply_work_status(queue, second.task_id, receipt)
    assert duplicate.status == WORK_UNKNOWN
    pub = duplicate.payload["publish"]
    assert not pub["verified"] and not pub["retry_allowed"]
    assert pub["reason_code"] == "duplicate_remote_id"
    assert pub["conflicting_remote_id"] == "123"
    assert queue.get_task(first.task_id).payload == original.payload
    with pytest.raises(WorkStatusRetryForbidden):
        apply_work_status(queue, second.task_id, receipt)


def test_confirmed_receipt_cannot_be_replaced(queue, seed):
    from ttauto.publisher.work_status import WorkStatusError
    task = seed(queue, title="已确认作品")
    _walk_to_publishing(queue, task.task_id)
    receipt = {"status": "PUBLISHED", "remote_id": "item-1",
               "published_at": "2026-11-13T21:00:00+08:00"}
    first = apply_work_status(queue, task.task_id, receipt)
    again = apply_work_status(queue, task.task_id, receipt)
    assert again.updated_at == first.updated_at
    for change in ({"remote_id": "item-2"}, {"published_at": "2026-11-13T22:00:00+08:00"}):
        with pytest.raises(WorkStatusError):
            apply_work_status(queue, task.task_id, dict(receipt, **change))
    assert queue.get_task(task.task_id).payload == first.payload


def test_concurrent_confirmation_has_one_owner(queue, seed):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from ttauto.queue import TaskQueue

    tasks = [seed(queue, title=name, trend_id=name) for name in ("并发主队", "并发客队")]
    for task in tasks:
        _walk_to_publishing(queue, task.task_id)
    start = Barrier(2, timeout=15)

    def confirm(task):
        with TaskQueue(queue.db_path).init_db() as other:
            start.wait()
            return apply_work_status(other, task.task_id, {
                "status": "PUBLISHED", "remote_id": "shared",
                "published_at": "2026-11-13T21:00:00+08:00"}).status

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(confirm, tasks)) == [WORK_PUBLISHED, WORK_UNKNOWN]
