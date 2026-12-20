"""V4.2-B1.2 测试专用的构造器（不进生产代码）。

集中在这里的目的：所有 B1.2 用例对"一条新闻任务长什么样"必须用**同一份**定义，
否则每个文件各自拼一个 dict，测出来的"口径一致"就是假的。

严格约束：
* 不联网；
* 不写生产库（用 ``tmp_path`` + 队列夹具）；
* 不伪造"真实新闻"——``SAMPLE_BODY`` 是**占位文字**，其中出现的数字是为了
  测试核验规则而刻意构造的，不声称对应任何真实事件。
"""
from __future__ import annotations

import hashlib
from typing import Any, Dict, List, Optional

def _ago(days: float) -> str:
    """相对当前时刻的 ISO 时间戳。

    夹具里写死日期的后果是"测试会随真实日期腐烂"：补丁后 ``pass_is_current``
    会重算时效，写死的 ``collected_at`` 一旦超过 7 天窗口，整条流水线在夹具层
    就被判过期 —— 表现为与代码无关的批量转红。所以统一改成相对时间。
    """
    from datetime import datetime, timedelta

    from ttauto.timeutil import get_tz, to_iso

    return to_iso(datetime.now(get_tz("Asia/Shanghai")) - timedelta(days=days))

from content_quality.models import ReviewContext
from ttauto.writer import ContentDraft

#: 占位正文（构造出来测规则的文本，**不是真实新闻**）
SAMPLE_BODY = (
    "本报记者在现场了解到，本次博览会共吸引参展企业 1388 家，"
    "意向成交额达到 4267 万元，参观人数累计 15 万人次。"
    "组委会表示，下一届展会将于明年 3 月 12 日举办。"
)

#: 真实形态的注释：以上数字仅为测试构造，不代表任何真实统计数据
#: 夹具统一使用的相对时间戳（供断言引用，不要在测试里复制字面量）
PUBLISHED_AT = _ago(1.0)
NEWS_COLLECTED_AT = _ago(0.05)
TOPIC_COLLECTED_AT = _ago(0.05)

APPROVED_BASIS = "中央级新闻网站；RSS 为站方公开发布；正文容器稳定；2026-11-05 实测 2/2 抽取成功"


def sha256_text(text: str) -> str:
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()


def news_block(*, source_key: str = "chinanews_scroll",
               source_name: str = "中国新闻网",
               original_url: str = "https://www.chinanews.com.cn/gn/2026/11-05/t.shtml",
               final_url: Optional[str] = None,
               published_at: str = PUBLISHED_AT,
               published_at_status: str = "OK",
               published_at_source: str = "rss_pubdate",
               content: str = SAMPLE_BODY,
               content_status: str = "OK",
               content_sha256: Optional[str] = None,
               is_reprint: bool = False,
               independent_source: bool = True,
               event_key: str = "e:demo-1",
               **overrides: Any) -> Dict[str, Any]:
    """构造一个字段完整的 ``payload["news"]`` 块（与 ``news.news_block()`` 同构）。"""
    body = content or ""
    block = {
        "schema": "news/1",
        "source_key": source_key,
        "source_name": source_name,
        "source_host": "chinanews.com.cn",
        "feed_url": "https://www.chinanews.com.cn/rss/scroll-news.xml",
        "original_url": original_url,
        "final_url": final_url or original_url,
        "http_status": 200,
        "published_at": published_at,
        "published_at_status": published_at_status,
        "published_at_source": published_at_source,
        "collected_at": NEWS_COLLECTED_AT,
        "title": "澜沧江－湄公河合作第十一次外长会成功举行",
        "content": body,
        "content_status": content_status,
        "content_length": len(body),
        "content_sha256": (sha256_text(body) if content_sha256 is None else content_sha256),
        "content_error": "",
        "encoding": "utf-8",
        "extractor": "xpath",
        "event_key": event_key,
        "duplicate_of": "",
        "is_reprint": bool(is_reprint),
        "independent_source": bool(independent_source),
        "fact_check_status": "",
        "fetch_error_type": "",
    }
    block.update(overrides)
    return block


def news_topic(*, title: str = "澜沧江－湄公河合作第十一次外长会成功举行",
               news: Optional[Dict[str, Any]] = None,
               collected_at: str = TOPIC_COLLECTED_AT,
               source: str = "chinanews_scroll",
               **extra: Any) -> Dict[str, Any]:
    """构造一条"新闻类选题"的 topic（``pipeline.topic_from_task`` 的等价形态）。"""
    block = news_block() if news is None else news
    topic = {
        "task_id": "t-news-1",
        "trend_id": None,
        "title": title,
        "source": source,
        "adapter_key": "news_rss",
        "source_url": str(block.get("original_url") or ""),
        "hot_value": None,
        "rank": None,
        "collected_at": collected_at,
        "extra": {"source_name": block.get("source_name") or ""},
        "merged_sources": [],
        "news": block,
    }
    topic.update(extra)
    return topic


