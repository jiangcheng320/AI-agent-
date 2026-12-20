"""V4.2-B1 公开新闻正文采集专项测试（18 项）。

覆盖指令 §三（采集实现）、§四（来源质量与证据管理）、§六（受控入库）、
§七（18 项测试要求）的全部要求。

**所有 fixture 均为 FIXTURE / MOCK —— 非真实采集。**
真实采集统计只来自 ``.workbuddy/tmp/b1_real_sources.py`` 的输出
（见 ``reports/V4.2-B1_SOURCE_VALIDATION.md``），不从这里推断。

安全边界：不联网、不发布、不启动调度、不写生产库。
"""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
from types import SimpleNamespace

import pytest
import requests

from ttauto.collector.errors import SourceFetchError
from ttauto.collector.http import HttpClient, HttpResult
from ttauto.collector.news import (
    CONTENT_OK,
    CONTENT_TOO_SHORT,
    CONTENT_UNAVAILABLE,
    PUB_FROM_PAGE_META,
    PUB_FROM_RSS,
    PUB_MISSING,
    PUB_OK,
    NewsCollectorService,
    discover_reprints,
    extract_article,
    news_dedup_key,
    parse_pub_date,
    parse_rss,
)
from ttauto.config import NewsSourceConfig
from ttauto.queue import BLOCKED, COLLECTED, InvalidTransitionError, READY

PROJECT_ROOT = Path(__file__).resolve().parents[1]

# 足够长的正文（> min_length=80），内容为**测试用占位文字**，不对应任何真实新闻
_PARA1 = "这是一段用于测试正文抽取的占位文字，不涉及任何真实事件与真实人物。" * 3
_PARA2 = "第二段同样是占位文字，用于验证多段落拼接与正文哈希的可复算性。" * 3
_TITLE = "某地公布年度公共服务改进措施"


# ------------------------------------------------------------------ 夹具构件
def _src(name: str = "chinanews_scroll", *,
         host: str = "www.chinanews.com.cn",
         xpath: tuple = ("//div[contains(@class,'content')]",),
         pub: str = "rss_pubdate",
         source_name: str = "中国新闻网") -> NewsSourceConfig:
    return NewsSourceConfig(
        name=name, adapter="news_rss", url=f"https://{host}/rss/feed.xml",
        enabled=True, source_name=source_name, domains=(host.split(".", 1)[-1],),
        content_xpath=xpath, published_at_source=pub,
    )


def _rss(*items: tuple) -> bytes:
    """items: (title, link, pubDate) 三元组。"""
    body = "".join(
        f"<item><title>{t}</title><link>{link}</link>"
        f"<pubDate>{pub}</pubDate><description>摘要</description></item>"
        for t, link, pub in items
    )
    return (
        '<?xml version="1.0" encoding="utf-8"?>'
        f'<rss version="2.0"><channel><title>feed</title>{body}</channel></rss>'
    ).encode("utf-8")


def _html(*, title: str = _TITLE, body: str = "", published: str = "",
          cls: str = "content", extra: str = "") -> str:
    head = "<head>"
    if published:
        head += (f'<meta property="article:published_time" content="{published}">')
    head += f"<title>{title}-中新网</title></head>"
    div = f'<div class="{cls}"><p>{_PARA1}</p><p>{_PARA2}</p>{body}</div>'
    return f"<html>{head}<body><h1>{title}</h1>{extra}{div}</body></html>"


def _hr(url: str, body: bytes, *, status: int = 200,
        ctype: str = "text/html; charset=utf-8", final: str = "") -> HttpResult:
    return HttpResult(url=url, status=status, content_type=ctype, body=body,
                      elapsed_seconds=0.01, final_url=final)


class _RouteHttp:
    """按 URL 路由的假 HTTP：用于服务层测试（不联网）。"""

    def __init__(self, routes: dict) -> None:
        self.routes = dict(routes)
        self.urls: list = []

    def get(self, url, *, headers=None, referer=None,
            allow_error_status: bool = False):   # noqa: ARG002 - 签名需含该参数
        self.urls.append(url)
        val = self.routes.get(url)
        if val is None:
            raise SourceFetchError(f"未配置路由：{url}")
        if isinstance(val, BaseException):
            raise val
        return val


