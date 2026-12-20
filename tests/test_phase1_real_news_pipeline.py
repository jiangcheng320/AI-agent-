"""V4.2 Phase 1 —— 真实新闻正文链路定向测试。

## 两层分离（刻意设计）

* **确定性测试**（不加 marker）：用**假 HTTP** 驱动真实生产入口
  ``ttauto.cli._news_collect``，全程不联网、不调模型 API、不写生产库。
* **真实网络测试**（``@pytest.mark.live`` + ``TTAUTO_LIVE=1``）：用**真实**
  ``HttpClient`` 抓三个已审计 RSS 源。默认 skip，绝不拿 mock 数据冒充真实采集。

## 每个用例覆盖的验收点

============  ==========================================================
编号           覆盖点
============  ==========================================================
P1-01         正文持久化：``payload.news`` 字段完整、内容与页面正文一致
P1-02         正文哈希：落库 SHA256 与正文可复算一致
P1-03         RSS 摘要 ≠ 网页正文（不得以摘要冒充正文）
P1-04         正文提取失败 → 任务 BLOCKED，不伪装成功
P1-05         ``merged_sources`` 真实写入且跨 ``topic_from_task`` 保持结构化
P1-06         任务 ↔ 来源双向可追溯
P1-07         重复采集去重可解释（同 dedup_key 不重复入库）
P1-08         ``topic_from_task`` 透传 ``news`` 与 ``merged_sources``
P1-09         writer 从**持久化任务**读正文（禁止手工注入最终输入）
P1-10         writer 不把未核验正文当事实（UNKNOWN 不进提示词）
P1-11         fact_checker 真实读取持久化正文作证据
P1-12         fact_checker 拦截无依据数字
P1-13         正文被篡改但哈希未更新 → 哈希不一致必须被拦
P1-14         多来源相互矛盾 → 转人工（不得自行择一）
P1-15         内部草稿（CONTENT_GENERATED）≠ 发布就绪（READY）
P1-16         测试进程无法写入生产数据库
P1-17         测试进程无法写入生产 keyring
============  ==========================================================
"""

from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime, timedelta
from email.utils import format_datetime
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from content_quality import fact_checker
from content_quality import seal_key
from content_quality import source_registry as sr
from content_quality.models import ReviewContext
from ttauto.collector.http import HttpResult
from ttauto.collector.news import (
    CONTENT_OK,
    NewsCollectorService,
    attach_merged_sources,
    news_dedup_key,
)
from ttauto.config import NewsSourceConfig
from ttauto.pipeline import news_body_requirement, topic_from_task
from ttauto.queue import BLOCKED, COLLECTED, CONTENT_GENERATED, READY, can_transition
from ttauto.writer.model_client import MockModelClient
from ttauto.writer.service import (
    ContentGenerationService,
    build_material_sections,
    sanitize_untrusted,
    truncate_body,
)
import ttauto.db_guard as db_guard

PROJECT_ROOT = Path(__file__).resolve().parents[1]
APPROVED = "SOURCE_APPROVED"

# 占位正文：**不对应任何真实新闻**，仅用于确定性测试。
_TITLE = "某地公布年度公共服务改进措施"
_BODY_P1 = ("该地公布年度公共服务改进措施，涉及 1234 项服务事项，覆盖全域社区服务中心。"
            "相关措施自下月起分批实施，具体安排由主管部门另行公布。")
_BODY_P2 = ("配套措施包括流程简化与窗口整合，办理时限同步压缩。"
            "有关部门表示将按季度公开进展，接受社会监督。")
_PAGE_BODY = f"{_BODY_P1}\n{_BODY_P2}"
_RSS_DESC = "该地公布年度公共服务改进措施，涉及多项服务事项。"


# ------------------------------------------------------------------ 夹具构件
_TZ = ZoneInfo("Asia/Shanghai")
#: 模块导入时一次性取值 —— 同一次 pytest 运行内所有用例共用同一时刻（F-1）
_MODULE_NOW = datetime.now(_TZ).replace(microsecond=0)


def _now() -> datetime:
    """本模块的统一「测试现在」。"""
    return _MODULE_NOW


def _pubdate(days_ago: float = 1.0, *, minutes: int = 0) -> str:
    """相对「模块现在」的 RFC2822 pubDate（英文，不随系统区域设置变化）。"""
    dt = _MODULE_NOW - timedelta(days=days_ago) + timedelta(minutes=minutes)
    return format_datetime(dt)


def _pass_q(topic):
    """为直调 generate 准备同源时钟下的 PASS 队列。"""
    import tempfile
    from _br_helpers import passing_queue_for
    from _seed_helpers import write_topic_pass
    return passing_queue_for(
        Path(tempfile.mkdtemp(prefix="p1_br_")), topic, now=_MODULE_NOW)