def hotspot_topic(*, title: str = "某队以三分优势取胜",
                  source: str = "douyin_billboard_word",
                  adapter_key: str = "douyin_billboard",
                  url: str = "https://www.iesdouyin.com/web/api/v2/hotsearch/billboard/word/",
                  hot_value: int = 13884467, rank: int = 1,
                  collected_at: str = TOPIC_COLLECTED_AT,
                  **extra: Any) -> Dict[str, Any]:
    """构造一条**热榜**选题（无 ``news`` 段）—— 用于确认新逻辑完全不影响它。"""
    topic = {
        "task_id": "t-hot-1",
        "trend_id": "tr-1",
        "title": title,
        "source": source,
        "adapter_key": adapter_key,
        "source_url": url,
        "hot_value": hot_value,
        "rank": rank,
        "collected_at": collected_at,
        "extra": {},
        "merged_sources": [],
    }
    topic.update(extra)
    return topic


def approved_registry(**sources: Any) -> Dict[str, Dict[str, Any]]:
    """构造一个"已批准"的注册表（测试用）。

    只用于验证 ``SOURCE_APPROVED`` 分支的行为。**生产配置里没有任何来源被批准到
    这一级**——把某个来源批成 APPROVED 是运营决策，不是测试能替它做的。
    """
    base = {
        "chinanews_scroll": {
            "source_key": "chinanews_scroll",
            "source_name": "中国新闻网",
            "allowed_hosts": ["chinanews.com.cn"],
            "source_type": "state_media",
            "approval_status": "SOURCE_APPROVED",
            "approval_basis": APPROVED_BASIS,
            "checked_at": "2026-11-05",
            "approved_by": "test",
            "notes": "",
        },
    }
    for key, value in sources.items():
        base[key] = value
    return base


def known_registry() -> Dict[str, Dict[str, Any]]:
    reg = approved_registry()
    reg["chinanews_scroll"] = dict(reg["chinanews_scroll"],
                                   approval_status="SOURCE_KNOWN",
                                   approval_basis="", approved_by="")
    return reg


def make_draft(*, body: str = "本次博览会吸引了大量参展企业。",
               title: str = "博览会开幕",
               content_type: str = "article", **kwargs: Any) -> ContentDraft:
    return ContentDraft(content_type, title=title, body=body, **kwargs)


def make_ctx(topic: Dict[str, Any], *, draft: Optional[Any] = None,
             content_type: str = "article", mode: str = "dry_run",
             **kwargs: Any) -> ReviewContext:
    d = draft if draft is not None else make_draft(content_type=content_type)
    return ReviewContext(
        content_id=str(topic.get("task_id") or "t-1"),
        content_type=content_type,
        version=1,
        draft=d,
        topic=topic,
        mode=mode,
        **kwargs,
    )


def seed_task(queue: Any, topic: Dict[str, Any], *, status: str = "COLLECTED",
              task_id: str = "", content_type: str = "") -> Any:
    """把 topic 的字段写成一条真实任务（payload 结构与采集器一致）。"""
    tid = task_id or str(topic.get("task_id") or "t-1")
    payload = {
        "collected_at": topic.get("collected_at"),
        "hot_value": topic.get("hot_value"),
        "rank": topic.get("rank"),
        "adapter_key": topic.get("adapter_key"),
        "merged_sources": list(topic.get("merged_sources") or []),
        "extra": dict(topic.get("extra") or {}),
    }
    if topic.get("news"):
        payload["news"] = dict(topic["news"])
    task, _created = queue.create_task(
        task_type="news" if topic.get("news") else "hotspot",
        dedup_key=f"t:{tid}",
        source=str(topic.get("source") or ""),
        source_url=str(topic.get("source_url") or ""),
        trend_id=topic.get("trend_id"),
        title=str(topic.get("title") or ""),
        payload=payload,
        task_id=tid,
    )
    if status and status != "COLLECTED":
        queue.update_status(tid, status)
        task = queue.get_task(tid)
    return task


__all__ = [
    "SAMPLE_BODY", "APPROVED_BASIS", "sha256_text", "news_block", "news_topic",
    "hotspot_topic", "approved_registry", "known_registry", "make_draft",
    "make_ctx", "seed_task",
]
