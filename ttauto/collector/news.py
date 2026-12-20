"""公开新闻正文采集（V4.2-B1）。

## 这个模块解决什么问题

V4.2-B 审计（`reports/V420B_PREP_AUDIT.md` B-01）确认：系统此前**从未抓取过
任何一篇新闻正文**，写作与核验的唯一材料是热榜标题。于是模型只能就一个
20 字标题写 600–1200 字，具体数字一律被判"编造"。

本模块补上"原文正文 + 原文发布时间 + 原始/最终 URL + 正文哈希"这四样东西，
并**只做采集**：不改写作提示词、不进 fact_checker 证据、不进 official 证据库。

## 三条硬规则（每条都对应一个曾经的缺陷）

1. **`published_at` 只能来自原文**。取不到就 `None` + `MISSING`，
   绝不用 `collected_at` 顶替 —— 审计 B-07 就是这么错的。
2. **正文拿不到就是 `UNAVAILABLE`**，不允许"只有标题也宣称已获取正文"。
3. **同一事件的不同来源必须分别入库**。去重键含 `source_key`，
   转载用 `content_sha256` 识别并标记，但**不删除**。

## 为什么存纯文本而不是原始 HTML

指令要求最小化存储。正文纯文本约为原始 HTML 的 1/8，且可复算 SHA256；
原始 HTML 不入库，抓取失败时只把状态码与片段放进 `content_error` 便于排查。
"""
from __future__ import annotations

import hashlib
import logging
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone as dt_timezone
from email.utils import parsedate_to_datetime
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

from ..config import NewsSourceConfig
from ..timeutil import now_iso
from .errors import CollectorError, SourceFetchError, SourceParseError
from .http import HttpClient, HttpResult

logger = logging.getLogger("ttauto.collector.news")

SCHEMA_VERSION = "news/1"
ADAPTER_KEY = "news_rss"

#: 正文状态
CONTENT_OK = "OK"
CONTENT_UNAVAILABLE = "UNAVAILABLE"
CONTENT_TOO_SHORT = "TOO_SHORT"

#: 发布时间状态
PUB_OK = "OK"
PUB_MISSING = "MISSING"

#: 发布时间取法
PUB_FROM_RSS = "rss_pubdate"
PUB_FROM_PAGE_META = "page_meta"
PUB_FROM_PAGE_REGEX = "page_regex"
PUB_FROM_NONE = "none"

#: 可重试的 HTTP 状态（与 HttpClient 保持一致）
RETRYABLE_STATUS = frozenset({408, 429, 500, 502, 503, 504})

#: 正文里必须剔除的样板行（不是正文，且会污染数字核验）
_BOILERPLATE = (
    re.compile(r"^责任编辑[：:].*$"),
    re.compile(r"^编辑[：:].*$"),
    re.compile(r"^原标题[：:].*$"),
    re.compile(r"^来源[：:].*$"),
    re.compile(r"^分享到[：:]?.*$"),
    re.compile(r"^【?纠错】?.*$"),
    re.compile(r"^扫二维码.*$"),
    re.compile(r"^相关新闻.*$"),
    re.compile(r"^返回顶部$"),
    re.compile(r"^\[?打印\]?.*$"),
)

_WS = re.compile(r"[ \t\u00a0\u3000]+")

#: 页面可见时间的候选格式（只在确定是"时间区"时才用，见 `_page_datetime`）
_PAGE_TIME_PATTERNS: Tuple[Tuple[re.Pattern, str], ...] = (
    (re.compile(r"(20\d{2})年(\d{1,2})月(\d{1,2})日\s*(\d{1,2})[:：](\d{2})"), "cjk"),
    (re.compile(r"(20\d{2})-(\d{1,2})-(\d{1,2})[ T](\d{1,2}):(\d{2}):(\d{2})"), "iso6"),
    (re.compile(r"(20\d{2})-(\d{1,2})-(\d{1,2})[ T](\d{1,2}):(\d{2})(?!:)"), "iso5"),
    (re.compile(r"(20\d{2})/(\d{1,2})/(\d{1,2})\s+(\d{1,2}):(\d{2})"), "slash"),
)

#: 页面里可能承载发布时间的 meta 名
_PUB_META_KEYS = frozenset({
    "pubdate", "publishdate", "publish_date", "article:published_time",
    "og:release_date", "weibo:article:create_at", "contentpublisheddate",
    "dcterms.created", "date",
})

#: 时间区候选容器（class/id 命中即视为"时间区"）
_TIME_CONTAINER_HINT = re.compile(r"(time|date|pub|info|source|origin)", re.I)


class NewsError(CollectorError):
    """新闻采集错误基类。"""


class NewsFeedError(NewsError):
    """RSS 取回或解析失败。"""


# --------------------------------------------------------------- 时间解析
def _tz(tz_name: str) -> dt_timezone:
    """把 ``Asia/Shanghai`` 之类固定成 +08:00。

    这里**不做完整 tzdata 查询**：本项目所有来源都在 +08:00，用固定偏移
    比引入 ``zoneinfo`` 依赖更可靠（Windows 上 tzdata 常常缺失）。
    """
    return dt_timezone(timedelta(hours=8))