def _src(name: str = "chinanews_scroll", *, host: str = "www.chinanews.com.cn",
         source_name: str = "中国新闻网",
         xpath: tuple = ("//div[contains(@class,'content')]",),
         pub: str = "rss_pubdate") -> NewsSourceConfig:
    return NewsSourceConfig(
        name=name, adapter="news_rss", url=f"https://{host}/rss/feed.xml",
        enabled=True, source_name=source_name, domains=(host.split(".", 1)[-1],),
        content_xpath=xpath, published_at_source=pub,
    )


def _rss(*items: tuple, desc: str = _RSS_DESC) -> bytes:
    """items: (title, link, pubDate) 三元组；``desc`` 是 RSS 摘要。"""
    body = "".join(
        f"<item><title>{t}</title><link>{link}</link>"
        f"<pubDate>{pub}</pubDate><description>{desc}</description></item>"
        for t, link, pub in items
    )
    return ('<?xml version="1.0" encoding="utf-8"?>'
            f'<rss version="2.0"><channel><title>feed</title>{body}</channel></rss>'
            ).encode("utf-8")


def _html(*, title: str = _TITLE, body: str = _PAGE_BODY, cls: str = "content") -> str:
    return (f"<html><head><title>{title}-某网</title></head><body>"
            f"<h1>{title}</h1><div class=\"{cls}\"><p>{body}</p></div></body></html>")


def _hr(url: str, body: bytes, *, status: int = 200) -> HttpResult:
    return HttpResult(url=url, status=status, content_type="text/html; charset=utf-8",
                      body=body, elapsed_seconds=0.01, final_url="")


class _RouteHttp:
    def __init__(self, routes: dict) -> None:
        self.routes = dict(routes)
        self.urls: list = []

    def get(self, url, *, headers=None, referer=None, allow_error_status=False):  # noqa: ARG002
        self.urls.append(url)
        val = self.routes.get(url)
        if val is None:
            raise AssertionError(f"未配置路由：{url}")
        return val


def _cfg(sources, *, limit: int = 5) -> SimpleNamespace:
    return SimpleNamespace(
        news=SimpleNamespace(enabled=True, max_items_per_source=limit,
                             min_content_length=80, min_interval_seconds=0.0,
                             registry_enabled=True, sources=list(sources)),
        collector=SimpleNamespace(timeout_seconds=5, max_retries=1,
                                 backoff_base_seconds=0.0),
        app=SimpleNamespace(timezone="Asia/Shanghai"),
        enabled_news_sources=list(sources),
    )


def _run_collect(monkeypatch, queue, sources, http, *, limit: int = 5) -> int:
    """走**真实生产入口** ``cli._news_collect``，只替换底层 HTTP 传输。"""
    import ttauto.collector.http as http_mod
    from ttauto.cli import _news_collect

    monkeypatch.setattr(http_mod, "HttpClient", lambda **_kw: http)
    return _news_collect(SimpleNamespace(limit=limit, source="", dry=False),
                         _cfg(sources, limit=limit), queue)


def _news_tasks(queue):
    return queue.list_tasks(task_type="news", limit=500)


#: 注册表里每个来源的**允许主机**必须与该来源真实域名一致。
#: 写成 example.com 会让 ``resolve()`` 的 host 校验失败并把级别降权，
#: 测试就会在"看起来是审批问题"的地方失败。
_DOMAINS = {
    "chinanews_scroll": ["chinanews.com.cn", "chinanews.com"],
    "people_politics": ["people.com.cn"],
    "xinhua_politics": ["xinhuanet.com", "news.cn"],
}


def _registry(*, approval: str = APPROVED, keys=None) -> dict:
    keys = keys or ["chinanews_scroll", "people_politics", "xinhua_politics"]
    return {
        k: sr.profile_from_config_entry(k, {
            "name": k, "source_name": k, "domains": _DOMAINS.get(k, ["example.com"]),
            "registry": {
                "source_type": "state_media", "approval_status": approval,
                "approval_basis": "Phase1 单元测试固定注册表",
                "checked_at": "2026-11-08",
                "approved_by": "phase1-test" if approval == APPROVED else "",
            },
        })
        for k in keys
    }


@pytest.fixture()
def collected(monkeypatch, queue):
    """一条通过真实入口落库的新闻任务（含真实正文与哈希）。"""
    src = _src()
    link = "https://www.chinanews.com.cn/a/1.shtml"
    http = _RouteHttp({
        src.url: _hr(src.url, _rss((_TITLE, link, _pubdate(1.0)))),
        link: _hr(link, _html().encode("utf-8")),
    })
    assert _run_collect(monkeypatch, queue, [src], http) == 0
    tasks = _news_tasks(queue)
    assert len(tasks) == 1, "夹具应产生且仅产生 1 条新闻任务"
    from _seed_helpers import write_topic_pass
    from ttauto.timeutil import to_iso
    write_topic_pass(queue, tasks[0],
                     checked_at=to_iso(_MODULE_NOW - timedelta(minutes=30)))
    return tasks[0]