class _Resp:
    """带 ``url`` 字段的响应假件（用于验证重定向后的 final_url）。"""

    def __init__(self, *, status: int = 200, body: bytes = b"",
                 ctype: str = "text/html; charset=utf-8", url: str = "") -> None:
        self.status_code = status
        self.content = body
        self.headers = {"Content-Type": ctype}
        self.url = url


def _service(http, *, min_length: int = 80) -> NewsCollectorService:
    return NewsCollectorService(
        http=http, timezone="Asia/Shanghai", min_content_length=min_length,
        min_interval_seconds=0.0, sleeper=lambda _s: None)


def _cfg(sources, *, limit: int = 5) -> SimpleNamespace:
    return SimpleNamespace(
        news=SimpleNamespace(enabled=True, max_items_per_source=limit,
                             min_content_length=80, min_interval_seconds=0.0),
        collector=SimpleNamespace(timeout_seconds=5, max_retries=2,
                                  backoff_base_seconds=0.0),
        app=SimpleNamespace(timezone="Asia/Shanghai"),
        enabled_news_sources=list(sources),
    )


def _run_collect(monkeypatch, queue, sources, http, *, limit: int = 5) -> int:
    """走真实 CLI 入库函数 ``cli._news_collect``（唯一受控入口）。"""
    import ttauto.collector.http as http_mod
    from ttauto.cli import _news_collect

    monkeypatch.setattr(http_mod, "HttpClient", lambda **_kw: http)
    args = SimpleNamespace(limit=limit, source="", dry=False)
    return _news_collect(args, _cfg(sources, limit=limit), queue)


def _news_tasks(queue):
    return queue.list_tasks(task_type="news", limit=500)


# ============================================================ §三 采集实现
def test_v420b1_parse_rss_basic():
    """1) 正常 RSS 解析：条目数、标题去站点后缀、链接、pubDate 原文。"""
    src = _src()
    xml = _rss(
        ("某地公布年度公共服务改进措施-中新网", "https://www.chinanews.com.cn/a/1.shtml",
         "Thu, 5 Nov 2026 15:34:48 +0800"),
        ("第二条测试新闻标题_中新网", "https://www.chinanews.com.cn/a/2.shtml",
         "Thu, 5 Nov 2026 16:00:00 +0800"),
    )
    entries = parse_rss(xml, source=src, feed_url=src.url)

    assert len(entries) == 2
    assert entries[0].title == "某地公布年度公共服务改进措施"          # 站点尾巴被削掉
    assert entries[0].link == "https://www.chinanews.com.cn/a/1.shtml"
    assert entries[0].pub_date_raw == "Thu, 5 Nov 2026 15:34:48 +0800"
    assert entries[0].source_key == "chinanews_scroll"
    assert entries[0].source_host == "www.chinanews.com.cn"
    assert entries[0].published_at == "2026-11-05T15:34:48+08:00"


def test_v420b1_article_ok_with_recomputable_hash():
    """2) 正文抽取成功：状态 OK、长度达标、SHA256 可由 content 复算。"""
    src = _src()
    res = extract_article(_html(published="2026-11-05 15:34:48"),
                          source=src, min_length=80,
                          published_at_source="page_meta")

    assert res.ok is True
    assert res.content_status == CONTENT_OK
    assert res.content_length == len(res.content)
    assert res.content_length >= 80
    assert res.content_sha256 == hashlib.sha256(res.content.encode("utf-8")).hexdigest()
    assert res.extractor.startswith("xpath:")
    assert _PARA1[:20] in res.content and _PARA2[:20] in res.content


def test_v420b1_content_missing_marks_blocked(monkeypatch, queue):
    """3) 正文缺失：UNAVAILABLE，入库即 BLOCKED，不产生"成功记录"。"""
    src = _src(xpath=("//div[@class='not-exist']",))
    link = "https://www.chinanews.com.cn/a/empty.shtml"
    http = _RouteHttp({
        src.url: _hr(src.url, _rss((_TITLE, link, "Thu, 5 Nov 2026 15:34:48 +0800"))),
        link: _hr(link, _html().encode("utf-8")),
    })

    _run_collect(monkeypatch, queue, [src], http)

    tasks = _news_tasks(queue)
    assert len(tasks) == 1
    assert tasks[0].status == BLOCKED
    news = tasks[0].payload["news"]
    assert news["content_status"] == CONTENT_UNAVAILABLE
    assert news["content_sha256"] == ""
    assert news["content_length"] == 0
    assert "正文" in (tasks[0].last_error or "") or "不可用" in (tasks[0].last_error or "")


