"""V4.2 Phase 1-S.4：把新闻正文接入 DailyRunner._collect()（失败关闭）。

依据：reports/PHASE1S_FINAL_RISK_AND_NEXT_PHASE.md「阶段 1-S.4」。
TASKS.md 没有独立的 S.4 标题，以该阶段文档为准。

官方改动点：DailyRunner._collect() 增加 NewsCollectorService 分支，
复用 collector/news.py 的 collect()，不重写采集器。

官方验收：受控调用后任务出现 payload.news，content 长度 > 200，
content_sha256 可复算。scheduler.collect_enabled 保持关闭；
用 run_once(collect=True) 模拟 --once --collect，不启动真实调度进程，
不打开 Publisher / 真实自动发布。

占位正文只用于规则验收，不对应任何真实事件。
"""
from __future__ import annotations

import hashlib
import pytest

from ttauto.collector.news import (
    CONTENT_OK,
    CONTENT_TOO_SHORT,
    CONTENT_UNAVAILABLE,
    PUB_OK,
    ArticleFetch,
    NewsCollectResult,
    NewsCollectorService,
    NewsEntry,
    NewsItem,
    enqueue_news_result,
)
from ttauto.queue import BLOCKED, COLLECTED
from ttauto.scheduler import DailyRunner
from ttauto.writer.service import ContentGenerationService

from tests.test_scheduler_runner import FakeCollector, FakeResult, make_distinct_client

TZ = "Asia/Shanghai"

# 明显长于官方验收阈值 200 字；纯占位，不对应真实新闻。
LONG_BODY = "这是一篇用于调度接入验收的占位新闻正文，不对应任何真实事件。" * 8
SHORT_BODY = "过短占位正文。"


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


@pytest.fixture(autouse=True)
def _isolate_reports(tmp_path, monkeypatch):
    import ttauto.reports.generator as gen

    monkeypatch.setattr(gen, "REPORTS_DIR", tmp_path / "reports")


def _news_yaml(*, enabled: bool = True, with_source: bool = True) -> str:
    src = ""
    if with_source:
        src = """
  sources:
    - name: fixture_news
      adapter: news_rss
      enabled: true
      url: "https://example.test/rss.xml"
      source_name: "测试源"
      domains: ["example.test"]
      content_xpath:
        - "//div"
      published_at_source: rss_pubdate
"""
    return f"""
news:
  enabled: {str(enabled).lower()}
  max_items_per_source: 5
  min_interval_seconds: 0
  min_content_length: 120
  {src}
scheduler:
  enabled: false
  collect_enabled: false
  collect_on_daily: true
"""


def _cfg_with_news(make_config, load_cfg, *, enabled: bool = True, with_source: bool = True):
    path = make_config()
    text = path.read_text(encoding="utf-8") + _news_yaml(enabled=enabled, with_source=with_source)
    path.write_text(text, encoding="utf-8")
    return load_cfg(path)


def _item(*, title: str, body: str = "", status: str = CONTENT_OK,
          source_key: str = "fixture_news", error: str = "",
          url_suffix: str = "a") -> NewsItem:
    content = body if status in (CONTENT_OK, CONTENT_TOO_SHORT) else ""
    fetch = ArticleFetch(
        ok=(status == CONTENT_OK),
        http_status=200,
        final_url=f"https://example.test/{source_key}/{url_suffix}",
        title=title,
        content=content,
        content_status=status,
        content_sha256=_sha(content) if content else "",
        content_length=len(content),
        published_at="2026-11-12T10:00:00+08:00" if status == CONTENT_OK else "",
        published_at_status=PUB_OK if status == CONTENT_OK else "MISSING",
        published_at_source="rss_pubdate",
        error=error,
    )
    entry = NewsEntry(
        source_key=source_key,
        source_name="测试源",
        feed_url="https://example.test/rss.xml",
        source_host="example.test",
        title=title,
        link=f"https://example.test/{source_key}/{url_suffix}",
        pub_date_raw="Wed, 12 Nov 2026 10:00:00 +0800",
    )
    return NewsItem(entry=entry, fetch=fetch, collected_at="2026-11-13T14:00:00+08:00")


class FakeNewsCollector:
    """模拟 NewsCollectorService.collect(sources, limit=...)，不碰网络。"""

    def __init__(self, items=None, exc=None):
        self.items = list(items or [])
        self.exc = exc
        self.calls = []

    def collect(self, sources, *, limit=10):
        self.calls.append({"sources": list(sources), "limit": limit})
        if self.exc:
            raise self.exc
        result = NewsCollectResult(started_at="2026-11-13T14:00:00+08:00",
                                   finished_at="2026-11-13T14:00:01+08:00")
        result.items = list(self.items)
        return result


def _runner(app_config, queue, media_service, media_registry, *,
            collector=None, news_collector=None, worker_id="s4-worker"):
    generator = ContentGenerationService(make_distinct_client(), timezone=TZ)
    return DailyRunner(
        app_config, queue, generator,
        media_service=media_service, media_registry=media_registry,
        collector_service=collector,
        news_collector_service=news_collector,
        worker_id=worker_id,
    )