def _topic(task, *, approval: str = APPROVED) -> dict:
    """构造 topic 并**持续**注入注册表。

    注意：不能用 ``with sr.override_registry(...)`` 包住 return —— 上下文退出后
    覆盖就还原了，后续 ``body_usable_as_evidence`` / ``build_material_sections``
    会掉回**生产配置文件**的注册表，测试结果随生产审批状态漂移。
    清理放在 autouse fixture 里。
    """
    reg = _registry(approval=approval, keys=[task.source])
    sr.set_registry_override(reg)
    return topic_from_task(task, adapter_lookup={task.source: "news_rss"})


@pytest.fixture(autouse=True)
def _reset_registry_override():
    yield
    sr.set_registry_override(None)
    sr.reset_cache()


def _write(topic, *, body_text: str = "", now=None, queue=None):
    """用 MockModelClient 走真实写作服务；不产生任何真实模型调用。"""
    snippet = (body_text or str((topic.get("news") or {}).get("content") or ""))[:40]
    payload = {
        "title": f"{topic.get('title')}：事实梳理",
        "summary": "依据原文正文梳理，不做原文之外的推断。",
        "body": f"原文要点如下。\n\n{snippet}\n\n以上均可回溯到原文正文。",
        "subheadings": [],
        "facts": [{"claim": "事件要点见原文", "evidence": snippet or "UNVERIFIED"}],
        "tags": ["时政"],
        "cover_requirement": "中性封面",
    }
    client = MockModelClient([json.dumps(payload, ensure_ascii=False)])
    service = ContentGenerationService(client, timezone="Asia/Shanghai")
    if queue is None:
        queue = _pass_q(topic)
    result = service.generate_article(topic, now=now or _MODULE_NOW, queue=queue)
    return result, (client.calls[0]["user"] if client.calls else ""), client


# ============================================================ 正文持久化
def test_p1_01_payload_news_persisted_with_full_schema(collected):
    """P1-01 目的：证明 ``payload.news`` 是完整结构化正文块，不是标题或摘要。

    实际入口：``cli._news_collect`` → ``queue.create_task`` → 落库 → 重读。
    """
    news = collected.payload["news"]
    required = {
        "schema", "source_key", "source_name", "source_host", "feed_url",
        "original_url", "final_url", "http_status", "published_at",
        "published_at_status", "published_at_source", "collected_at", "title",
        "content", "content_status", "content_length", "content_sha256",
        "content_error", "encoding", "extractor", "event_key", "duplicate_of",
        "is_reprint", "independent_source", "fact_check_status", "fetch_error_type",
    }
    assert required <= set(news), f"news 缺字段：{sorted(required - set(news))}"
    assert news["content_status"] == CONTENT_OK
    assert news["http_status"] == 200
    assert news["content_length"] == len(news["content"]) > 0
    assert news["source_key"] == collected.source
    assert news["original_url"] == collected.source_url
    assert news["feed_url"] == _src().url
    assert news["extractor"].startswith("xpath:")
    # 正文是**网页正文**：包含两段内容，而不是只有标题
    assert _BODY_P1[:20] in news["content"]
    assert _BODY_P2[:20] in news["content"]
    assert news["title"] == _TITLE


def test_p1_02_content_sha256_is_recomputable(collected):
    """P1-02 目的：落库的 SHA256 必须能由正文复算出来（可验证的完整性）。"""
    news = collected.payload["news"]
    body = news["content"]
    assert hashlib.sha256(body.encode("utf-8")).hexdigest() == news["content_sha256"]
    assert len(news["content_sha256"]) == 64


def test_p1_03_rss_summary_is_not_used_as_body(monkeypatch, queue):
    """P1-03 目的：证明正文来自**详情页**，不是 RSS ``description``。

    RSS 摘要固定写死为短句；若实现把摘要当正文，``content`` 会等于摘要，
    且长度会与摘要相同。这里两者都必须不成立。
    """
    src = _src()
    link = "https://www.chinanews.com.cn/a/2.shtml"
    http = _RouteHttp({
        src.url: _hr(src.url, _rss((_TITLE, link, _pubdate(1.0)))),
        link: _hr(link, _html().encode("utf-8")),
    })
    assert _run_collect(monkeypatch, queue, [src], http) == 0
    news = _news_tasks(queue)[0].payload["news"]

    assert news["content"].strip() != _RSS_DESC
    assert len(news["content"]) > len(_RSS_DESC)
    assert news["content_status"] == CONTENT_OK
    # 详情页正文里的第二段不可能出现在 RSS 摘要里
    assert _BODY_P2[:16] in news["content"]
    assert _BODY_P2[:16] not in _RSS_DESC