def parse_pub_date(raw: Any, *, timezone: str = "Asia/Shanghai") -> str:
    """把各种写法的发布时间转成 ISO 8601；**无法确定就返回空串**。

    支持：RFC822（``Thu, 5 Nov 2026 15:34:48 +0800``）、``2026-11-05 15:34:48``、
    ``2026-11-05``、``2026年11月05日 15:34``。

    只有日期的输入会被补成 **当日 00:00**，并在调用方记录的
    ``published_at_source`` 上体现精度差异 —— 这是有意的：日期级精度的
    RSS 无法给出时刻，补 12:00 才是编造。
    """
    text = str(raw or "").strip()
    if not text:
        return ""
    tz = _tz(timezone)

    # 1) RFC822 / RFC2822（RSS 的 pubDate 标准写法）
    if "," in text and any(m in text for m in ("Jan", "Feb", "Mar", "Apr", "May",
                                               "Jun", "Jul", "Aug", "Sep", "Oct",
                                               "Nov", "Dec")):
        try:
            dt = parsedate_to_datetime(text)
        except (TypeError, ValueError):
            dt = None
        if dt is not None:
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=tz)
            return dt.astimezone(tz).isoformat(timespec="seconds")

    # 2) 带时刻的 ISO / 中文
    for pat, kind in _PAGE_TIME_PATTERNS:
        m = pat.search(text)
        if not m:
            continue
        g = [int(x) for x in m.groups()]
        try:
            if kind in ("cjk", "slash", "iso5"):
                y, mo, d, hh, mi = g[0], g[1], g[2], g[3], g[4]
                ss = 0
            else:
                y, mo, d, hh, mi, ss = g[0], g[1], g[2], g[3], g[4], g[5]
            return datetime(y, mo, d, hh, mi, ss, tzinfo=tz).isoformat(timespec="seconds")
        except ValueError:
            continue

    # 3) 只有日期
    m = re.search(r"(20\d{2})[-/年](\d{1,2})[-/月](\d{1,2})", text)
    if m:
        try:
            return datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)),
                            tzinfo=tz).isoformat(timespec="seconds")
        except ValueError:
            return ""
    return ""


# --------------------------------------------------------------- 数据结构
@dataclass(frozen=True)
class NewsEntry:
    """RSS 里的一条（尚未抓详情页）。"""

    source_key: str
    source_name: str
    feed_url: str
    source_host: str
    title: str
    link: str
    pub_date_raw: str = ""
    description: str = ""
    #: 列表侧时间（如央视 JSONP 的 ``focus_date``），**只作留痕对照**，
    #: 不参与 ``published_at`` 判定——原文时间只认 RSS pubDate 或详情页。
    list_time_raw: str = ""

    @property
    def published_at(self) -> str:
        return parse_pub_date(self.pub_date_raw)


@dataclass
class ArticleFetch:
    """详情页抓取 + 正文抽取的结果。"""

    ok: bool = False
    http_status: int = 0
    final_url: str = ""
    title: str = ""
    content: str = ""
    content_status: str = CONTENT_UNAVAILABLE
    content_sha256: str = ""
    content_length: int = 0
    published_at: str = ""
    published_at_status: str = PUB_MISSING
    published_at_source: str = ""
    extractor: str = ""
    encoding: str = ""
    error_type: str = ""
    error: str = ""
    #: 页面 meta 声明的来源（如转载稿的「新华网」）。只由央视路径填写，
    #: 写入 ``news`` 块留痕，**不**进 ``extra``，不参与准入判定。
    origin_source_raw: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "ok": self.ok,
            "http_status": self.http_status,
            "final_url": self.final_url,
            "title": self.title,
            "content_status": self.content_status,
            "content_sha256": self.content_sha256,
            "content_length": self.content_length,
            "published_at": self.published_at or None,
            "published_at_status": self.published_at_status,
            "published_at_source": self.published_at_source,
            "extractor": self.extractor,
            "encoding": self.encoding,
            "error_type": self.error_type,
            "error": self.error,
        }


@dataclass
class NewsItem:
    """一条已落地的新闻（= 一个待入库任务）。"""

    entry: NewsEntry
    fetch: ArticleFetch
    collected_at: str = ""
    is_reprint: bool = False
    duplicate_of: Optional[str] = None
    independent_source: bool = True
    fact_check_status: str = "NOT_REVIEWED"
    #: 同一事件上**其他独立来源**（不含自身）。V4.2 Phase 1 接线。
    #:
    #: 在此之前的真实状况：``NewsItem.to_payload()`` 从来不写这个字段，
    #: 而 ``pipeline.topic_from_task()`` 会读 ``payload["merged_sources"]``
    #: 并透传给 ``topic_gate`` 的"多源互证"检查 —— 也就是说新闻链路上
    #: 这一项**永远是空列表**，恒判 ``SINGLE``。
    #:
    #: 口径与热榜 ``CollectorService._merge_dedup()`` 保持一致：
    #: **只记其他来源，不含自身**；同 host 不算第二个独立来源；
    #: 转载（``is_reprint``）与 ``independent_source=False`` 一律排除。
    #: 元素是**字典**而不是字符串：``source_registry.independent_source_count()``
    #: 只有在拿到 ``source_host`` / ``content_sha256`` 时才能按 host 与正文哈希
    #: 去重；只给名字会退化成 ``legacy_string_entry``，等于没有去重依据。
    merged_sources: List[Dict[str, Any]] = field(default_factory=list)

    @property
    def title(self) -> str:
        return self.fetch.title or self.entry.title

    @property
    def original_url(self) -> str:
        return self.entry.link

    @property
    def published_at(self) -> Optional[str]:
        return self.fetch.published_at or None

    @property
    def event_key(self) -> str:
        return event_key(self.title)

    def news_block(self) -> Dict[str, Any]:
        """写入 ``payload_json["news"]`` 的完整结构（字段见 DESIGN §二 D1）。"""
        f = self.fetch
        block = {
            "schema": SCHEMA_VERSION,
            "source_key": self.entry.source_key,
            "source_name": self.entry.source_name,
            "source_host": self.entry.source_host,
            "feed_url": self.entry.feed_url,
            "original_url": self.original_url,
            "final_url": f.final_url or self.original_url,
            "http_status": int(f.http_status),
            "published_at": self.published_at,
            "published_at_status": f.published_at_status,
            "published_at_source": f.published_at_source,
            "collected_at": self.collected_at,
            "title": self.title,
            "content": f.content,
            "content_status": f.content_status,
            "content_length": int(f.content_length),
            "content_sha256": f.content_sha256,
            "content_error": f.error,
            "encoding": f.encoding,
            "extractor": f.extractor,
            "event_key": self.event_key,
            "duplicate_of": self.duplicate_of,
            "is_reprint": bool(self.is_reprint),
            "independent_source": bool(self.independent_source),
            "fact_check_status": self.fact_check_status,
            "fetch_error_type": f.error_type,
        }
        if self.entry.list_time_raw:
            # 只有列表提供了时间才写，保持既有 news_rss 载荷字段不变
            block["list_time_raw"] = self.entry.list_time_raw
        if f.origin_source_raw:
            # 同样：只有央视路径填了才写，保持既有 news_rss 载荷字段不变
            block["origin_source_raw"] = f.origin_source_raw
        return block

    def to_payload(self) -> Dict[str, Any]:
        """任务载荷。``source_url`` 用原始链接，``collected_at`` 用本系统时间。"""
        return {
            "title": self.title,
            "source": self.entry.source_key,
            "adapter_key": ADAPTER_KEY,
            "source_url": self.original_url,
            "trend_id": None,
            "hot_value": None,
            "rank": None,
            "collected_at": self.collected_at,
            "extra": {
                "feed_url": self.entry.feed_url,
                "source_name": self.entry.source_name,
                "content_status": self.fetch.content_status,
            },
            # V4.2 Phase 1：多源互证证据随任务一起落库。
            # 没有这一行，``topic_from_task()`` 读到的永远是 ``[]``。
            "merged_sources": [dict(x) for x in self.merged_sources],
            "news": self.news_block(),
        }