def _news_tasks(queue):
    return [t for t in queue.list_tasks(limit=200) if getattr(t, "task_type", "") == "news"
            or (isinstance(getattr(t, "payload", None), dict) and "news" in (t.payload or {}))]


def test_s4_collect_writes_payload_news_with_recomputable_hash(
        make_config, load_cfg, queue, media_service, media_registry):
    """官方验收：payload.news 出现，正文 > 200，content_sha256 可复算。"""
    assert len(LONG_BODY) > 200
    cfg = _cfg_with_news(make_config, load_cfg)
    assert cfg.app.mode == "dry_run"
    assert cfg.scheduler.enabled is False
    assert cfg.scheduler.collect_enabled is False
    assert cfg.publisher.enabled is False

    item = _item(title="占位新闻甲", body=LONG_BODY, status=CONTENT_OK)
    news_c = FakeNewsCollector([item])
    runner = _runner(cfg, queue, media_service, media_registry, news_collector=news_c)

    report = runner.run_once(mode="dry_run", collect=True, content_types=["micro_post"])

    assert report.real_publish_executed is False
    assert news_c.calls, "NewsCollectorService.collect 必须被调用"
    assert news_c.calls[0]["limit"] == 5
    assert report.collector is not None
    news_stats = report.collector["news"]
    assert news_stats["enqueue"]["created"] == 1
    assert news_stats["enqueue"]["enqueued"] == 1
    assert news_stats["enqueue"]["blocked"] == 0

    tasks = _news_tasks(queue)
    assert len(tasks) == 1
    task = tasks[0]
    assert task.status == COLLECTED
    news = task.payload["news"]
    assert isinstance(news, dict)
    content = news["content"]
    assert isinstance(content, str) and len(content) > 200
    assert content == LONG_BODY
    assert news["content_status"] == CONTENT_OK
    assert news["content_sha256"] == _sha(content)
    assert news["content_sha256"] == item.fetch.content_sha256


def test_s4_unusable_body_is_blocked_fail_closed(
        make_config, load_cfg, queue, media_service, media_registry):
    """正文不可用不得假装可用，不得以 COLLECTED 进入后续闸门。"""
    cfg = _cfg_with_news(make_config, load_cfg)
    missing = _item(title="无正文", body="", status=CONTENT_UNAVAILABLE,
                    error="详情页无正文", url_suffix="missing")
    short = _item(title="过短正文", body=SHORT_BODY, status=CONTENT_TOO_SHORT,
                  error="正文过短", url_suffix="short")
    news_c = FakeNewsCollector([missing, short])
    runner = _runner(cfg, queue, media_service, media_registry, news_collector=news_c)

    report = runner.run_once(mode="dry_run", collect=True, content_types=["micro_post"])
    assert report.real_publish_executed is False
    enq = report.collector["news"]["enqueue"]
    assert enq["created"] == 2
    assert enq["enqueued"] == 0
    assert enq["blocked"] == 2

    tasks = _news_tasks(queue)
    assert len(tasks) == 2
    for task in tasks:
        assert task.status == BLOCKED
        news = task.payload["news"]
        assert news["content_status"] != CONTENT_OK
        if news["content_status"] == CONTENT_UNAVAILABLE:
            assert not str(news.get("content") or "").strip()
        # 不得把不可用正文标成可入选
        assert task.status != COLLECTED


def test_s4_news_disabled_does_not_call_collect_or_enqueue(
        make_config, load_cfg, queue, media_service, media_registry):
    cfg = _cfg_with_news(make_config, load_cfg, enabled=False)
    assert cfg.news.enabled is False
    news_c = FakeNewsCollector([_item(title="不应入库", body=LONG_BODY)])
    runner = _runner(cfg, queue, media_service, media_registry, news_collector=news_c)

    report = runner.run_once(mode="dry_run", collect=True, content_types=["micro_post"])
    assert news_c.calls == []
    assert report.collector["news"]["skipped"] == "news.enabled=false"
    assert report.collector["news"]["enqueue"]["created"] == 0
    assert _news_tasks(queue) == []


def test_s4_no_enabled_sources_does_not_call_collect(
        make_config, load_cfg, queue, media_service, media_registry):
    cfg = _cfg_with_news(make_config, load_cfg, with_source=False)
    news_c = FakeNewsCollector([_item(title="不应入库", body=LONG_BODY)])
    runner = _runner(cfg, queue, media_service, media_registry, news_collector=news_c)

    report = runner.run_once(mode="dry_run", collect=True, content_types=["micro_post"])
    assert news_c.calls == []
    assert report.collector["news"]["skipped"] == "no_enabled_news_sources"
    assert _news_tasks(queue) == []