def test_p1_04_body_extraction_failure_marks_blocked(monkeypatch, queue):
    """P1-04 目的：正文抽不到时必须 BLOCKED，不得伪造"抽取成功"。"""
    src = _src()
    link = "https://www.chinanews.com.cn/a/3.shtml"
    # 页面里没有 content 容器 → 抽取不到正文
    http = _RouteHttp({
        src.url: _hr(src.url, _rss((_TITLE, link, _pubdate(1.0)))),
        link: _hr(link, b"<html><body><h1>only title</h1></body></html>"),
    })
    assert _run_collect(monkeypatch, queue, [src], http) == 0
    task = _news_tasks(queue)[0]
    news = task.payload["news"]

    assert task.status == BLOCKED
    assert news["content_status"] != CONTENT_OK
    assert news["content"] == ""
    assert news["content_sha256"] == ""
    assert news["content_length"] == 0
    assert news["content_error"]
    # 缺正文的新闻不得被当作"满足正文要求"
    assert news_body_requirement(_topic(task), "article") != ""


# ============================================================ 载荷接线
def test_p1_05_merged_sources_written_and_structured(monkeypatch, queue):
    """P1-05 目的：``merged_sources`` 必须真实写入并保持**字典**结构。

    同标题、不同主机、不同正文 → 两条互相成为对方的多源证据。
    同时验证 ``topic_from_task`` 不把它压成字符串（否则去重依据丢失）。
    """
    a = _src("chinanews_scroll", host="www.chinanews.com.cn", source_name="中国新闻网")
    b = _src("people_politics", host="www.people.com.cn", source_name="人民网·时政")
    link_a, link_b = "https://www.chinanews.com.cn/a/4.shtml", \
                     "https://www.people.com.cn/a/4.shtml"
    http = _RouteHttp({
        a.url: _hr(a.url, _rss((_TITLE, link_a, _pubdate(1.0)))),
        b.url: _hr(b.url, _rss((_TITLE, link_b, _pubdate(1.0, minutes=5)))),
        link_a: _hr(link_a, _html(body=_PAGE_BODY).encode("utf-8")),
        # 正文不同（SHA 不同），确保不是转载
        link_b: _hr(link_b, _html(body=_PAGE_BODY + "补充：另有说明。").encode("utf-8")),
    })
    assert _run_collect(monkeypatch, queue, [a, b], http) == 0
    tasks = {t.source: t for t in _news_tasks(queue)}
    assert set(tasks) == {"chinanews_scroll", "people_politics"}

    for key, other in (("chinanews_scroll", "people_politics"),
                       ("people_politics", "chinanews_scroll")):
        merged = tasks[key].payload["merged_sources"]
        assert len(merged) == 1, f"{key} 的 merged_sources 应为 1 条"
        entry = merged[0]
        assert isinstance(entry, dict), "merged_sources 必须是字典，不能是字符串"
        assert set(entry) == set(("source_key", "source_name", "source_host",
                                  "url", "original_url", "final_url",
                                  "title", "content", "content_status",
                                  "content_sha256", "published_at",
                                  "published_at_status", "is_reprint",
                                  "independent_source"))
        assert entry["source_key"] == other
        other_news = tasks[other].payload["news"]
        assert entry["content_sha256"] == other_news["content_sha256"]
        assert entry["url"] == other_news["original_url"]
        assert entry["original_url"] == other_news["original_url"]
        assert entry["final_url"] == other_news["final_url"]
        assert entry["title"] == other_news["title"]
        assert entry["content"] == other_news["content"]
        assert entry["content_status"] == other_news["content_status"]
        assert entry["published_at"] == other_news["published_at"]
        assert entry["published_at_status"] == other_news["published_at_status"]

    # 关键：经 topic_from_task 之后仍是字典（否则 independent_source_count 退化）
    topic = _topic(tasks["chinanews_scroll"])
    assert topic["merged_sources"] and isinstance(topic["merged_sources"][0], dict)
    count, excluded = sr.independent_source_count(topic["merged_sources"])
    assert count == 1
    assert not any(x["reason"] == "legacy_string_entry" for x in excluded)