# --------------------------------------------------------------- 去重与分组
def normalize_title(title: str) -> str:
    """与热榜去重保持同一口径：去空白与标点，英文小写。"""
    if not title:
        return ""
    text = re.sub(r"\s+", "", str(title))
    kept = [ch for ch in text if ch.isalnum()]
    return ("".join(kept).lower() or text.lower())


def strip_site_suffix(title: str, source_name: str = "") -> str:
    """去掉标题尾部的站点后缀（``-中新网`` / ``--时政--人民网`` / ``_新华网``）。

    只削明显是站点名的尾巴，且削完不能短于 6 字——否则会把真标题削没。
    """
    text = str(title or "").strip()
    if not text:
        return ""
    for sep in (" - ", "-", "--", "_", "｜|", "|"):
        if sep in text:
            head = text.split(sep)[0].strip()
            tail = text.split(sep, 1)[1].strip()
            if len(head) >= 6 and (source_name and source_name.split("·")[0] in tail
                                   or any(k in tail for k in
                                          ("网", "报", "新闻", "时政", "频道", "客户端"))):
                return head
    return text


def news_dedup_key(title: str, source_key: str) -> str:
    """新闻去重键：**标题 + 来源**。

    审计 B-03 的成因就是只按标题去重：两家媒体报同一事件时，第二条任务因
    ``ux_tasks_dedup_key`` 被直接丢弃，来源信息永久消失。把 ``source_key``
    并进键后每个来源各占一条任务，谁说了什么全部保留。
    """
    basis = f"{normalize_title(title)}|{source_key}"
    digest = hashlib.sha1(basis.encode("utf-8")).hexdigest()
    return f"n:{digest[:40]}"


def event_key(title: str) -> str:
    """事件分组键（同事件跨来源）。**本阶段只存不用**，供 B2 聚类使用。"""
    basis = normalize_title(title)
    if not basis:
        return ""
    return "e:" + hashlib.sha1(basis.encode("utf-8")).hexdigest()[:40]


def discover_reprints(items: Sequence[NewsItem]) -> None:
    """就地标记转载与非独立来源。

    判定口径（DESIGN §二 D3）：``independent_source`` 要求
    **主机名不同 且 正文哈希不同**。同站不同栏目不算独立；同正文不同站
    是转载，同样不算独立，但**两条都保留**，只做标记。
    """
    seen: Dict[str, NewsItem] = {}
    for it in items:
        sha = it.fetch.content_sha256
        if not sha:
            continue
        first = seen.get(sha)
        if first is None:
            seen[sha] = it
            continue
        it.is_reprint = True
        # 指向"首个同正文记录"的原始链接：这个值在入库前就已知，
        # 不需要等 task_id 生成后再回头改写载荷（回写会成为新的不一致来源）。
        it.duplicate_of = first.original_url
        it.independent_source = False
    # 同主机（不同栏目）也算非独立
    hosts: Dict[Tuple[str, str], int] = {}
    for it in items:
        key = (it.entry.source_host, it.fetch.content_sha256 or it.original_url)
        hosts[key] = hosts.get(key, 0) + 1
    for it in items:
        if it.entry.source_host and it.fetch.content_sha256:
            same_host = [o for o in items
                         if o.entry.source_host == it.entry.source_host
                         and o.fetch.content_sha256 == it.fetch.content_sha256]
            if len(same_host) > 1:
                it.independent_source = False


#: ``merged_sources`` 单个来源条目的字段。全部是**采集器可自证**的值，
#: 不含任何模型派生字段 —— 下游要用它做"是否为独立来源"的判定，
#: 一旦混进可伪造的字段就等于把证据链交给被审对象自己填。
MERGED_SOURCE_FIELDS: Tuple[str, ...] = (
    "source_key", "source_name", "source_host", "url",
    "original_url", "final_url",
    "title", "content", "content_status", "content_sha256",
    "published_at", "published_at_status",
    "is_reprint", "independent_source",
)