def test_v420b1_published_at_missing_is_missing_status():
    """4) 发布时间取不到：published_at is None 且状态为 MISSING。"""
    src = _src(pub="page_meta")
    res = extract_article(_html(), source=src, min_length=80,
                          published_at_source="page_meta")

    assert res.published_at == ""
    assert res.published_at_status == PUB_MISSING
    assert res.ok is True          # 正文可用但时间不可知 —— 两件事分开判定


def test_v420b1_published_at_not_overwritten_by_collected_at():
    """5) 发布时间 ≠ 采集时间，且 published_at 不被 collected_at 覆盖。"""
    src = _src()
    link = "https://www.chinanews.com.cn/a/1.shtml"
    http = _RouteHttp({
        src.url: _hr(src.url, _rss((_TITLE, link, "Thu, 5 Nov 2026 15:34:48 +0800"))),
        link: _hr(link, _html().encode("utf-8")),
    })

    result = _service(http).collect([src], limit=1)
    assert len(result.items) == 1
    block = result.items[0].news_block()

    assert block["published_at"] == "2026-11-05T15:34:48+08:00"
    assert block["published_at_source"] == PUB_FROM_RSS
    assert block["collected_at"].startswith("20")
    assert block["collected_at"] != block["published_at"]
    # 采集时间远晚于（测试运行时的当前时间）2026-11-05 15:34:48
    assert block["collected_at"] > block["published_at"]


# ==================================================== §三.9 异常与失败语义
def test_v420b1_http_404_no_retry_records_status(fake_session_cls, sleep_recorder):
    """6) 详情页 404：不重试、记录真实状态码、正文不可用。"""
    src = _src()
    link = "https://www.chinanews.com.cn/a/404.shtml"
    session = fake_session_cls([
        _Resp(status=200, body=_rss((_TITLE, link, "Thu, 5 Nov 2026 15:34:48 +0800"))),
        _Resp(status=404, body=b"not found"),
    ])
    http = HttpClient(max_retries=2, backoff_base_seconds=0.0,
                      session=session, sleeper=sleep_recorder)

    result = _service(http).collect([src], limit=1)

    assert len(result.items) == 1
    fetch = result.items[0].fetch
    assert fetch.http_status == 404
    assert http.last_attempts == 1                       # 404 不可重试
    assert fetch.content_status == CONTENT_UNAVAILABLE
    assert fetch.content == "" and fetch.content_sha256 == ""
    assert fetch.error_type == "HTTP404"


def test_v420b1_http_500_retries_to_limit(fake_session_cls, sleep_recorder):
    """7) 详情页 500：按 max_retries 重试到上限，最终仍记录 500 而非"成功"。"""
    src = _src()
    link = "https://www.chinanews.com.cn/a/500.shtml"
    session = fake_session_cls([
        _Resp(status=200, body=_rss((_TITLE, link, "Thu, 5 Nov 2026 15:34:48 +0800"))),
        _Resp(status=500, body=b"boom"),
    ])
    http = HttpClient(max_retries=2, backoff_base_seconds=0.0,
                      session=session, sleeper=sleep_recorder)

    result = _service(http).collect([src], limit=1)

    assert http.last_attempts == 3                       # max_retries + 1
    fetch = result.items[0].fetch
    assert fetch.http_status == 500
    assert fetch.content_status == CONTENT_UNAVAILABLE
    assert fetch.error_type == "HTTP500"