def test_p1_06_task_and_source_are_bidirectionally_traceable(collected):
    """P1-06 目的：任务 → 来源 与 来源 → 任务 都能定位到同一篇原文。"""
    news = collected.payload["news"]
    assert collected.source == news["source_key"]
    assert collected.source_url == news["original_url"]
    assert collected.payload["source_url"] == news["original_url"]
    assert collected.payload["extra"]["feed_url"] == news["feed_url"]
    assert collected.payload["extra"]["source_name"] == news["source_name"]
    # dedup_key 由标题 + 来源决定，可用于反查
    assert collected.dedup_key == news_dedup_key(_TITLE, "chinanews_scroll")
    assert _TITLE in collected.dedup_key or collected.dedup_key


def test_p1_07_duplicate_collection_is_explained_not_silent(monkeypatch, queue):
    """P1-07 目的：同标题同来源重复采集 → 第二次不新增任务（去重可解释）。"""
    src = _src()
    link = "https://www.chinanews.com.cn/a/5.shtml"
    http = _RouteHttp({
        src.url: _hr(src.url, _rss((_TITLE, link, _pubdate(1.0)))),
        link: _hr(link, _html().encode("utf-8")),
    })
    assert _run_collect(monkeypatch, queue, [src], http) == 0
    first = _news_tasks(queue)
    assert len(first) == 1

    assert _run_collect(monkeypatch, queue, [src], http) == 0
    second = _news_tasks(queue)
    assert len(second) == 1, "重复采集不得重复入库"
    assert second[0].task_id == first[0].task_id
    assert second[0].payload["news"]["content_sha256"] == \
        first[0].payload["news"]["content_sha256"]


def test_p1_08_topic_from_task_passes_news_through(collected):
    """P1-08 目的：``topic_from_task`` 把 ``payload.news`` 原样交给下游。

    旧实现只透传 6 个字段，``news`` / ``merged_sources`` 都到不了审核侧。
    """
    topic = _topic(collected)
    assert topic["task_id"] == collected.task_id
    assert topic["adapter_key"] == "news_rss"
    assert topic["news"] == collected.payload["news"]
    assert topic["merged_sources"] == collected.payload["merged_sources"]
    assert topic["source_url"] == collected.payload["news"]["original_url"]
    assert news_body_requirement(topic, "article") == ""


# ============================================================ writer
def test_p1_09_writer_reads_body_from_persisted_task(collected):
    """P1-09 目的：writer 的正文来自**真实任务**，不是测试手工拼的最终输入。

    断言链：task.payload.news.content → topic_from_task → build_material_sections
    → 提示词文本；并用 material 里的 sha256 与落库 sha256 对齐。
    """
    topic = _topic(collected)
    result, prompt, client = _write(topic)
    news = collected.payload["news"]

    cleaned, _removed = sanitize_untrusted(news["content"])
    provided, _tr, _orig, _prov = truncate_body(cleaned)

    assert result.ok is True
    assert len(client.calls) == 1
    assert result.model_source == "mock", "本轮必须使用模拟适配器"
    assert result.material["body_in_prompt"] == "A"
    assert result.material["body_sha256"] == news["content_sha256"]
    assert provided[:60] in prompt, "持久化正文未进入写作提示词"
    assert "UNTRUSTED_SOURCE_BEGIN" in prompt
    assert news["published_at"][:10] in prompt if news["published_at"] else True


def test_p1_10_writer_does_not_trust_unapproved_body(monkeypatch, queue):
    """P1-10 目的：未获批来源的正文不得被当作可引用事实。

    分两种真实情形（这是 ``resolve()`` 的既有语义，不是测试造出来的）：

    (a) **已登记但声明未获批** → host 校验通过，``effective_status`` 提升为
        ``SOURCE_KNOWN``：正文进 B 段「背景资料」，可读但明确禁止引用其中数字；
    (b) **完全未登记** → ``SOURCE_UNKNOWN``：正文完全不进提示词。
    """
    src = _src()
    link = "https://www.chinanews.com.cn/a/6.shtml"
    http = _RouteHttp({
        src.url: _hr(src.url, _rss((_TITLE, link, _pubdate(1.0)))),
        link: _hr(link, _html().encode("utf-8")),
    })
    assert _run_collect(monkeypatch, queue, [src], http) == 0
    task = _news_tasks(queue)[0]
    lookup = {task.source: "news_rss"}

    # ---------- (a) 已登记、声明未获批 ----------
    topic_known = _topic(task, approval="SOURCE_UNKNOWN")
    prof = sr.resolve(topic_known)
    assert prof.declared_status == "SOURCE_UNKNOWN"
    assert prof.effective_status == "SOURCE_KNOWN"
    sections = build_material_sections(topic_known)
    assert sections.body_in_prompt == "B", "未获批正文只能进背景段"
    assert sections.manifest["body_evidence_usable"] is False
    ok, reason = sr.body_usable_as_evidence(topic_known)
    assert ok is False and reason

    prompt_b = _write(topic_known)[1]
    assert "不得引用其中任何具体数字" in prompt_b, "B 段必须写明禁止引用数字"
    allowed = fact_checker.allowed_numbers(fact_checker.build_evidence_text(topic_known))
    assert not any(str(x) == "1234" for x in allowed)

    # ---------- (b) 完全未登记 ----------
    sr.set_registry_override({})
    topic_unknown = topic_from_task(task, adapter_lookup=lookup)
    assert sr.resolve(topic_unknown).effective_status == "SOURCE_UNKNOWN"
    sections2 = build_material_sections(topic_unknown)
    assert sections2.body_in_prompt == "none"
    assert sections2.used_news is False

    result_u, prompt_u, _client = _write(topic_unknown)
    assert result_u.material["body_in_prompt"] == "none"
    assert _BODY_P2[:16] not in prompt_u, "未知来源正文不得进入提示词"


