"""V4.2-B1：``published_at`` 字段语义回归（指令 §五）。

**这一组测试锁定的是一件事**：``published_at``（原文发布时间）与
``collected_at``（本系统抓取时间）是两个字段，任何时候都不能互相顶替。

修复前的缺陷（审计实证）：``content_quality/topic_gate.py`` 用
``collected_at`` 解析出时间，却把结论写进 ``checks["published_at"]`` 并
标记 ``PASS`` —— 于是"我们 3 分钟前抓过"被当成"新闻 3 分钟前发布"，
任何一条陈年旧闻都能拿到发布时间合格。

全离线，不联网、不写生产库。
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from content_quality.config import ReviewConfig
from content_quality.hot_selector import score_candidate
from content_quality.models import ReviewContext
from content_quality.topic_gate import check

TZ = timezone(timedelta(hours=8))
NOW = datetime(2026, 11, 5, 16, 0, 0, tzinfo=TZ)
HOT_URL = "https://www.toutiao.com/trending/1/"
NEWS_URL = "https://www.chinanews.com.cn/a/1.shtml"
TITLE = "某地公布年度公共服务改进措施"


def _ctx(topic: dict) -> ReviewContext:
    draft = SimpleNamespace(title=TITLE, body="正文占位内容" * 20)
    return ReviewContext(
        content_id="c-b1", content_type="micro_post", version=1, draft=draft,
        topic=topic, config=ReviewConfig(), content_sha256="0" * 64,
    )


def _hot_topic(**over) -> dict:
    """热榜选题：结构上**没有** news 段（没有正文、没有原文发布时间）。"""
    topic = {
        "task_id": "t-hot", "trend_id": "tr-1", "title": TITLE,
        "source": "toutiao_hot_board", "adapter_key": "toutiao_hot_board",
        "source_url": HOT_URL, "hot_value": 100000, "rank": 1,
        "collected_at": "2026-11-05T15:59:00+08:00",
        "extra": {}, "merged_sources": [],
    }
    topic.update(over)
    return topic


def _news_topic(*, published_at="", published_at_status="OK",
                collected_at="2026-11-05T15:59:00+08:00",
                content_status="OK") -> dict:
    """新闻选题：带 news 段（正文 + 原文发布时间 + 来源身份）。"""
    return {
        "task_id": "t-news", "trend_id": None, "title": TITLE,
        "source": "chinanews_scroll", "adapter_key": "news_rss",
        "source_url": NEWS_URL, "hot_value": None, "rank": None,
        "collected_at": collected_at, "extra": {}, "merged_sources": [],
        "news": {
            "schema": "news/1",
            "source_key": "chinanews_scroll",
            "source_name": "中国新闻网",
            "source_host": "www.chinanews.com.cn",
            "original_url": NEWS_URL,
            "final_url": NEWS_URL,
            "published_at": published_at or None,
            "published_at_status": published_at_status,
            "published_at_source": "rss_pubdate",
            "collected_at": collected_at,
            "content": "正文占位内容" * 30,
            "content_status": content_status,
            "content_length": 180,
            "content_sha256": "b" * 64,
            "independent_source": True,
        },
    }


def _codes(result) -> list:
    return [f.code for f in result.findings]


# -------------------------------------------------------------------- 用例
def test_v420b1_hot_topic_published_at_unknown_not_pass():
    """1) 热榜没有 news 段：``published_at`` 只能是 UNKNOWN，绝不能被采集时间顶成 PASS。

    同时必须留痕（minor），避免"没有发布时间"被静默当成"发布时间合格"。
    """
    result = check(_ctx(_hot_topic()), config=ReviewConfig(), now=NOW)

    assert result.data["checks"]["published_at"]["status"] == "UNKNOWN"
    assert result.data["checks"]["collected_at"]["status"] == "PASS"
    assert "TOPIC_PUBLISHED_AT_UNAVAILABLE" in _codes(result)
    # 时效性回落到采集时间，且依据被显式记录，可追溯
    assert result.data["fresh_basis"] == "collected_at"
    assert result.data["checks"]["fresh"]["status"] == "PASS"


def test_v420b1_news_published_at_pass_with_real_value():
    """2) news 段有原文发布时间：``published_at`` PASS，且 note 就是该时间。"""
    topic = _news_topic(published_at="2026-11-05T15:34:48+08:00")
    result = check(_ctx(topic), config=ReviewConfig(), now=NOW)

    node = result.data["checks"]["published_at"]
    assert node["status"] == "PASS"
    assert node["note"] == "2026-11-05T15:34:48+08:00"
    assert result.data["fresh_basis"] == "published_at"
    assert result.data["evidence"]["published_at"] == "2026-11-05T15:34:48+08:00"
    assert "TOPIC_PUBLISHED_AT_UNAVAILABLE" not in _codes(result)


def test_v420b1_news_published_at_missing_needs_review():
    """3) news 段存在但取不到发布时间：MISSING + major，转人工，不得放行。"""
    topic = _news_topic(published_at="", published_at_status="MISSING")
    result = check(_ctx(topic), config=ReviewConfig(), now=NOW)

    assert result.data["checks"]["published_at"]["status"] == "NEEDS_REVIEW"
    assert result.data["published_at_status"] == "MISSING"
    assert "TOPIC_PUBLISHED_AT_MISSING" in _codes(result)
    assert result.status != "PASS", "缺原文发布时间不得判为通过"


def test_v420b1_stale_published_at_blocks_even_if_just_collected():
    """4) 旧闻重炒：发布时间是 2022 年、几分钟前刚采到 → 必须 TOPIC_STALE。

    这正是修复前最危险的路径：采集时间新鲜，旧闻被判为"刚刚发生"。
    """
    topic = _news_topic(published_at="2022-12-14T11:37:37+08:00",
                        collected_at=NOW.isoformat())
    result = check(_ctx(topic), config=ReviewConfig(), now=NOW)

    assert "TOPIC_STALE" in _codes(result)
    assert result.data["checks"]["fresh"]["status"] == "FAIL"
    assert result.data["fresh_basis"] == "published_at"
    assert result.data["age_days"] > 7


def test_v420b1_collected_at_and_published_at_judged_separately():
    """5) 两个字段独立判定：采集时间缺失不影响已拿到的原文发布时间。"""
    topic = _news_topic(published_at="2026-11-05T15:34:48+08:00",
                        collected_at="")
    result = check(_ctx(topic), config=ReviewConfig(), now=NOW)

    assert result.data["checks"]["published_at"]["status"] == "PASS"
    assert result.data["checks"]["collected_at"]["status"] == "NEEDS_REVIEW"
    assert "TOPIC_TIME_UNKNOWN" in _codes(result)


def test_v420b1_news_content_unavailable_blocks_review():
    """6) news 正文不可用：直接阻断，禁止由模型补写正文后再过审。"""
    topic = _news_topic(published_at="2026-11-05T15:34:48+08:00",
                        content_status="UNAVAILABLE")
    result = check(_ctx(topic), config=ReviewConfig(), now=NOW)

    assert result.data["checks"]["news_content"]["status"] == "FAIL"
    assert "TOPIC_NEWS_CONTENT_UNAVAILABLE" in _codes(result)
    assert result.status == "FAIL"


def test_v420b1_hot_selector_freshness_uses_published_at():
    """7) 排序侧口径一致：旧发布时间不得因"刚采集"拿到满格时效分。"""
    old = score_candidate(_news_topic(published_at="2022-12-14T11:37:37+08:00",
                                      collected_at=NOW.isoformat()),
                          now=NOW, stale_days=7)
    fresh = score_candidate(_news_topic(published_at=NOW.isoformat(),
                                        collected_at=NOW.isoformat()),
                            now=NOW, stale_days=7)

    assert old.breakdown["freshness"] == 0.0
    assert fresh.breakdown["freshness"] > 0.0
    assert any("发布于" in r for r in fresh.reasons)