def test_v420b1_timeout_records_source_fetch_error(fake_session_cls, sleep_recorder):
    """8) 网络超时：重试后抛 SourceFetchError，错误类型落进载荷，不谎报成功。"""
    src = _src()
    link = "https://www.chinanews.com.cn/a/slow.shtml"
    session = fake_session_cls([
        _Resp(status=200, body=_rss((_TITLE, link, "Thu, 5 Nov 2026 15:34:48 +0800"))),
        requests.exceptions.Timeout("timed out"),
    ])
    http = HttpClient(max_retries=1, backoff_base_seconds=0.0,
                      session=session, sleeper=sleep_recorder)

    result = _service(http).collect([src], limit=1)

    fetch = result.items[0].fetch
    assert http.last_attempts > 1                        # 确实重试过
    assert fetch.error_type == "SourceFetchError"
    assert "超时" in fetch.error
    assert fetch.content_status == CONTENT_UNAVAILABLE


def test_v420b1_retry_exhausted_attempts_equal_max_plus_one(
        fake_session_cls, sleep_recorder):
    """9) 重试耗尽：attempts == max_retries + 1（不无限重试）。"""
    src = _src()
    link = "https://www.chinanews.com.cn/a/dead.shtml"
    session = fake_session_cls([
        _Resp(status=200, body=_rss((_TITLE, link, "Thu, 5 Nov 2026 15:34:48 +0800"))),
        requests.exceptions.ConnectionError("refused"),
    ])
    http = HttpClient(max_retries=3, backoff_base_seconds=0.0,
                      session=session, sleeper=sleep_recorder)

    _service(http).collect([src], limit=1)

    assert http.last_attempts == 4                       # 3 + 1


# ==================================================== §四 来源质量与证据管理
def test_v420b1_same_content_two_sources_both_kept(monkeypatch, queue):
    """10) 同正文不同来源：标记转载，**两条任务都保留**（不丢来源）。"""
    src_a = _src("chinanews_scroll", host="www.chinanews.com.cn")
    src_b = _src("people_politics", host="www.people.com.cn",
                 source_name="人民网·时政")
    link_a = "https://www.chinanews.com.cn/a/1.shtml"
    link_b = "https://www.people.com.cn/n1/1.html"
    page = _html().encode("utf-8")       # 两个站点返回完全相同的正文
    http = _RouteHttp({
        src_a.url: _hr(src_a.url, _rss((_TITLE, link_a, "Thu, 5 Nov 2026 15:34:48 +0800"))),
        src_b.url: _hr(src_b.url, _rss((_TITLE, link_b, "Thu, 5 Nov 2026 15:40:00 +0800"))),
        link_a: _hr(link_a, page),
        link_b: _hr(link_b, page),
    })

    _run_collect(monkeypatch, queue, [src_a, src_b], http)

    tasks = _news_tasks(queue)
    assert len(tasks) == 2, "两家来源各占一条任务，不得因去重丢掉任何一条"
    assert {t.source for t in tasks} == {"chinanews_scroll", "people_politics"}

    blocks = {t.source: t.payload["news"] for t in tasks}
    assert blocks["chinanews_scroll"]["is_reprint"] is False
    assert blocks["people_politics"]["is_reprint"] is True
    assert blocks["people_politics"]["duplicate_of"] == link_a
    assert blocks["people_politics"]["independent_source"] is False
    assert blocks["chinanews_scroll"]["independent_source"] is True
    # 去重键含来源：两条 key 必须不同，否则第二条会被 UNIQUE 索引吞掉
    assert tasks[0].dedup_key != tasks[1].dedup_key


def test_v420b1_redirect_final_url_recorded(fake_session_cls, sleep_recorder):
    """11) 重定向：final_url 被记录，且与 original_url 不同。"""
    src = _src()
    link = "https://www.chinanews.com.cn/a/moved.shtml"
    final = "https://www.chinanews.com.cn/a/2026/11-05/1.shtml"
    session = fake_session_cls([
        _Resp(status=200, body=_rss((_TITLE, link, "Thu, 5 Nov 2026 15:34:48 +0800"))),
        _Resp(status=200, body=_html().encode("utf-8"), url=final),
    ])
    http = HttpClient(max_retries=0, backoff_base_seconds=0.0,
                      session=session, sleeper=sleep_recorder)

    block = _service(http).collect([src], limit=1).items[0].news_block()

    assert block["original_url"] == link
    assert block["final_url"] == final
    assert block["final_url"] != block["original_url"]