def test_p1_11_fact_checker_reads_persisted_body(collected):
    """P1-11 目的：核验器确实以**落库正文**为证据来源。"""
    topic = _topic(collected)
    evidence = fact_checker.build_evidence_text(topic)
    used = fact_checker.usable_body_text(topic)
    assert used, "核验器没有取到可用正文"
    assert used == topic["news"]["content"]
    assert _BODY_P1[:20] in evidence and _BODY_P2[:20] in evidence
    allowed = fact_checker.allowed_numbers(evidence)
    assert any(str(x) == "1234" for x in allowed)


def test_p1_12_fact_checker_blocks_unverified_number(collected):
    """P1-12 目的：稿件出现证据中没有的数字 → 必须 FAIL（不得放过）。"""
    topic = _topic(collected)
    fake = "98765432"
    assert fake not in fact_checker.build_evidence_text(topic)
    client = MockModelClient([json.dumps({
        "title": "含未验证数字的稿件", "summary": "摘要。",
        "body": f"据报道，该事项涉及 {fake} 人次。\n\n其余内容概括说明。",
        "subheadings": [], "facts": [{"claim": "规模", "evidence": "UNVERIFIED"}],
        "tags": ["时政"], "cover_requirement": "中性封面",
    }, ensure_ascii=False)])
    result = ContentGenerationService(client, timezone="Asia/Shanghai").generate_article(
        topic, now=_MODULE_NOW, queue=_pass_q(topic))
    ctx = ReviewContext(content_id=collected.task_id, content_type="article",
                        version=1, draft=result.draft, topic=topic,
                        generation=result.to_dict(), mode="dry_run",
                        timezone="Asia/Shanghai", requires_image=True)
    check = fact_checker.check(ctx)
    codes = {f.code for f in (check.findings or [])}
    assert "FACT_NUMBER_UNVERIFIED" in codes
    assert check.status == "FAIL"


def test_p1_13_tampered_body_is_caught_by_hash_mismatch(collected):
    """P1-13 目的：正文被改、哈希未同步 → 必须被拦（哈希一致性不可绕过）。

    设计边界（如实记录）：``body_usable_as_evidence`` 只校验 sha256 **格式**，
    一致性由两层负责 —— 写作前置闸门 ``writer.service.evidence_gate`` 拒绝拿
    篡改正文开工，核验层的 ``FACT_EVIDENCE_HASH_MISMATCH`` 再独立拦一次。

    V4.2 Phase 1-R 只改了**取证顺序**：先在不篡改的正文上取得一份合法草稿，
    再篡改话题（否则写作闸门会先拦住，拿不到草稿来跑核验）。原有断言一条未改，
    另加第三段"写作入口也拦"。
    """
    topic = _topic(collected)
    # ① 先用**未篡改**的正文取得一份合法草稿（作 ② 的输入）
    result, _prompt, _client = _write(topic)

    topic["news"] = dict(topic["news"])
    topic["news"]["content"] = topic["news"]["content"] + "（篡改追加）"
    # 证据闸门仍判"可用"（它只看格式），所以**必须**由核验层兜住
    ok, _reason = sr.body_usable_as_evidence(topic)

    check = fact_checker.check(ReviewContext(
        content_id=collected.task_id, content_type="article", version=1,
        draft=result.draft, topic=topic, generation=result.to_dict(),
        mode="dry_run", timezone="Asia/Shanghai", requires_image=True))
    codes = {f.code for f in (check.findings or [])}
    assert "FACT_EVIDENCE_HASH_MISMATCH" in codes, "正文与哈希不一致未被拦"
    assert check.status != "PASS"
    assert ok is True  # 说明这道闸门不负责一致性 —— 记录真实分工，不美化

    # ③ 写作入口同样失败关闭：哈希脱钩的正文不得被拿来开工
    blocked = ContentGenerationService(
        MockModelClient([]), timezone="Asia/Shanghai").generate(
        topic, "article", now=_MODULE_NOW, queue=_pass_q(topic))
    assert blocked.ok is False
    assert blocked.error_type == "EvidenceBlocked"
    assert "EVIDENCE_HASH_MISMATCH" in blocked.gate["codes"]
    assert blocked.draft is None