def _attr(obj: Any, name: str, default: Any = "") -> Any:
    if obj is None:
        return default
    try:
        value = getattr(obj, name, default)
    except Exception:
        return default
    return default if value is None else value


def _merged_entry(item: "NewsItem") -> Dict[str, Any]:
    """把一条新闻压成 ``merged_sources`` 里的单个条目。

    V4.2 Phase 1-S.3：条目必须带上采集器可自证的正文与发布时间，
    下游才能按 ``body_usable_as_evidence`` 决定是否把该来源纳入核验。
    所有字段仍只来自 ``NewsItem`` / ``ArticleFetch``，不含模型派生值。
    缺字段时写空（失败关闭），不得用采集时间或标题顶替正文。
    """
    entry = _attr(item, "entry", None) or None
    fetch = _attr(item, "fetch", None) or None
    url = _attr(item, "original_url", "") or _attr(entry, "link", "")
    title = _attr(item, "title", "") or _attr(fetch, "title", "") or _attr(entry, "title", "")
    published_at = _attr(fetch, "published_at", "") or _attr(item, "published_at", "")
    return {
        "source_key": _attr(entry, "source_key", ""),
        "source_name": _attr(entry, "source_name", ""),
        "source_host": _attr(entry, "source_host", ""),
        "url": url,
        "original_url": url,
        "final_url": _attr(fetch, "final_url", "") or url,
        "title": title,
        "content": _attr(fetch, "content", "") or "",
        "content_status": _attr(fetch, "content_status", "") or "",
        "content_sha256": _attr(fetch, "content_sha256", "") or "",
        "published_at": published_at or None,
        "published_at_status": _attr(fetch, "published_at_status", "") or "",
        "is_reprint": bool(_attr(item, "is_reprint", False)),
        "independent_source": bool(_attr(item, "independent_source", True)),
    }


def attach_merged_sources(items: Sequence["NewsItem"]) -> Dict[str, int]:
    """就地填充每条的 ``merged_sources``：同一事件上的**其他独立来源**。

    必须在 :func:`discover_reprints` **之后**调用 —— 转载与"非独立来源"
    的标记是排除依据，先算后标会把转载稿当成第二来源。

    分组键用现成的 :func:`event_key`（归一化标题哈希），**不引入新的聚类模块**：
    本函数只负责把一个已经存在的字段填上，不新建任何状态机或存储结构。

    返回统计信息（供报告与 CLI 展示），不返回条目列表——调用方要的条目
    已经在 ``items`` 里被就地写好了。

    ## 已知局限（如实记录，不在本轮解决）

    ``event_key`` 是**标题哈希**，标题措辞不同就分不到一组。两家媒体
    报道同一事件而标题不同时，这里得不到互证 —— 真正的语义聚类属
    后续阶段，本轮不实现。
    """
    groups: Dict[str, List["NewsItem"]] = {}
    for it in items:
        key = it.event_key
        if key:
            groups.setdefault(key, []).append(it)

    groups_multi = 0
    with_merged = 0
    for group in groups.values():
        if len(group) > 1:
            groups_multi += 1
        for it in group:
            others: List[Dict[str, Any]] = []
            for other in group:
                if other is it:
                    continue
                # 转载 / 非独立来源不能拿来互证
                if other.is_reprint or not other.independent_source:
                    continue
                # 同 host 不算第二个来源（同一家媒体的不同栏目入口）
                if (other.entry.source_host
                        and other.entry.source_host == it.entry.source_host):
                    continue
                # 正文哈希相同 = 同一篇稿子的副本，不是独立来源
                if (other.fetch.content_sha256
                        and other.fetch.content_sha256 == it.fetch.content_sha256):
                    continue
                others.append(_merged_entry(other))
            it.merged_sources = others
            if others:
                with_merged += 1
    return {
        "items": len(items),
        "event_groups": len(groups),
        "multi_item_groups": groups_multi,
        "items_with_merged": with_merged,
    }


# --------------------------------------------------------------- RSS 解析
def _text(el: Any) -> str:
    if el is None:
        return ""
    return re.sub(r"\s+", " ", "".join(el.itertext())).strip()