def test_v420b1_content_change_detected_by_sha():
    """12) 同一地址两次抓取正文变化：content_sha256 必须能识别出来。"""
    src = _src()
    first = extract_article(_html(), source=src, min_length=80)
    changed = _html(body=f"<p>{'追加的更新内容，用于改变正文哈希。' * 6}</p>")
    second = extract_article(changed, source=src, min_length=80)

    assert first.ok and second.ok
    assert first.content_sha256 and second.content_sha256
    assert first.content_sha256 != second.content_sha256


def test_v420b1_same_host_not_independent():
    """13) 同一站点不同栏目：不算独立来源（不得伪装成两个来源）。"""
    src = _src("chinanews_scroll", host="www.chinanews.com.cn")
    src2 = _src("chinanews_cj", host="www.chinanews.com.cn")
    link1 = "https://www.chinanews.com.cn/a/1.shtml"
    link2 = "https://www.chinanews.com.cn/b/2.shtml"
    http = _RouteHttp({
        src.url: _hr(src.url, _rss(("第一个栏目稿", link1, "Thu, 5 Nov 2026 15:34:48 +0800"))),
        src2.url: _hr(src2.url, _rss(("第二个栏目稿", link2, "Thu, 5 Nov 2026 15:40:00 +0800"))),
        link1: _hr(link1, _html().encode("utf-8")),
        link2: _hr(link2, _html().encode("utf-8")),      # 同 host + 同正文
    })

    result = _service(http).collect([src, src2], limit=1)

    assert len(result.items) == 2, "两条都必须保留，只做标记"
    assert all(i.independent_source is False for i in result.items)
    assert sum(1 for i in result.items if i.is_reprint) == 1


def test_v420b1_gb18030_page_decoded(fake_session_cls, sleep_recorder):
    """14) 编码异常：GB18030 页面正确解码，正文可读、状态 OK。"""
    src = _src()
    link = "https://www.chinanews.com.cn/a/gbk.shtml"
    page = _html().encode("gb18030")
    session = fake_session_cls([
        _Resp(status=200, body=_rss((_TITLE, link, "Thu, 5 Nov 2026 15:34:48 +0800"))),
        _Resp(status=200, body=page, ctype="text/html; charset=gb2312"),
    ])
    http = HttpClient(max_retries=0, backoff_base_seconds=0.0,
                      session=session, sleeper=sleep_recorder)

    item = _service(http).collect([src], limit=1).items[0]

    assert item.fetch.content_status == CONTENT_OK
    assert "占位文字" in item.fetch.content           # 正确解码，不是乱码
    assert "\ufffd" not in item.fetch.content


def test_v420b1_malformed_html_no_crash():
    """15) 畸形 HTML：不抛未捕获异常，落 UNAVAILABLE 并留下原因。"""
    src = _src()
    res = extract_article("<html><body><div class='content'><p>短", source=src,
                          min_length=80)
    assert res.content_status in (CONTENT_UNAVAILABLE, CONTENT_TOO_SHORT)
    assert res.ok is False
    assert res.error_type

    garbage = extract_article("<<<not html at all>>>", source=src, min_length=80)
    assert garbage.ok is False
    assert garbage.content_status == CONTENT_UNAVAILABLE


# ================================================ §六 受控入库与发布闸门
def test_v420b1_failed_fetch_creates_no_ok_record(monkeypatch, queue):
    """16) 采集失败不产生成功记录：库里不存在 content_status=OK 的新闻。"""
    src = _src(xpath=("//div[@class='not-exist']",))
    link = "https://www.chinanews.com.cn/a/x.shtml"
    http = _RouteHttp({
        src.url: _hr(src.url, _rss((_TITLE, link, "Thu, 5 Nov 2026 15:34:48 +0800"))),
        link: _hr(link, _html().encode("utf-8")),
    })

    _run_collect(monkeypatch, queue, [src], http)

    tasks = _news_tasks(queue)
    assert tasks, "失败也要留下痕迹"
    assert all(t.status == BLOCKED for t in tasks)
    assert not [t for t in tasks
                if (t.payload.get("news") or {}).get("content_status") == CONTENT_OK]


