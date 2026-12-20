"""V4.0 Phase 1 热点筛选排序的单元测试。

只测 hot_selector 的纯计算逻辑，不碰数据库、不启动任何进程。
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from content_quality.hot_selector import (
    DEFAULT_WEIGHTS,
    rank_candidates,
    score_candidate,
)


def _topic(task_id, title, *, hot=None, rank=None, source="toutiao_hot_board",
           collected_at=None, merged_sources=None, image=None):
    extra = {}
    if image:
        extra["image"] = image
    t = {
        "task_id": task_id,
        "title": title,
        "source": source,
        "source_url": "https://example.com/x",
        "trend_id": task_id,
        "hot_value": hot,
        "rank": rank,
        "collected_at": collected_at,
        "extra": extra,
    }
    if merged_sources:
        t["merged_sources"] = merged_sources
    return t


NOW = datetime(2026, 11, 1, 17, 0, tzinfo=timezone(timedelta(hours=8)))


def test_heat_dominates_ordering():
    """热度更高的应排在前面（权重最高）。"""
    hot = _topic("t1", "热门事件A", hot=1_000_000, collected_at="2026-11-01T16:00:00+08:00")
    cold = _topic("t2", "冷门事件B", hot=10, collected_at="2026-11-01T16:00:00+08:00")
    scored = rank_candidates([cold, hot], now=NOW)
    assert scored[0].task_id == "t1"
    assert scored[0].score > scored[1].score


def test_rank_fallback_when_no_hot_value():
    """无 hot_value 时按 rank 排序：rank 越小越靠前。"""
    r1 = _topic("t1", "第一名", rank=1, collected_at="2026-11-01T16:00:00+08:00")
    r50 = _topic("t50", "第五十名", rank=50, collected_at="2026-11-01T16:00:00+08:00")
    scored = rank_candidates([r50, r1], now=NOW)
    assert scored[0].task_id == "t1"
    assert scored[0].rank == 1


def test_stale_topic_scores_zero_freshness():
    """超过时效线的旧闻，时效分归零。"""
    stale = _topic("t1", "旧闻", hot=1000, collected_at="2026-10-01T16:00:00+08:00")
    fresh = _topic("t2", "新事", hot=1000, collected_at="2026-11-01T16:00:00+08:00")
    s_stale = score_candidate(stale, now=NOW, stale_days=7)
    s_fresh = score_candidate(fresh, now=NOW, stale_days=7)
    assert s_stale.breakdown["freshness"] == 0.0
    assert s_fresh.breakdown["freshness"] > 0.0
    assert s_fresh.score > s_stale.score


def test_multi_source_boosts_score():
    """多源互证应比单一来源得分高。"""
    multi = _topic("t1", "多源事件", hot=1000, collected_at="2026-11-01T16:00:00+08:00",
                   merged_sources=["douyin_billboard", "toutiao_hot_board"])
    single = _topic("t2", "单源事件", hot=1000, collected_at="2026-11-01T16:00:00+08:00")
    assert score_candidate(multi, now=NOW).breakdown["multi_source"] > \
           score_candidate(single, now=NOW).breakdown["multi_source"]


def test_no_heat_metric_lowers_value():
    """既无热度值也无排名的，新闻价值分应偏低。"""
    no_heat = _topic("t1", "无热度事件", collected_at="2026-11-01T16:00:00+08:00")
    has_heat = _topic("t2", "有热度事件", hot=500, collected_at="2026-11-01T16:00:00+08:00")
    assert score_candidate(no_heat, now=NOW).breakdown["news_value"] < \
           score_candidate(has_heat, now=NOW).breakdown["news_value"]


def test_top_n_truncation():
    """top_n 应截断到前 N 条。"""
    topics = [_topic(f"t{i}", f"事件{i}", hot=1000 - i,
                     collected_at="2026-11-01T16:00:00+08:00") for i in range(10)]
    top = rank_candidates(topics, now=NOW, top_n=3)
    assert len(top) == 3
    assert top[0].task_id == "t0"


def test_weights_sum_to_one():
    """默认权重应归一（和为 1），保证分数在 0~100 可解释。"""
    total = sum(DEFAULT_WEIGHTS.values())
    assert abs(total - 1.0) < 1e-9


def test_score_range_is_bounded():
    """分数应始终在 [0, 1] 区间。"""
    t = _topic("t1", "测试事件", hot=999_999_999, rank=1,
               collected_at="2026-11-01T16:00:00+08:00",
               merged_sources=["a", "b"])
    s = score_candidate(t, now=NOW)
    assert 0.0 <= s.score <= 1.0


def test_missing_collected_at_is_neutral_not_zero():
    """采集时间缺失应给中性分（0.5），而不是直接归零或满分。"""
    t = _topic("t1", "无时间事件", hot=1000)
    s = score_candidate(t, now=NOW)
    assert s.breakdown["freshness"] == pytest.approx(0.5 * DEFAULT_WEIGHTS["freshness"], abs=1e-6)

 
def test_invalid_heat_cannot_poison_batch_normalization_v2():
    valid = _topic("valid", "正常热度", hot=1000)
    invalid = _topic("invalid", "异常热度", hot="inf")
    ranked = rank_candidates([invalid, valid], now=NOW)
    assert ranked[0].task_id == "valid"
    assert ranked[0].breakdown["heat"] == DEFAULT_WEIGHTS["heat"]
    assert ranked[1].hot_value is None


def test_invalid_rank_does_not_earn_value_bonus_v2():
    invalid = score_candidate(_topic("bad", "异常排名", rank=-1), now=NOW)
    missing = score_candidate(_topic("none", "无排名"), now=NOW)
    assert invalid.rank is None
    assert invalid.breakdown["heat"] == 0
    assert invalid.breakdown["news_value"] == missing.breakdown["news_value"]


def test_future_or_malformed_publication_not_fresh_v2():
    for published in ("2026-11-02T16:00:00+08:00", "not-a-date"):
        topic = _topic("future", "时间异常", hot=100, collected_at=NOW.isoformat())
        topic["news"] = {"published_at": published}
        assert score_candidate(topic, now=NOW).breakdown["freshness"] == 0


def test_repeated_source_does_not_get_multi_source_bonus_v2():
    topic = _topic("dup", "重复来源", hot=1000, merged_sources=["same", "same"])
    single = _topic("single", "单个来源", hot=1000, merged_sources=["same"])
    assert score_candidate(topic, now=NOW).breakdown["multi_source"] == score_candidate(single, now=NOW).breakdown["multi_source"]


def test_reprint_does_not_get_multi_source_bonus_v2():
    topic = _topic("reprint", "转载来源", hot=1000, merged_sources=[
        {"source_host": "a.example", "content_sha256": "a" * 64, "is_reprint": True},
        {"source_host": "b.example", "content_sha256": "b" * 64, "independent_source": False},
    ])
    single = _topic("single", "单源", hot=1000)
    assert score_candidate(topic, now=NOW).breakdown["multi_source"] == score_candidate(single, now=NOW).breakdown["multi_source"]


def test_same_content_across_hosts_gets_single_extra_source_score_v2():
    topic = _topic("dup", "跨站重复内容", hot=1000, merged_sources=[
        {"source_host": "a.example", "content_sha256": "a" * 64},
        {"source_host": "b.example", "content_sha256": "a" * 64},
    ])
    assert score_candidate(topic, now=NOW).breakdown["multi_source"] == pytest.approx(.5 * DEFAULT_WEIGHTS["multi_source"])