def parse_rss(xml_bytes: bytes, *, source: NewsSourceConfig,
              feed_url: str = "") -> List[NewsEntry]:
    """解析 RSS 2.0 / RDF / Atom 的条目列表。

    失败必须抛错（:class:`NewsFeedError`）——返回空列表会把"源挂了"
    伪装成"今天没有新闻"。
    """
    if not xml_bytes:
        raise NewsFeedError(f"[{source.name}] RSS 响应为空")
    try:
        from lxml import etree
    except ImportError as exc:                      # pragma: no cover
        raise NewsFeedError("缺少 lxml，无法解析 RSS") from exc
    try:
        root = etree.fromstring(xml_bytes, parser=etree.XMLParser(
            recover=True, resolve_entities=False, no_network=True))
    except Exception as exc:                        # noqa: BLE001
        raise NewsFeedError(
            f"[{source.name}] RSS 解析失败：{type(exc).__name__}: {exc}") from exc
    if root is None:
        raise NewsFeedError(f"[{source.name}] RSS 解析失败：根节点为空")

    items = root.findall(".//item")
    if not items:
        # Atom
        ns = {"a": "http://www.w3.org/2005/Atom"}
        items = root.findall(".//a:entry", ns)

    if not items:
        raise SourceParseError(f"[{source.name}] RSS 中没有任何 item/entry")

    host = ""
    try:
        from urllib.parse import urlparse
        host = (urlparse(feed_url or source.url).hostname or "").lower()
    except ValueError:
        host = ""

    out: List[NewsEntry] = []
    for node in items:
        title = _text(node.find("title")) or _text(node.find("{http://www.w3.org/2005/Atom}title"))
        link = ""
        link_el = node.find("link")
        if link_el is not None:
            link = (link_el.text or "").strip() or (link_el.get("href") or "").strip()
        if not link:
            for le in node.findall("{http://www.w3.org/2005/Atom}link"):
                if (le.get("rel") or "alternate") == "alternate":
                    link = (le.get("href") or "").strip()
                    break
        pub = (_text(node.find("pubDate"))
               or _text(node.find("{http://purl.org/dc/elements/1.1/}date"))
               or _text(node.find("{http://www.w3.org/2005/Atom}published"))
               or _text(node.find("{http://www.w3.org/2005/Atom}updated")))
        desc = (_text(node.find("description"))
                or _text(node.find("{http://www.w3.org/2005/Atom}summary")))
        title = strip_site_suffix(title, source.source_name)
        if not title or not link:
            continue
        if not link.lower().startswith(("http://", "https://")):
            continue
        out.append(NewsEntry(
            source_key=source.name,
            source_name=source.source_name or source.name,
            feed_url=feed_url or source.url,
            source_host=host,
            title=title,
            link=link,
            pub_date_raw=pub,
            description=desc[:400],
        ))
    if not out:
        raise SourceParseError(f"[{source.name}] RSS 所有条目都缺标题或链接")
    return out


# --------------------------------------------------------------- 正文抽取
def clean_content(raw_text: str) -> str:
    """清洗正文：统一换行、去行内多余空白、剔除样板行。

    **不做的三件事**（做了就是篡改）：
    不改写标点、不删除数字、不合并段落——正文哈希必须能被第三方复算。
    """
    text = str(raw_text or "").replace("\r\n", "\n").replace("\r", "\n")
    lines: List[str] = []
    for line in text.split("\n"):
        s = _WS.sub(" ", line).strip()
        if not s:
            continue
        if any(p.match(s) for p in _BOILERPLATE):
            continue
        if len(s) <= 4 and not re.search(r"[\u4e00-\u9fa5]{2,}", s):
            continue
        lines.append(s)
    return "\n".join(lines)


def _decode(raw: bytes, declared: str = "") -> Tuple[str, str]:
    """按 declared → utf-8 → gb18030 顺序解码；返回 (text, encoding)。"""
    cands: List[str] = []
    if declared:
        cands.append(declared)
    cands += ["utf-8", "gb18030"]
    for enc in cands:
        try:
            return raw.decode(enc), enc
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("utf-8", errors="replace"), "utf-8/replace"


def _page_datetime(doc: Any) -> Tuple[str, str]:
    """从页面取发布时间；返回 ``(iso, source)``，取不到返回 ``("", "")``。

    顺序：meta → 时间区容器内的可见文本 → 全页"唯一"命中。
    **多个不同时间同时出现时返回空**（宁可 MISSING，也不猜）。
    """
    for m in doc.xpath("//meta"):
        key = (m.get("name") or m.get("property") or m.get("itemprop") or "").lower()
        if key in _PUB_META_KEYS:
            val = parse_pub_date(m.get("content") or "")
            if val:
                return val, PUB_FROM_PAGE_META

    # 时间区容器
    hits: List[str] = []
    for el in doc.xpath("//*[@class or @id]"):
        ident = f"{el.get('class') or ''} {el.get('id') or ''}"
        if not _TIME_CONTAINER_HINT.search(ident):
            continue
        txt = _text(el)
        if len(txt) > 200:          # 太长说明不是时间区，是正文
            continue
        val = parse_pub_date(txt)
        if val:
            hits.append(val)
    if len(set(hits)) == 1:
        return hits[0], PUB_FROM_PAGE_REGEX
    if len(set(hits)) > 1:
        return "", ""

    # 全页唯一命中
    body = _text(doc)
    found = {parse_pub_date(m.group(0)) for m in
             re.finditer(r"20\d{2}[-/年]\d{1,2}[-/月]\d{1,2}日?(?:[ T]\d{1,2}:\d{2}(?::\d{2})?)?",
                         body[:20000])}
    found.discard("")
    if len(found) == 1:
        return found.pop(), PUB_FROM_PAGE_REGEX
    return "", ""


