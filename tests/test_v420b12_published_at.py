"""V4.2-B1.2 / 第 1 步 T-09b：发布时间缺失安全修复（F-01）。

## 这条测试防的是一个**已经在生产留下痕迹**的缺陷

`fact_checker.check()` 旧实现写的是

```python
published = str((ctx.topic or {}).get("collected_at") or "")
```

于是每条 claim 的 `source_published_at` 都等于"我们抓这个页面的时刻"。
生产库 `data/review/` 里的 3 份审核记录 **3/3** 都是这个形态——
报告读起来像"来源发布于我们抓它的那一刻"。

## 本文件锁死的六件事

1. `news.published_at = None` 时，任一 claim 的 `source_published_at` 必须是 `""`；
2. 且必须带一条 `FACT_SOURCE_TIME_MISSING`（major，不静默）；
3. **全表扫描**断言：不存在 `source_published_at == topic["collected_at"]` 的 claim；
4. 原文有时间时，`source_published_at` 必须等于**那个时间**，而不是采集时间；
5. `published_at_status != OK` 时（有时间值但来源不可靠）同样不得当作已知时间；
6. 热榜任务（无 `news`）不得凭空出现时间——宁可空着。

所有用例离线，不写生产库。
"""
from __future__ import annotations

import pytest

from content_quality import fact_checker

from _b12_helpers import (
    approved_registry,
    hotspot_topic,
    make_draft,
    make_ctx,
    news_block,
    news_topic,
)

COLLECTED = "2026-11-05T16:00:49+08:00"


def _codes(result) -> set:
    return {f.code for f in result.findings}


def _all_claims(result):
    return (result.data or {}).get("claims") or []


# ---------------------------------------------------------------- T-09b 主用例
def test_source_published_at_never_collected_at():
    """`news.published_at` 为空时，**任何** claim 都不得拿到采集时间。"""
    topic = news_topic(news=news_block(published_at="", published_at_status="MISSING"),
                       collected_at=COLLECTED)
    res = fact_checker.check(make_ctx(topic))

    claims = _all_claims(res)
    assert claims, "该草稿含具体数字，应当产生 claim（否则这条用例什么都没测到）"
    for c in claims:
        assert c["source_published_at"] == "", (
            f"claim {c['claim_id']} 的 source_published_at 应为空串，"
            f"实际 {c['source_published_at']!r}")

    # 全表扫描：不允许存在任何一条 claim 的时间等于采集时间
    offenders = [c for c in claims if c["source_published_at"] == COLLECTED]
    assert offenders == [], f"仍存在用采集时间冒充发布时间的 claim：{offenders}"


def test_source_published_at_missing_records_major_finding():
    """时间缺失必须留痕（major，不是静默通过）。"""
    topic = news_topic(news=news_block(published_at="", published_at_status="MISSING"))
    res = fact_checker.check(make_ctx(topic))
    assert "FACT_SOURCE_TIME_MISSING" in _codes(res)
    finding = next(f for f in res.findings if f.code == "FACT_SOURCE_TIME_MISSING")
    assert finding.severity == "major"
    assert "采集时间" in finding.basis or "发布时间" in finding.message


def test_source_published_at_uses_real_published_time():
    """原文有时间时，用它，不是用采集时间。"""
    published = "2026-11-05T15:51:41+08:00"
    topic = news_topic(news=news_block(published_at=published))
    res = fact_checker.check(make_ctx(topic))

    claims = _all_claims(res)
    assert claims
    for c in claims:
        assert c["source_published_at"] == published
        assert c["source_published_at"] != COLLECTED
    assert "FACT_SOURCE_TIME_MISSING" not in _codes(res)


def test_unreliable_published_time_is_not_treated_as_known():
    """有值但 `published_at_status != OK`：同样算"时间不可用"。"""
    topic = news_topic(news=news_block(
        published_at="2026-11-05T15:51:41+08:00", published_at_status="MISSING"))
    res = fact_checker.check(make_ctx(topic))
    assert "FACT_SOURCE_TIME_MISSING" in _codes(res)


def test_hotspot_task_never_gets_a_fake_publish_time():
    """热榜任务结构上没有发布时间——不能因为"必须有个时间"就填采集时间。"""
    topic = hotspot_topic(collected_at=COLLECTED)
    res = fact_checker.check(make_ctx(topic))
    claims = _all_claims(res)
    if not claims:
        pytest.skip("该热榜草稿没有可核验断言")
    for c in claims:
        assert c["source_published_at"] == ""
    # 热榜不要求"来源时间"——那是新闻任务才有的字段，对它提这条属于误杀
    assert "FACT_SOURCE_TIME_MISSING" not in _codes(res)


def test_body_evidence_carries_real_published_time():
    """依据来自正文时，`evidence_published_at` 必须是原文时间（不是采集时间）。"""
    from content_quality import source_registry as sr

    published = "2026-11-05T15:51:41+08:00"
    topic = news_topic(news=news_block(published_at=published))
    # 让草稿引用正文里的数字，从而命中 news_body 依据。
    # 正文要能进 white list，来源必须是 APPROVED（生产配置里没有来源获批，
    # 这里用测试注册表显式构造 —— **不修改生产配置**）。
    draft = make_draft(body="本次博览会共吸引参展企业 1388 家。")
    with sr.override_registry(approved_registry()):
        res = fact_checker.check(make_ctx(topic, draft=draft))
    hits = [c for c in _all_claims(res) if c.get("evidence_source") == "news_body"]
    assert hits, "正文里的 1388 应当能被定位（否则这条用例没测到 news_body 分支）"
    for c in hits:
        assert c["evidence_published_at"] == published
        assert c["evidence_published_at"] != COLLECTED