def test_s4_news_collect_exception_does_not_abort_or_fabricate(
        make_config, load_cfg, queue, media_service, media_registry):
    cfg = _cfg_with_news(make_config, load_cfg)
    news_c = FakeNewsCollector(exc=RuntimeError("源不可达"))
    runner = _runner(cfg, queue, media_service, media_registry, news_collector=news_c)

    report = runner.run_once(mode="dry_run", collect=True, content_types=["micro_post"])
    assert report.aborted is False
    assert "error" in report.collector["news"]
    assert "RuntimeError" in report.collector["news"]["error"]
    assert report.collector["news"].get("enqueue") in (None, {})
    assert _news_tasks(queue) == []
    assert report.real_publish_executed is False


def test_s4_hotspot_and_news_branches_both_run(
        make_config, load_cfg, queue, media_service, media_registry):
    cfg = _cfg_with_news(make_config, load_cfg)
    hot = FakeCollector(result=FakeResult(
        stats={"ok_sources": 1, "failed_sources": 0, "total_sources": 1, "sources": []},
        items=[{"title": "热榜占位"}],
    ))
    news_c = FakeNewsCollector([_item(title="占位新闻乙", body=LONG_BODY)])
    runner = _runner(cfg, queue, media_service, media_registry,
                     collector=hot, news_collector=news_c)

    report = runner.run_once(mode="dry_run", collect=True, content_types=["micro_post"])
    assert report.collector["ok_sources"] == 1
    assert report.collector["failed_sources"] == 0
    assert report.collector["enqueue"]["enqueued"] == 1
    assert report.collector["news"]["enqueue"]["enqueued"] == 1
    assert len(_news_tasks(queue)) == 1


def test_s4_second_collect_skips_existing(
        make_config, load_cfg, queue, media_service, media_registry):
    cfg = _cfg_with_news(make_config, load_cfg)
    item = _item(title="占位新闻丙", body=LONG_BODY)
    runner = _runner(cfg, queue, media_service, media_registry,
                     news_collector=FakeNewsCollector([item]))
    first = runner.run_once(mode="dry_run", collect=True, content_types=["micro_post"])
    assert first.collector["news"]["enqueue"]["created"] == 1

    runner2 = _runner(cfg, queue, media_service, media_registry,
                      news_collector=FakeNewsCollector([item]), worker_id="s4-worker-2")
    second = runner2.run_once(mode="dry_run", collect=True, content_types=["micro_post"])
    assert second.collector["news"]["enqueue"]["created"] == 0
    assert second.collector["news"]["enqueue"]["skipped_existing"] == 1
    assert len(_news_tasks(queue)) == 1


def test_s4_without_news_service_stats_have_no_news_key(
        app_config, queue, media_service, media_registry):
    """未接线时保持原热榜采集报告形状，既有断言不受影响。"""
    collector = FakeCollector(result=FakeResult(
        stats={"ok_sources": 1, "failed_sources": 1, "total_sources": 2, "sources": []},
        items=[{"title": "采集到的新热点"}],
    ))
    runner = _runner(app_config, queue, media_service, media_registry, collector=collector)
    report = runner.run_once(mode="dry_run", collect=True, content_types=["micro_post"])
    assert report.collector is not None
    assert "news" not in report.collector
    assert report.collector["failed_sources"] == 1
    assert report.collector["ok_sources"] == 1


def test_s4_enqueue_helper_matches_cli_fail_closed(queue):
    """入队助手本身：可用→COLLECTED，不可用→BLOCKED。"""
    ok = _item(title="可用", body=LONG_BODY, url_suffix="ok")
    bad = _item(title="不可用", body="", status=CONTENT_UNAVAILABLE,
                error="无正文", url_suffix="bad")
    result = NewsCollectResult()
    result.items = [ok, bad]
    stats = enqueue_news_result(queue, result)
    assert stats["created"] == 2
    assert stats["enqueued"] == 1
    assert stats["blocked"] == 1
    by_title = {t.title: t for t in _news_tasks(queue)}
    assert by_title["可用"].status == COLLECTED
    assert by_title["不可用"].status == BLOCKED
    assert by_title["可用"].payload["news"]["content_sha256"] == _sha(LONG_BODY)


def test_s4_build_runner_wires_news_collector_and_keeps_switches_off(
        make_config, load_cfg, tmp_path, monkeypatch):
    """_build_runner 接上 NewsCollectorService，但不打开调度/发布开关。"""
    from ttauto.cli import _build_runner
    from ttauto.writer.model_client import MockModelClient

    def _fake_client(config):
        return MockModelClient([lambda system, user: {"body": "x"}])

    monkeypatch.setattr("ttauto.writer.model_client.build_model_client", _fake_client)
    monkeypatch.delenv("TTAUTO_DB_PATH", raising=False)
    cfg = _cfg_with_news(make_config, load_cfg)
    runner, queue, registry, client = _build_runner(cfg, worker_id="s4-build")
    try:
        assert isinstance(runner.news_collector_service, NewsCollectorService)
        assert runner.collector_service is not None
        assert cfg.app.mode == "dry_run"
        assert cfg.scheduler.enabled is False
        assert cfg.scheduler.collect_enabled is False
        assert cfg.publisher.enabled is False
        # 只验证接线，不调用 collect，避免真实联网。
    finally:
        registry.close()
        queue.close()