def extract_article(html_text: str, *, source: NewsSourceConfig,
                    min_length: int = 120,
                    published_at_source: str = "") -> ArticleFetch:
    """从详情页 HTML 抽取标题、正文、发布时间。

    任何一个环节失败都以**明确状态**返回，不抛未捕获异常：
    采集失败可以，谎报成功不行。
    """
    mode = (published_at_source or source.published_at_source or PUB_FROM_RSS).lower()
    res = ArticleFetch(published_at_source=mode if mode != PUB_FROM_NONE else "")
    if not html_text:
        res.error_type = "EmptyHtml"
        res.error = "详情页内容为空"
        return res

    try:
        from lxml import html as lxml_html
        doc = lxml_html.fromstring(html_text)
    except Exception as exc:                        # noqa: BLE001
        res.error_type = "HtmlParseError"
        res.error = f"HTML 解析失败：{type(exc).__name__}: {exc}"
        return res

    # 标题
    title = ""
    for xp in ("//meta[@property='og:title']/@content", "//h1//text()",
               "//title/text()"):
        got = doc.xpath(xp)
        if got:
            title = re.sub(r"\s+", " ", str(got[0])).strip()
            if title:
                break
    res.title = strip_site_suffix(title, source.source_name)

    # 正文：按配置的 XPath 顺序尝试，取**第一条命中**（配置顺序优先，同一条
    # XPath 内取文档顺序第一个有有效段落的节点）。不再取最长：外层容器（如
    # chinanews 的 div.content）往往把「相关推荐/精选」标题也包进来，取最长
    # 会把推荐里的数字带进事实白名单。
    best_text, best_xp = "", ""
    for xp in (source.content_xpath or ()):
        try:
            nodes = doc.xpath(xp)
        except Exception:                           # noqa: BLE001 - 非法 XPath 跳过
            continue
        for node in nodes:
            ps = node.xpath(".//p") or [node]
            chunk = "\n".join(
                p.text_content() for p in ps
                if len((p.text_content() or "").strip()) > 10)
            cleaned = clean_content(chunk)
            if cleaned:
                best_text, best_xp = cleaned, xp
                break
        if best_text:
            break
    res.content = best_text
    res.extractor = f"xpath:{best_xp}" if best_xp else ""
    res.content_length = len(best_text)
    if best_text:
        res.content_sha256 = hashlib.sha256(best_text.encode("utf-8")).hexdigest()

    if not best_text:
        res.content_status = CONTENT_UNAVAILABLE
        res.error_type = res.error_type or "ContentNotFound"
        res.error = res.error or "所有正文 XPath 均未命中有效段落"
    elif len(best_text) < max(1, int(min_length)):
        res.content_status = CONTENT_TOO_SHORT
        res.error_type = "ContentTooShort"
        res.error = f"正文仅 {len(best_text)} 字，低于阈值 {min_length}"
    else:
        res.content_status = CONTENT_OK
        res.ok = True

    # 发布时间
    if mode == PUB_FROM_NONE:
        res.published_at, res.published_at_source = "", PUB_FROM_NONE
    else:
        val, src = _page_datetime(doc)
        if val:
            # 保留真实取法（meta / 时间区正则），不要统一写成配置里的模式：
            # "配置说要从页面取" 和 "这次到底从哪取的" 是两件事，
            # 后者才是复核时要看的东西。
            res.published_at, res.published_at_source = val, src
    res.published_at_status = PUB_OK if res.published_at else PUB_MISSING
    if not res.published_at:
        res.published_at = ""
        res.published_at_status = PUB_MISSING
    return res


# --------------------------------------------------------------- 采集服务
@dataclass
class NewsSourceOutcome:
    name: str
    adapter: str
    feed_url: str
    ok: bool = False
    entry_count: int = 0
    article_ok: int = 0
    article_failed: int = 0
    error_type: str = ""
    error: str = ""
    http_status: int = 0
    elapsed_seconds: float = 0.0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "name": self.name, "adapter": self.adapter, "feed_url": self.feed_url,
            "status": "OK" if self.ok else "FAILED",
            "entry_count": self.entry_count,
            "article_ok": self.article_ok, "article_failed": self.article_failed,
            "http_status": self.http_status,
            "error_type": self.error_type, "error": self.error,
            "elapsed_seconds": round(self.elapsed_seconds, 3),
        }


@dataclass
class NewsCollectResult:
    items: List[NewsItem] = field(default_factory=list)
    outcomes: List[NewsSourceOutcome] = field(default_factory=list)
    started_at: str = ""
    finished_at: str = ""
    #: ``attach_merged_sources()`` 的统计（V4.2 Phase 1）。
    #: 记录"这次采集有没有产生互证"，避免只看到一个总数无法复核。
    merged_stats: Dict[str, int] = field(default_factory=dict)

    @property
    def any_success(self) -> bool:
        return any(o.ok for o in self.outcomes)

    def stats(self) -> Dict[str, Any]:
        return {
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "sources": [o.to_dict() for o in self.outcomes],
            "articles": len(self.items),
            "content_ok": sum(1 for i in self.items
                              if i.fetch.content_status == CONTENT_OK),
            "published_at_ok": sum(1 for i in self.items
                                   if i.fetch.published_at_status == PUB_OK),
            "reprints": sum(1 for i in self.items if i.is_reprint),
            "independent": sum(1 for i in self.items if i.independent_source),
            "merged": dict(self.merged_stats),
        }