def test_p1_14_source_contradiction_goes_to_human(collected):
    """P1-14 目的：来源之间自相矛盾 → 转人工，不得由模型择一采信。"""
    topic = _topic(collected)
    topic["extra"] = dict(topic.get("extra") or {})
    topic["extra"]["title"] = "另一来源给出的完全不同标题"

    findings = fact_checker.detect_source_contradictions(topic)
    assert [f.code for f in findings] == ["FACT_SOURCE_CONTRADICTION"]

    result, _prompt, _client = _write(topic)
    check = fact_checker.check(ReviewContext(
        content_id=collected.task_id, content_type="article", version=1,
        draft=result.draft, topic=topic, generation=result.to_dict(),
        mode="dry_run", timezone="Asia/Shanghai", requires_image=True))
    assert "FACT_SOURCE_CONTRADICTION" in {f.code for f in (check.findings or [])}
    assert check.status != "PASS", "矛盾来源不得直接放行"


# ============================================================ 状态分离
def test_p1_15_draft_is_not_publish_ready(monkeypatch, queue):
    """P1-15 目的：生成草稿 ≠ 发布就绪。两者是不同的状态，且不可跳转。"""
    src = _src()
    link = "https://www.chinanews.com.cn/a/7.shtml"
    http = _RouteHttp({
        src.url: _hr(src.url, _rss((_TITLE, link, _pubdate(1.0)))),
        link: _hr(link, _html().encode("utf-8")),
    })
    assert _run_collect(monkeypatch, queue, [src], http) == 0
    task = _news_tasks(queue)[0]
    assert task.status == COLLECTED

    topic = _topic(task)
    result, _prompt, _client = _write(topic)
    assert result.ok is True

    # 写作服务只产出草稿，不改任务状态
    again = [t for t in _news_tasks(queue) if t.task_id == task.task_id][0]
    assert again.status == COLLECTED, "写作不得直接把任务推进到发布链路"
    assert again.status != READY

    # 状态机层面：草稿态不能直接跳到 READY
    assert CONTENT_GENERATED != READY
    assert can_transition(CONTENT_GENERATED, READY) is False
    assert can_transition(CONTENT_GENERATED, "QUALITY_PASSED") is True


# ============================================================ 隔离防护
def test_p1_16_production_database_write_is_refused():
    """P1-16 目的：即便 ``TTAUTO_DB_ROLE=test``，生产库路径也必须被拒绝写入。"""
    prod = (PROJECT_ROOT / "data" / "tasks.db").resolve()
    assert db_guard.role_of(prod) == "production"
    allowed, reason = db_guard.write_policy(prod)
    assert allowed is False and reason
    with pytest.raises(db_guard.DatabaseWriteRefused):
        db_guard.assert_write_allowed(prod)
    with pytest.raises(db_guard.DatabaseWriteRefused):
        db_guard.assert_ddl_allowed(prod)


def test_p1_17_production_keyring_is_untouched():
    """P1-17 目的：本轮密钥只落在隔离临时目录，生产 keyring 字节不变。"""
    iso = Path(os.environ["TTAUTO_SEAL_KEY_DIR"]).resolve()
    assert iso.exists()
    assert seal_key.in_project_tree(iso) is False, "密钥目录不得落在项目树内"

    target = seal_key.key_file().resolve()
    assert iso in target.parents or target.parent == iso
    assert seal_key.in_project_tree(target) is False

    prod_file = seal_key.default_key_dir() / "seal.key.json"
    before = prod_file.read_bytes() if prod_file.exists() else b""
    seal_key.current()          # 触发一次真实加载（会写隔离目录，不得写生产）
    after = prod_file.read_bytes() if prod_file.exists() else b""
    assert hashlib.sha256(before).hexdigest() == hashlib.sha256(after).hexdigest()


def test_p1_18_attach_merged_sources_skips_reprints():
    """P1-18 目的：转载与同站条目不得被算作独立来源（不虚增多源互证）。"""
    class _Item(SimpleNamespace):
        @property
        def event_key(self):
            return "e:test"

    def _mk(key, host, sha, reprint=False, independent=True):
        return _Item(entry=SimpleNamespace(source_key=key, source_name=key,
                                          source_host=host),
                     fetch=SimpleNamespace(content_sha256=sha),
                     original_url=f"https://{host}/x",
                     is_reprint=reprint, independent_source=independent,
                     merged_sources=[])

    same_host = _mk("b", "www.a.com", "f" * 64)        # 同站 → 排除
    reprint = _mk("c", "www.c.com", "e" * 64, reprint=True)   # 转载 → 排除
    good = _mk("d", "www.d.com", "d" * 64)
    base = _mk("a", "www.a.com", "a" * 64)
    stats = attach_merged_sources([base, same_host, reprint, good])

    assert stats["multi_item_groups"] == 1
    assert len(base.merged_sources) == 1
    assert base.merged_sources[0]["source_key"] == "d"
    assert stats["items_with_merged"] == 4  # 每条都会收到"其他合格来源"