def test_v420b1_unreviewed_news_cannot_go_ready(monkeypatch, queue):
    """17) 未完成审核的新闻不能进 READY：COLLECTED → READY 属非法转换。"""
    src = _src()
    link = "https://www.chinanews.com.cn/a/1.shtml"
    http = _RouteHttp({
        src.url: _hr(src.url, _rss((_TITLE, link, "Thu, 5 Nov 2026 15:34:48 +0800"))),
        link: _hr(link, _html().encode("utf-8")),
    })

    _run_collect(monkeypatch, queue, [src], http)

    task = _news_tasks(queue)[0]
    assert task.status == COLLECTED
    assert task.task_type == "news"
    assert task.content_type is None
    with pytest.raises(InvalidTransitionError):
        queue.update_status(task.task_id, READY)


def test_v420b1_production_files_untouched(monkeypatch, queue):
    """18) 生产库 / 密钥隔离：整个采集流程跑完，生产文件 SHA256 不变。"""
    from content_quality import seal_key

    prod_db = PROJECT_ROOT / "data" / "tasks.db"
    prod_key = seal_key.default_key_dir() / "seal.key.json"

    def _sig(p: Path) -> str:
        if not p.is_file():
            return "MISSING"
        return hashlib.sha256(p.read_bytes()).hexdigest()

    before = (_sig(prod_db), _sig(prod_key))

    src = _src()
    link = "https://www.chinanews.com.cn/a/1.shtml"
    http = _RouteHttp({
        src.url: _hr(src.url, _rss((_TITLE, link, "Thu, 5 Nov 2026 15:34:48 +0800"))),
        link: _hr(link, _html().encode("utf-8")),
    })
    _run_collect(monkeypatch, queue, [src], http)
    assert _news_tasks(queue), "采集应当写进了临时库"

    after = (_sig(prod_db), _sig(prod_key))
    assert before == after, "采集流程不得写出 tmp 目录之外"

    # 测试会话已把密钥目录钉到临时位置，不得落在项目树内
    assert seal_key.in_project_tree(seal_key.key_file()) is False
    assert os.environ.get("TTAUTO_DB_ROLE") == "test"


# ------------------------------------------------------------------ 补充断言
def test_v420b1_dedup_key_includes_source():
    """去重键含来源：同一标题不同来源得到不同 key（审计 B-03 的直接修复）。"""
    a = news_dedup_key("同一事件的标题", "chinanews_scroll")
    b = news_dedup_key("同一事件的标题", "people_politics")
    assert a != b
    assert a.startswith("n:") and len(a) == len("n:") + 40


def test_v420b1_parse_pub_date_never_guesses():
    """只有日期时补 00:00 而不是 12:00；无法解析一律返回空串。"""
    assert parse_pub_date("2025-06-05") == "2025-06-05T00:00:00+08:00"
    assert parse_pub_date("") == ""
    assert parse_pub_date("昨天下午") == ""
    assert parse_pub_date("2026年11月05日 15:34") == "2026-11-05T15:34:00+08:00"


def test_v420b1_discover_reprints_keeps_order():
    """转载标记指向首个同正文记录的原始链接，而不是自引用。"""
    src = _src()
    entries = parse_rss(
        _rss((_TITLE, "https://www.chinanews.com.cn/a/1.shtml", ""),
             (_TITLE, "https://www.people.com.cn/b/2.html", "")),
        source=src, feed_url=src.url)
    from ttauto.collector.news import ArticleFetch, NewsItem

    payload = ArticleFetch(
        ok=True, content_status=CONTENT_OK, content="同一段正文" * 30,
        content_length=180,
        content_sha256=hashlib.sha256(("同一段正文" * 30).encode()).hexdigest(),
        published_at="2026-11-05T15:34:48+08:00", published_at_status=PUB_OK,
        published_at_source=PUB_FROM_PAGE_META)
    items = [NewsItem(entry=e, fetch=payload, collected_at="2026-11-05T16:00:00+08:00")
             for e in entries]
    discover_reprints(items)

    assert items[0].is_reprint is False
    assert items[1].is_reprint is True
    assert items[1].duplicate_of == entries[0].link
    assert items[1].duplicate_of != entries[1].link