class NewsCollectorService:
    """按来源抓 RSS → 抓详情页 → 抽正文 → 产出 :class:`NewsItem`。

    限流是**同源串行 + 最小间隔**：每个来源前一条详情页抓完，等
    ``min_interval_seconds`` 再抓下一条。不用并发是有意的——目标是
    "不被封"，不是"跑得快"。
    """

    def __init__(self, *, http: HttpClient, timezone: str = "Asia/Shanghai",
                 min_content_length: int = 120,
                 min_interval_seconds: float = 0.0,
                 sleeper: Callable[[float], None] = time.sleep) -> None:
        self.http = http
        self.timezone = timezone
        self.min_content_length = int(min_content_length)
        self.min_interval_seconds = max(0.0, float(min_interval_seconds))
        self.sleeper = sleeper

    # ------------------------------------------------------------------
    def _fetch(self, url: str) -> Tuple[Optional[HttpResult], str, str]:
        """取一个 URL；HTTP 错误码也返回（不抛），网络错误返回错误信息。"""
        try:
            res = self.http.get(url, allow_error_status=True) if self._supports_flag() \
                else self.http.get(url)
            return res, "", ""
        except SourceFetchError as exc:
            return None, type(exc).__name__, str(exc)

    def _supports_flag(self, name: str = "allow_error_status") -> bool:
        try:
            import inspect

            return name in inspect.signature(self.http.get).parameters
        except (TypeError, ValueError):             # pragma: no cover
            return False

    def _fetch_guarded(self, src: NewsSourceConfig, url: str, *,
                       is_list: bool) -> Tuple[Optional[HttpResult], str, str]:
        """央视来源专用：**关闭自动跳转，每一跳先校验再请求**。

        每一跳（含第一跳）请求前都过 :func:`cctv.hop_problem`（域名白名单 +
        robots + 列表/详情规则）；不合格直接返回错误，**不发请求**。跳转间隔复用
        ``min_interval_seconds``。客户端不支持 ``allow_redirects`` 时失败关闭：
        宁可不抓，也不让底层库替我们去请求未校验的主机。
        """
        from urllib.parse import urljoin

        from . import cctv

        if not self._supports_flag("allow_redirects"):
            return None, "RedirectGuardUnsupported", (
                f"HTTP 客户端不支持关闭自动跳转，拒绝请求：{url}")
        with_status = self._supports_flag()
        cur = url
        for hop in range(cctv.MAX_REDIRECTS + 1):
            problem = cctv.hop_problem(cur, src, is_list=is_list)
            if problem:
                err_type, err = problem
                if hop:
                    err = f"第 {hop} 跳被拒（未请求）：{err}"
                return None, err_type, err
            if hop and self.min_interval_seconds:
                try:
                    self.sleeper(self.min_interval_seconds)
                except Exception:                   # pragma: no cover
                    pass
            try:
                if with_status:
                    res = self.http.get(cur, allow_error_status=True, allow_redirects=False)
                else:
                    res = self.http.get(cur, allow_redirects=False)
            except SourceFetchError as exc:
                return None, type(exc).__name__, str(exc)
            if 300 <= int(res.status) < 400:
                loc = str(getattr(res, "location", "") or "").strip()
                if not loc:
                    return None, "RedirectWithoutLocation", (
                        f"HTTP {res.status} 跳转缺少 Location：{cur}")
                cur = urljoin(cur, loc)
                continue
            if not res.final_url:
                res.final_url = cur
            return res, "", ""
        return None, "TooManyRedirects", f"跳转超过 {cctv.MAX_REDIRECTS} 次：{url}"

    # ------------------------------------------------------------------
    def collect(self, sources: Sequence[NewsSourceConfig], *,
                limit: int = 10) -> NewsCollectResult:
        result = NewsCollectResult(started_at=now_iso(self.timezone))
        for src in sources:
            started = time.monotonic()
            outcome = NewsSourceOutcome(name=src.name, adapter=src.adapter,
                                        feed_url=src.url)
            try:
                items = self._collect_one(src, limit=limit, outcome=outcome)
            except NewsError as exc:
                outcome.error_type = type(exc).__name__
                outcome.error = str(exc)
                items = []
            except Exception as exc:                # noqa: BLE001 - 单源异常必须隔离
                logger.exception("新闻来源 %s 采集出现未预期异常", src.name)
                outcome.error_type = type(exc).__name__
                outcome.error = str(exc)
                items = []
            outcome.elapsed_seconds = time.monotonic() - started
            outcome.ok = bool(items) or outcome.error_type == ""
            result.items.extend(items)
            result.outcomes.append(outcome)
        discover_reprints(result.items)
        # V4.2 Phase 1：转载标记完成后才能算互证（排除依据依赖上面的标记）。
        result.merged_stats = attach_merged_sources(result.items)
        result.finished_at = now_iso(self.timezone)
        return result

    def _pick_entries(self, entries, limit):
        return entries[:max(0, int(limit))]

    def _collect_one(self, src: NewsSourceConfig, *, limit: int,
                     outcome: NewsSourceOutcome) -> List[NewsItem]:
        from . import cctv

        if src.adapter in cctv.CCTV_ADAPTERS:
            # 央视列表适配器：入口地址先过守门（频道白名单 / robots 禁区），
            # 不合格的入口一次请求都不发
            cctv.check_list_url(src)
            # 列表请求同样关闭自动跳转、逐跳先校验再请求
            feed, err_type, err = self._fetch_guarded(src, src.url, is_list=True)
        else:
            feed, err_type, err = self._fetch(src.url)
        if feed is None:
            raise NewsFeedError(err or "RSS 请求失败")
        outcome.http_status = feed.status
        if feed.status >= 400:
            # 4xx/5xx 是"源不可用"，不是"今天没有新闻"
            outcome.error_type = f"HTTP{feed.status}"
            outcome.error = f"RSS 返回 HTTP {feed.status}（{src.url}）"
            return []

        is_cctv = src.adapter in cctv.CCTV_ADAPTERS
        if is_cctv:
            # 兜底：客户端自报的最终地址（若其自行跟随了跳转）也必须合格
            problem = cctv.list_url_problem(feed.effective_url or src.url, src)
            if problem:
                raise NewsFeedError(f"列表最终地址不合格：{problem}")
            entries = cctv.parse_list(feed.body, source=src,
                                      feed_url=feed.effective_url or src.url)
        else:
            entries = parse_rss(feed.body, source=src,
                                feed_url=feed.effective_url or src.url)
        outcome.entry_count = len(entries)
        picked = self._pick_entries(entries, limit)

        items: List[NewsItem] = []
        for idx, entry in enumerate(picked):
            # 央视：列表请求本身也算同源请求，第一条详情前同样等待
            if (idx or is_cctv) and self.min_interval_seconds:
                try:
                    self.sleeper(self.min_interval_seconds)
                except Exception:                   # pragma: no cover
                    pass
            item = self._collect_article(src, entry)
            if item is None:
                outcome.article_failed += 1
                continue
            outcome.article_ok += 1
            items.append(item)
        return items

    def _collect_article(self, src: NewsSourceConfig,
                         entry: NewsEntry) -> Optional[NewsItem]:
        from . import cctv

        if src.adapter in cctv.CCTV_ADAPTERS:
            page, err_type, err = self._fetch_guarded(src, entry.link, is_list=False)
        else:
            page, err_type, err = self._fetch(entry.link)
        if page is None:
            # 网络层失败 → 仍然产出一条 UNAVAILABLE 记录，保留失败痕迹
            fetch = ArticleFetch(error_type=err_type or "FetchError", error=err,
                                 final_url=entry.link)
        else:
            declared = ""
            ctype = page.content_type or ""
            m = re.search(r"charset=([\w\-]+)", ctype, re.I)
            if m:
                declared = m.group(1)
            text, used = _decode(page.body, declared)
            from . import cctv

            if src.adapter in cctv.CCTV_ADAPTERS:
                fetch = cctv.extract_detail(
                    text, source=src, min_length=self.min_content_length,
                    published_at_source=src.published_at_source)
            else:
                fetch = extract_article(
                    text, source=src, min_length=self.min_content_length,
                    published_at_source=src.published_at_source)
            fetch.http_status = page.status
            fetch.final_url = page.effective_url or entry.link
            fetch.encoding = used
            rejected = (cctv.reject_detail(fetch.final_url, src)
                        if src.adapter in cctv.CCTV_ADAPTERS else None)
            if rejected and page.status < 400:
                # 跳转出白名单 / 体育视频页：正文一律不算取得
                fetch.ok = False
                fetch.content = ""
                fetch.content_length = 0
                fetch.content_sha256 = ""
                fetch.content_status = CONTENT_UNAVAILABLE
                fetch.error_type, fetch.error = rejected
                fetch.extractor = ""
            if page.status >= 400:
                # HTTP 层面就失败了：正文抽取结果不可信，一律以状态码定性。
                # 早期实现保留抽取侧的 ContentNotFound，结果"404 页面"被记成
                # "页面里找不到正文"——两种完全不同的故障被混成一条原因。
                fetch.ok = False
                fetch.content = ""
                fetch.content_length = 0
                fetch.content_sha256 = ""
                fetch.content_status = CONTENT_UNAVAILABLE
                fetch.error_type = f"HTTP{page.status}"
                fetch.error = (f"详情页返回 HTTP {page.status}"
                               f"（{fetch.final_url or entry.link}）")
                fetch.extractor = ""

        # RSS 的 pubDate 优先于页面推导（前者是"源声称的发布时间"）
        pub = parse_pub_date(entry.pub_date_raw, timezone=self.timezone)
        if pub:
            fetch.published_at = pub
            fetch.published_at_status = PUB_OK
            fetch.published_at_source = PUB_FROM_RSS

        if not fetch.title:
            fetch.title = entry.title

        return NewsItem(entry=entry, fetch=fetch,
                        collected_at=now_iso(self.timezone))


