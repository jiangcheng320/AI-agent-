"""采集服务测试：多源调度、跨源去重、失败报告、入队。

对应要求 E、G、H、L。
"""
from __future__ import annotations

import pytest

from ttauto.collector import (
    BaseAdapter,
    CollectorService,
    HotItem,
    SourceFetchError,
    SourceParseError,
)
from ttauto.config import SourceConfig
from ttauto.queue import COLLECTED


class FakeAdapter(BaseAdapter):
    """测试替身：直接返回预设结果或抛预设异常，完全不触网。"""

    adapter_key = "fake"

    def __init__(self, name, *, items=None, error=None, url="https://example.test/api"):
        src = SourceConfig(name=name, adapter=self.adapter_key, url=url)
        super().__init__(src, http=None, max_items=100, timezone="Asia/Shanghai")
        self._items = items or []
        self._error = error

    def parse(self, result):  # pragma: no cover - 不使用
        return self._items

    def collect(self):
        if self._error is not None:
            raise self._error
        return list(self._items)


def item(title, *, source="fake", hot=100, trend_id=None):
    return HotItem(
        source=source, source_url="https://example.test/api", title=title,
        trend_id=trend_id, hot_value=hot, rank=None,
        collected_at="2026-10-11T19:00:00+08:00", extra={},
    )


@pytest.fixture
def service_factory(app_config):
    def _make(adapters):
        return CollectorService(app_config, adapters=adapters)
    return _make


# ------------------------------------------------------------------ 基础
def test_partial_success(service_factory):
    svc = service_factory([
        FakeAdapter("ok-source", items=[item("热点A", hot=200), item("热点B", hot=100)]),
        FakeAdapter("bad-source", error=SourceFetchError("HTTP 503")),
    ])
    result = svc.collect()
    assert result.total_sources == 2
    assert result.ok_sources == 1
    assert len(result.items) == 2
    assert result.any_success is True
    assert result.all_failed is False
    # 排序：热度高的在前
    assert result.items[0].title == "热点A"
    failed = result.failed_outcomes[0]
    assert failed.name == "bad-source"
    assert failed.error_type == "SourceFetchError"
    assert failed.item_count == 0


# ------------------------------------------------------------------ G
def test_cross_source_dedup_merges_same_title(service_factory):
    svc = service_factory([
        FakeAdapter("douyin", items=[item("王曼昱横扫佐藤瞳夺冠", source="douyin", hot=12104292)]),
        FakeAdapter("toutiao", items=[item("王曼昱横扫佐藤瞳夺冠", source="toutiao", hot=18543530)]),
    ])
    result = svc.collect()
    assert len(result.items) == 1
    assert result.merged_duplicates == 1
    assert result.raw_item_count == 2
    # 合并时保留热度更高的那条
    assert result.items[0].source == "toutiao"
    assert result.items[0].hot_value == 18543530


def test_dedup_ignores_punctuation_and_spacing(service_factory):
    svc = service_factory([
        FakeAdapter("a", items=[item("全国秋粮收获进度过半", source="a", hot=1)]),
        FakeAdapter("b", items=[item("全国秋粮收获进度过半！ ", source="b", hot=2)]),
    ])
    result = svc.collect()
    assert len(result.items) == 1
    assert result.merged_duplicates == 1


def test_distinct_titles_are_not_merged(service_factory):
    svc = service_factory([
        FakeAdapter("a", items=[item("热点甲", hot=5), item("热点乙", hot=4)]),
    ])
    result = svc.collect()
    assert len(result.items) == 2
    assert result.merged_duplicates == 0


# ------------------------------------------------------------------ H
def test_network_failure_is_not_disguised_as_success(service_factory):
    svc = service_factory([
        FakeAdapter("dead", error=SourceFetchError("连接被重置")),
    ])
    result = svc.collect()
    assert result.any_success is False
    assert result.items == []
    assert result.raw_item_count == 0
    assert result.outcomes[0].ok is False
    assert "连接被重置" in result.outcomes[0].error


def test_parse_error_is_reported_not_swallowed(service_factory):
    svc = service_factory([FakeAdapter("badjson", error=SourceParseError("不是 JSON"))])
    result = svc.collect()
    assert result.all_failed is True
    assert result.outcomes[0].error_type == "SourceParseError"


def test_unexpected_exception_still_recorded(service_factory):
    svc = service_factory([FakeAdapter("boom", error=RuntimeError("意外崩溃"))])
    result = svc.collect()
    assert result.all_failed is True
    assert result.outcomes[0].error_type == "RuntimeError"


# ------------------------------------------------------------------ L
def test_all_sources_failed_report(service_factory):
    svc = service_factory([
        FakeAdapter("s1", error=SourceFetchError("超时")),
        FakeAdapter("s2", error=SourceParseError("坏 JSON")),
    ])
    result = svc.collect()
    assert result.all_failed is True
    assert result.any_success is False
    report = result.failure_report()
    assert "采集失败报告" in report
    assert "s1" in report and "s2" in report
    assert "超时" in report and "坏 JSON" in report


def test_unknown_adapter_source_counted_as_failure(make_config, load_cfg):
    cfg = load_cfg(make_config(sources=[{
        "name": "ghost", "adapter": "not_registered", "url": "https://example.test/x",
    }]))
    svc = CollectorService(cfg)
    result = svc.collect()
    assert result.all_failed is True
    assert result.outcomes[0].error_type == "UnknownAdapter"


# ------------------------------------------------------------------ 入队
def test_enqueue_writes_tasks_and_dedups(service_factory, queue):
    svc = service_factory([
        FakeAdapter("a", items=[item("热点一", hot=10), item("热点二", hot=9)]),
    ])
    first = svc.enqueue(queue)
    assert first["enqueued"] == 2
    assert first["skipped_existing"] == 0
    assert queue.stats()["total"] == 2
    assert queue.stats()["by_status"][COLLECTED] == 2

    # 再跑一次同样的采集 → 全部跳过，不产生重复任务
    second = svc.enqueue(queue)
    assert second["enqueued"] == 0
    assert second["skipped_existing"] == 2
    assert queue.stats()["total"] == 2


def test_enqueue_nothing_when_all_sources_failed(service_factory, queue):
    svc = service_factory([FakeAdapter("dead", error=SourceFetchError("超时"))])
    result = svc.collect()
    stats = svc.enqueue(queue, result)
    assert stats["enqueued"] == 0
    assert queue.stats()["total"] == 0


def test_enqueued_task_payload_keeps_source_traceability(service_factory, queue):
    svc = service_factory([
        FakeAdapter("toutiao", items=[HotItem(
            source="toutiao_hot_board", source_url="https://www.toutiao.com/hot-event/hot-board/",
            title="可追溯热点", trend_id="7695000467810746422", hot_value=18543530, rank=1,
            collected_at="2026-10-11T19:00:00+08:00", extra={"label_desc": "热"},
        )]),
    ])
    svc.enqueue(queue)
    task = queue.list_tasks(limit=1)[0]
    assert task.source == "toutiao_hot_board"
    assert task.source_url == "https://www.toutiao.com/hot-event/hot-board/"
    assert task.trend_id == "7695000467810746422"
    assert task.payload["hot_value"] == 18543530
    assert task.payload["collected_at"] == "2026-10-11T19:00:00+08:00"