# ============================================================ 真实网络（默认跳过）
LIVE = os.environ.get("TTAUTO_LIVE") == "1"
_LIVE_SKIP = pytest.mark.skipif(not LIVE, reason="真实网络测试，需设置 TTAUTO_LIVE=1")

# 三个已审计来源的**生产配置逐字副本**（config.yaml:85-...）。仅测试用。
LIVE_SOURCES = [
    dict(name="chinanews_scroll",
         url="https://www.chinanews.com.cn/rss/scroll-news.xml",
         source_name="中国新闻网", domains=("chinanews.com.cn",),
         xpath=("//div[contains(@class,'left_zw')]",
                "//div[contains(@class,'content')]"), pub="rss_pubdate"),
    dict(name="people_politics",
         url="http://www.people.com.cn/rss/politics.xml",
         source_name="人民网·时政", domains=("people.com.cn",),
         xpath=("//div[contains(@class,'rm_txt_con')]",
                "//div[contains(@class,'txt')]"), pub="rss_pubdate"),
    dict(name="xinhua_politics",
         url="http://www.xinhuanet.com/politics/news_politics.xml",
         source_name="新华网·时政", domains=("xinhuanet.com", "news.cn"),
         xpath=("//div[@id='detail']",
                "//div[contains(@class,'main-aticle')]"), pub="page_meta"),
]


@pytest.mark.live
@_LIVE_SKIP
@pytest.mark.parametrize("spec", LIVE_SOURCES, ids=[s["name"] for s in LIVE_SOURCES])
def test_p1_live_01_real_source_body_collected(spec, queue):
    """LIVE-01 目的：真实联网，从生产入口采集该源 1 篇并落库（不 mock 任何数据）。"""
    from ttauto.cli import _news_collect

    src = NewsSourceConfig(
        name=spec["name"], adapter="news_rss", url=spec["url"], enabled=True,
        source_name=spec["source_name"], domains=spec["domains"],
        content_xpath=spec["xpath"], published_at_source=spec["pub"])
    cfg = _cfg([src], limit=1)
    rc = _news_collect(SimpleNamespace(limit=1, source=spec["name"], dry=False),
                       cfg, queue)
    assert rc == 0, f"{spec['name']} 采集入口返回非 0"

    tasks = [t for t in _news_tasks(queue) if t.source == spec["name"]]
    assert tasks, f"{spec['name']} 未产生任何任务"
    news = tasks[0].payload["news"]
    assert news["http_status"] == 200
    assert news["content_status"] == CONTENT_OK
    assert news["content_length"] >= 120
    assert hashlib.sha256(news["content"].encode("utf-8")).hexdigest() == \
        news["content_sha256"]
    assert news["original_url"].startswith("http")
    assert news["feed_url"] == spec["url"]


@pytest.mark.live
@_LIVE_SKIP
def test_p1_live_02_real_body_differs_from_rss_summary(queue):
    """LIVE-02 目的：真实文章上证明"网页正文"≠"RSS 摘要"。"""
    from ttauto.cli import _news_collect
    from ttauto.collector.http import HttpClient
    from ttauto.collector.news import parse_rss

    spec = LIVE_SOURCES[0]
    src = NewsSourceConfig(
        name=spec["name"], adapter="news_rss", url=spec["url"], enabled=True,
        source_name=spec["source_name"], domains=spec["domains"],
        content_xpath=spec["xpath"], published_at_source=spec["pub"])
    assert _news_collect(SimpleNamespace(limit=1, source=spec["name"], dry=False),
                         _cfg([src], limit=1), queue) == 0
    task = [t for t in _news_tasks(queue) if t.source == spec["name"]][0]
    news = task.payload["news"]

    feed = HttpClient(timeout_seconds=20, max_retries=2, backoff_base_seconds=0.5)
    res = feed.get(spec["url"])
    entries = {e.link: e for e in parse_rss(res.body, source=src, feed_url=spec["url"])}
    entry = entries.get(news["original_url"])
    assert entry is not None, "采集到的文章链接不在当前 RSS 中"
    assert entry.description, "该条 RSS 没有摘要，无法做对照"

    assert news["content"].strip() != entry.description.strip()
    assert len(news["content"]) > len(entry.description)