def enqueue_news_result(queue: Any, result: "NewsCollectResult") -> Dict[str, Any]:
    """把 ``NewsCollectorService.collect()`` 的结果写入任务队列（失败关闭）。

    口径与 CLI ``news collect`` 保持一致，供 ``DailyRunner._collect()`` 复用，
    **不重写**采集本身：

    * 正文 ``content_status == CONTENT_OK`` 才入 ``COLLECTED``；
    * 正文不可用（缺失 / 过短 / 抓取失败）仍入库留痕，但状态为 ``BLOCKED``，
      不得假装可用，也不得绕过选题审核进入 SELECTED / READY。
    """
    from ..queue import BLOCKED, COLLECTED

    created = 0
    skipped = 0
    blocked = 0
    collected = 0
    items = list(getattr(result, "items", None) or [])
    for it in items:
        news = it.news_block()
        ok_content = news.get("content_status") == CONTENT_OK
        status = COLLECTED if ok_content else BLOCKED
        payload = it.to_payload()
        err = str(news.get("content_error") or "")
        task, is_new = queue.create_task(
            task_type="news",
            dedup_key=news_dedup_key(it.title, it.entry.source_key),
            title=it.title,
            source=it.entry.source_key,
            source_url=it.original_url,
            trend_id=None,
            content_type=None,
            payload=payload,
            status=status,
        )
        if is_new:
            created += 1
            if not ok_content:
                blocked += 1
                try:
                    queue.update_status(
                        task.task_id, BLOCKED,
                        error=(f"正文不可用（content_status={news.get('content_status')}）："
                               f"{err[:120]}"),
                    )
                except Exception:  # noqa: BLE001 - 已入库，状态标注失败不致命
                    pass
            else:
                collected += 1
        else:
            skipped += 1
    return {
        "created": created,
        "enqueued": collected,
        "blocked": blocked,
        "skipped_existing": skipped,
        "items": len(items),
    }


__all__ = [
    "SCHEMA_VERSION", "ADAPTER_KEY",
    "CONTENT_OK", "CONTENT_UNAVAILABLE", "CONTENT_TOO_SHORT",
    "PUB_OK", "PUB_MISSING",
    "PUB_FROM_RSS", "PUB_FROM_PAGE_META", "PUB_FROM_PAGE_REGEX", "PUB_FROM_NONE",
    "NewsError", "NewsFeedError",
    "NewsEntry", "ArticleFetch", "NewsItem",
    "NewsSourceOutcome", "NewsCollectResult", "NewsCollectorService",
    "parse_pub_date", "parse_rss", "extract_article", "clean_content",
    "strip_site_suffix", "news_dedup_key", "event_key", "discover_reprints",
    # V4.2 Phase 1：多源互证
    "attach_merged_sources", "MERGED_SOURCE_FIELDS",
    "enqueue_news_result",
]
