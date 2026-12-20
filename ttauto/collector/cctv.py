"""央视网列表适配器（草案，默认不启用）。

依据：``qa-cloud-migrate/cctv-douyin-sources.md`` C.2–C.4 / D.4。

两个适配器，均只负责「列表 → 条目」与「详情 → 正文」，采集流程、限流、
入库口径仍由 :class:`ttauto.collector.news.NewsCollectorService` 统一处理：

* ``cctv_jsonp``：``news.cctv.com`` 官方 JSONP 列表
  （``/2019/07/gaiban/cmsdatainterface/page/{type}_1.jsonp``），
  本期**只**允许 ``tech`` / ``ent`` / ``society`` 三个频道。详情页正文在
  ``var contentdate = '…'`` 脚本变量里，静态 ``#content_area`` 为空；
  宽泛的 ``contains(@class,'content')`` 会吞进导航与脚本，禁止使用。
* ``cctv_sports_list``：``sports.cctv.com`` 滚动列表 HTML，只取 ``ARTI*``
  文本稿，丢弃 ``VIDE*`` 视频页；正文取 ``//div[@id='content_area']``。

失败关闭的几条底线：

1. 列表解析不到任何可用条目 → 抛 :class:`SourceParseError`，不得把空列表
   当成「今天没新闻」。
2. 条目链接、详情最终 URL 的主机必须落在来源 ``domains`` 内；``domains``
   为空时一律拒绝。
3. 不触碰 ``/program/`` 路径与 2006–2007 年停更的旧 RSS（robots 禁止）。
4. 发布时间只从详情页取；取不到记 ``MISSING``，**绝不**用采集时间填充。
   JSONP 的 ``focus_date`` 只作列表时间留痕，不当作原文发布时间。
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import replace
from typing import Any, List, Optional, Tuple
from urllib.parse import unquote, urljoin, urlparse, urlsplit

from ..config import NewsSourceConfig
from .errors import SourceParseError
from .official import host_in

ADAPTER_CCTV_JSONP = "cctv_jsonp"
ADAPTER_CCTV_SPORTS = "cctv_sports_list"
CCTV_ADAPTERS = frozenset({ADAPTER_CCTV_JSONP, ADAPTER_CCTV_SPORTS})

#: 本期获批的 JSONP 频道（负责人 2026-11-22 04:18）。其余频道（news/china/
#: world/law/life/edu）属禁止或不宜自动发布范围，不在此适配器里放行。
ALLOWED_JSONP_TYPES = frozenset({"tech", "ent", "society"})

_JSONP_URL_RE = re.compile(
    r"^https://news\.cctv\.com/2019/07/gaiban/cmsdatainterface/page/"
    r"(?P<type>[a-z]+)_1\.jsonp(?:\?[^#]*)?$")
_SPORTS_LIST_HOST = "sports.cctv.com"
_SPORTS_ARTICLE_RE = re.compile(
    r"^https?://sports\.cctv\.com/\d{4}/\d{2}/\d{2}/(?P<kind>[A-Z]{4})[A-Za-z0-9]+\.shtml$")
_JSONP_WRAP_RE = re.compile(r"^\s*[A-Za-z_$][\w$.]*\s*\((?P<body>.*)\)\s*;?\s*$", re.S)
_CONTENTDATE_RE = re.compile(
    r"var\s+contentdate\s*=\s*(?P<q>['\"])(?P<val>(?:\\.|(?!(?P=q)).)*)(?P=q)", re.S)
_VIDEO_PLACEHOLDER_RE = re.compile(
    r"\[!--begin:htmlVideoCode--\].*?\[!--end:htmlVideoCode--\]", re.S)
_VIDEO_PLACEHOLDER_OPEN_RE = re.compile(r"\[!--(?:begin|end):htmlVideoCode--\]")
_JS_ESCAPES = {"n": "\n", "r": "\n", "t": " ", "'": "'", '"': '"', "\\": "\\", "/": "/"}

CONTENTDATE_EXTRACTOR = "script:contentdate"


# ------------------------------------------------------------------ 公共守门
#: 百分号解码最多做几轮（应对 ``%2570`` 这类多重编码）；超过仍在变化即失败关闭
_MAX_UNQUOTE_ROUNDS = 4


def normalize_path(path: str) -> Optional[str]:
    """robots 判断用的规范化路径：百分号解码、``\\`` 当 ``/``、去掉空段/``.``/``..``、小写。

    多轮解码后仍不稳定返回 ``None``（调用方按禁区处理，失败关闭）。
    """
    p = str(path or "")
    for _ in range(_MAX_UNQUOTE_ROUNDS):
        q = unquote(p)
        if q == p:
            break
        p = q
    else:
        if unquote(p) != p:
            return None
    p = p.replace("\\", "/")
    segs: List[str] = []
    for seg in p.split("/"):
        if seg in ("", "."):
            continue
        if seg == "..":
            if segs:
                segs.pop()
            continue
        segs.append(seg)
    norm = "/" + "/".join(segs)
    if segs and (p.endswith("/") or p.endswith("/.") or p.endswith("/..")):
        norm += "/"
    return norm.lower()


def robots_forbidden(url: str) -> bool:
    """robots / 停更旧 RSS 禁区：``/program/`` 路径、``www.cctv.com/rss``。

    判断前先规范化路径（百分号解码、去掉 ``..``/``.``/重复斜杠），防止
    ``/%70rogram/``、``/a/../program/`` 这类变形绕过。
    """
    try:
        p = urlsplit(str(url or ""))
        host = (p.hostname or "").lower().rstrip(".")
    except ValueError:
        return True
    path = normalize_path(p.path or "")
    if path is None:
        return True
    if path == "/program" or path.startswith("/program/") or "/program/rss/" in path:
        return True
    if host in ("www.cctv.com", "cctv.com", "www.cntv.cn", "cntv.cn") and \
            (path == "/rss" or path.startswith("/rss/")):
        return True
    return False


def url_allowed(url: str, source: NewsSourceConfig) -> bool:
    """链接可采：http(s)、未落入 robots 禁区、主机在来源 ``domains`` 内。"""
    if not str(url or "").lower().startswith(("http://", "https://")):
        return False
    if robots_forbidden(url):
        return False
    domains = tuple(source.domains or ())
    if not domains:
        return False
    return host_in(url, domains)


#: 单次请求最多跟几跳（每一跳都先校验再请求）
MAX_REDIRECTS = 5


def list_url_problem(url: str, source: NewsSourceConfig) -> str:
    """列表地址（入口或任一跳）不合格的原因；合格返回空串。"""
    url = str(url or "")
    if robots_forbidden(url):
        return f"[{source.name}] 列表地址落入 robots 禁区：{url}"
    if source.adapter == ADAPTER_CCTV_JSONP:
        m = _JSONP_URL_RE.match(url)
        if not m:
            return f"[{source.name}] 不是央视官方 JSONP 列表地址：{url}"
        if m.group("type") not in ALLOWED_JSONP_TYPES:
            return (f"[{source.name}] JSONP 频道 {m.group('type')!r} 未获批"
                    f"（本期只允许 {sorted(ALLOWED_JSONP_TYPES)}）")
    elif source.adapter == ADAPTER_CCTV_SPORTS:
        if _host(url) != _SPORTS_LIST_HOST:
            return f"[{source.name}] 体育列表只允许 {_SPORTS_LIST_HOST}：{url}"
    else:                                           # pragma: no cover - 调用方已分流
        return f"[{source.name}] 不是央视适配器：{source.adapter}"
    if not url_allowed(url, source):
        return f"[{source.name}] 列表地址不在白名单 {source.domains}：{url}"
    return ""


def check_list_url(source: NewsSourceConfig) -> None:
    """列表入口本身的守门；不合格直接抛错（配置写错不得「碰碰运气」去抓）。"""
    from .news import NewsFeedError

    problem = list_url_problem(str(source.url or ""), source)
    if problem:
        raise NewsFeedError(problem)


def hop_problem(url: str, source: NewsSourceConfig, *,
                is_list: bool) -> Optional[Tuple[str, str]]:
    """请求**之前**对某一跳的校验：不合格返回 ``(error_type, error)``，合格返回 ``None``。

    列表跳：域名白名单 + robots + 列表入口规则（JSONP 频道 / 体育主机）；
    详情跳：域名白名单 + robots + 文本稿规则（见 :func:`reject_detail`）。
    """
    if is_list:
        msg = list_url_problem(url, source)
        return ("ListUrlRejected", msg) if msg else None
    return reject_detail(url, source)


_KIND_SEG_RE = re.compile(r"^(?P<kind>[a-z]{4})[a-z0-9]+\.shtml$")


def url_kind(url: str) -> str:
    """稿件类型前缀（``ARTI`` / ``VIDE`` / ``PHOA`` …，大写）；认不出返回空串。

    在规范化路径（解码、去 ``..``）的最后一段上判断，防止 ``%56IDE`` 之类绕过。
    """
    try:
        path = normalize_path(urlsplit(str(url or "")).path or "")
    except ValueError:
        return ""
    if not path:
        return ""
    m = _KIND_SEG_RE.match(path.rstrip("/").rsplit("/", 1)[-1])
    return m.group("kind").upper() if m else ""


def is_video_url(url: str) -> bool:
    return url_kind(url) == "VIDE"


def _host(url: str) -> str:
    try:
        return (urlparse(url).hostname or "").lower()
    except ValueError:
        return ""


# ------------------------------------------------------------------ 列表解析
def parse_cctv_jsonp(body: bytes, *, source: NewsSourceConfig,
                     feed_url: str = "") -> List[Any]:
    """解析央视 JSONP 列表 → ``NewsEntry`` 列表。

    ``data.total`` 只是信息，不等于「已采完全部」。``focus_date`` 只放进
    ``list_time_raw`` 留痕，**不**写进 ``pub_date_raw``（否则会被当成原文时间）。
    """
    from .news import NewsEntry, NewsFeedError, strip_site_suffix

    if not body:
        raise NewsFeedError(f"[{source.name}] JSONP 响应为空")
    text = body.decode("utf-8", errors="replace") if isinstance(body, bytes) else str(body)
    m = _JSONP_WRAP_RE.match(text)
    if not m:
        raise SourceParseError(f"[{source.name}] 不是合法 JSONP 包裹")
    try:
        data = json.loads(m.group("body"))
    except ValueError as exc:
        raise SourceParseError(f"[{source.name}] JSONP 内 JSON 解析失败：{exc}") from exc
    lst = (data.get("data") or {}).get("list") if isinstance(data, dict) else None
    if not isinstance(lst, list) or not lst:
        raise SourceParseError(f"[{source.name}] JSONP 缺少 data.list 或为空")

    host = _host(feed_url or source.url)
    out: List[Any] = []
    seen = set()
    for row in lst:
        if not isinstance(row, dict):
            continue
        title = strip_site_suffix(re.sub(r"\s+", " ", str(row.get("title") or "")).strip(),
                                  source.source_name)
        link = str(row.get("url") or "").strip()
        if not title or not link or link in seen:
            continue
        if not url_allowed(link, source):
            continue
        if is_video_url(link) or str(row.get("id") or "").strip().upper().startswith("VIDE"):
            continue                                # VIDE* 视频页一律丢弃（三频道同样适用）
        seen.add(link)
        out.append(NewsEntry(
            source_key=source.name,
            source_name=source.source_name or source.name,
            feed_url=feed_url or source.url,
            source_host=host,
            title=title,
            link=link,
            pub_date_raw="",
            description=str(row.get("brief") or "")[:400],
            list_time_raw=str(row.get("focus_date") or "").strip(),
        ))
    if not out:
        raise SourceParseError(
            f"[{source.name}] JSONP 条目全部缺标题/链接或主机不在白名单 {source.domains}")
    return out


#: 体育滚动列表的真实结构（2026-11-22 04:33 快照）：ARTI 条目**只**出现在
#: ``var objcon01 = [{"url": …, "title": …, "date": …}, …]`` 脚本数组里，由页面
#: JS 渲染；静态 ``<a href>`` 里只有 VIDE 与 tv.cctv.com 链接。
_SPORTS_JS_ITEM_RE = re.compile(
    r'\{\s*"url"\s*:\s*"(?P<url>(?:[^"\\]|\\.)*)"\s*,\s*'
    r'"title"\s*:\s*"(?P<title>(?:[^"\\]|\\.)*)"\s*'
    r'(?:,\s*"date"\s*:\s*"(?P<date>(?:[^"\\]|\\.)*)"\s*)?\}')


def _js_str(val: str) -> str:
    try:
        return json.loads(f'"{val}"')
    except ValueError:
        return _js_unescape(val)


def _sports_candidates(doc: Any, base: str) -> List[Tuple[str, str, str]]:
    """``(link, title, list_date)``：先静态 ``<a href>``，再脚本数组 ``objcon01``。"""
    out: List[Tuple[str, str, str]] = []
    for a in doc.xpath("//a[@href]"):
        out.append((urljoin(base, str(a.get("href") or "").strip()),
                    a.text_content() or "", ""))
    for script in doc.xpath("//script/text()"):
        for m in _SPORTS_JS_ITEM_RE.finditer(str(script)):
            out.append((urljoin(base, _js_str(m.group("url")).strip()),
                        _js_str(m.group("title")), _js_str(m.group("date") or "")))
    return out


def parse_cctv_sports_list(body: bytes, *, source: NewsSourceConfig,
                           feed_url: str = "") -> List[Any]:
    """解析体育滚动列表 HTML，只保留 ``ARTI*`` 文本稿链接。

    条目来自静态链接与脚本数组 ``objcon01``；数组里的 ``date`` 只作
    ``list_time_raw`` 留痕，不当发布时间。
    """
    from .news import NewsEntry, NewsFeedError, _decode, strip_site_suffix

    if not body:
        raise NewsFeedError(f"[{source.name}] 体育列表响应为空")
    text, _enc = _decode(body) if isinstance(body, bytes) else (str(body), "")
    try:
        from lxml import html as lxml_html
        doc = lxml_html.fromstring(text)
    except Exception as exc:                        # noqa: BLE001
        raise SourceParseError(f"[{source.name}] 体育列表 HTML 解析失败：{exc}") from exc
    base = feed_url or source.url
    host = _host(base)
    out: List[Any] = []
    seen = set()
    for link, raw_title, list_date in _sports_candidates(doc, base):
        m = _SPORTS_ARTICLE_RE.match(link)
        if not m or m.group("kind") != "ARTI":
            continue                                # VIDE* 等非文本稿一律丢弃
        title = strip_site_suffix(re.sub(r"\s+", " ", raw_title).strip(),
                                  source.source_name)
        if not title or link in seen or not url_allowed(link, source):
            continue
        seen.add(link)
        out.append(NewsEntry(
            source_key=source.name,
            source_name=source.source_name or source.name,
            feed_url=base,
            source_host=host,
            title=title,
            link=link,
            list_time_raw=str(list_date or "").strip(),
        ))
    if not out:
        raise SourceParseError(f"[{source.name}] 体育列表中没有任何 ARTI 文本稿链接")
    return out


def parse_list(body: bytes, *, source: NewsSourceConfig, feed_url: str = "") -> List[Any]:
    if source.adapter == ADAPTER_CCTV_JSONP:
        return parse_cctv_jsonp(body, source=source, feed_url=feed_url)
    return parse_cctv_sports_list(body, source=source, feed_url=feed_url)


# ------------------------------------------------------------------ 详情抽取
def _js_unescape(val: str) -> str:
    out: List[str] = []
    i = 0
    while i < len(val):
        ch = val[i]
        if ch == "\\" and i + 1 < len(val):
            nxt = val[i + 1]
            if nxt == "u" and i + 5 < len(val) and re.match(r"[0-9a-fA-F]{4}", val[i + 2:i + 6]):
                out.append(chr(int(val[i + 2:i + 6], 16)))
                i += 6
                continue
            out.append(_JS_ESCAPES.get(nxt, nxt))
            i += 2
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def contentdate_text(html_text: str) -> Tuple[str, str]:
    """从 ``var contentdate = '…'`` 抽出正文段落纯文本。

    返回 ``(text, error)``。脚本、样式、视频占位一律剔除，只取 ``<p>`` 段落。
    """
    from .news import clean_content

    m = _CONTENTDATE_RE.search(html_text or "")
    if not m:
        return "", "页面中没有 contentdate 脚本变量"
    raw = _js_unescape(m.group("val"))
    raw = _VIDEO_PLACEHOLDER_RE.sub("", raw)
    raw = _VIDEO_PLACEHOLDER_OPEN_RE.sub("", raw)
    if not raw.strip():
        return "", "contentdate 为空"
    try:
        from lxml import html as lxml_html
        frag = lxml_html.fragment_fromstring(raw, create_parent="div")
    except Exception as exc:                        # noqa: BLE001
        return "", f"contentdate 解析失败：{type(exc).__name__}: {exc}"
    for bad in frag.xpath(".//script|.//style|.//noscript|.//iframe|.//video"):
        bad.drop_tree()
    ps = frag.xpath(".//p")
    chunk = "\n".join(p.text_content() for p in ps
                      if len((p.text_content() or "").strip()) > 10)
    return clean_content(chunk), ""


def extract_cctv_news_article(html_text: str, *, source: NewsSourceConfig,
                              min_length: int = 120,
                              published_at_source: str = "") -> Any:
    """``news.cctv.com`` 详情页：标题沿用通用抽取器，正文改从 contentdate 取。

    通用抽取器在这里**不配置任何正文 XPath**，确保不会退回宽泛容器。

    D-045：直接调用与服务层（:func:`extract_detail`）**同一套结果**——发布时间只认
    meta / 时间行（:func:`_apply_cctv_published_at`，取不到就是缺失，不用通用抽取器
    从正文/脚本里猜）、剔除图片说明与署名行、记录 ``origin_source_raw``。
    此前这些只在 ``extract_detail`` 里做，直接调用会得到旧的时间逻辑。
    """
    from .news import (CONTENT_OK, CONTENT_TOO_SHORT, CONTENT_UNAVAILABLE,
                       extract_article)

    res = extract_article(html_text, source=replace(source, content_xpath=()),
                          min_length=min_length,
                          published_at_source=published_at_source)
    if res.error_type in ("EmptyHtml", "HtmlParseError"):
        return res
    text, err = contentdate_text(html_text)
    res.content = text
    res.content_length = len(text)
    res.content_sha256 = hashlib.sha256(text.encode("utf-8")).hexdigest() if text else ""
    res.extractor = CONTENTDATE_EXTRACTOR if text else ""
    res.ok = False
    res.error_type = ""
    res.error = ""
    if not text:
        res.content_status = CONTENT_UNAVAILABLE
        res.error_type = "ContentNotFound"
        res.error = err or "contentdate 中没有有效段落"
    elif len(text) < max(1, int(min_length)):
        res.content_status = CONTENT_TOO_SHORT
        res.error_type = "ContentTooShort"
        res.error = f"正文仅 {len(text)} 字，低于阈值 {min_length}（可能为视频稿）"
    else:
        res.content_status = CONTENT_OK
        res.ok = True
    return _finalize_cctv_detail(res, html_text, min_length)


# ------------------------------------------------------------------ 发布时间
#: 时间行里的「日期 + 时刻（秒可选）」；只认带时刻的写法，纯日期不算发布时间
_CCTV_TIME_PATTERNS = (
    re.compile(r"(20\d{2})年(\d{1,2})月(\d{1,2})日\s*(\d{1,2})[:：](\d{2})(?:[:：](\d{2}))?"),
    re.compile(r"(20\d{2})-(\d{1,2})-(\d{1,2})[ T](\d{1,2}):(\d{2})(?::(\d{2}))?"),
    re.compile(r"(20\d{2})/(\d{1,2})/(\d{1,2})\s+(\d{1,2}):(\d{2})(?::(\d{2}))?"),
)
#: 正文容器：时间行不得取自这些容器内部（正文里的日期不是发布时间）
_BODY_CONTAINER_IDS = ("content_area", "text_area")


def _parse_time_line(text: str, timezone: str) -> str:
    """时间行文本 → ISO（保留秒）；多个不同时刻或认不出返回空串。"""
    from datetime import datetime

    from .news import _tz

    tz = _tz(timezone)
    found = set()
    for pat in _CCTV_TIME_PATTERNS:
        for m in pat.finditer(text or ""):
            y, mo, d, hh, mi = (int(x) for x in m.groups()[:5])
            ss = int(m.group(6) or 0)
            try:
                found.add(datetime(y, mo, d, hh, mi, ss, tzinfo=tz).isoformat(timespec="seconds"))
            except ValueError:
                continue
    return found.pop() if len(found) == 1 else ""


def cctv_page_published_at(html_text: str, *, timezone: str = "Asia/Shanghai") -> Tuple[str, str]:
    """央视详情页发布时间：**只认** meta 或页面时间行（如 ``div.info`` / ``div.info1``）。

    与通用 ``_page_datetime`` 的区别（只用于央视路径，其他来源行为不变）：

    * 不做「全页唯一命中」：正文、``contentdate`` 脚本变量里的日期一律不当发布时间；
    * 时间行候选先剔除 script/style 等，且不得位于正文容器（``#content_area`` /
      ``#text_area``）内、不得包含 ``<p>`` 段落；
    * 多个时间行给出不同时刻 → 返回空（宁可 MISSING，也不猜）；
    * 秒保留（``03:06:25`` 不再被截成 ``03:06:00``）。

    取不到返回 ``("", "")``，由调用方记 ``MISSING``；**绝不**用采集时间或列表时间填充。
    """
    from .news import (_PUB_META_KEYS, _TIME_CONTAINER_HINT, PUB_FROM_PAGE_META,
                       PUB_FROM_PAGE_REGEX, parse_pub_date)

    if not html_text:
        return "", ""
    try:
        from lxml import html as lxml_html
        doc = lxml_html.fromstring(html_text)
    except Exception:                               # noqa: BLE001
        return "", ""
    for m in doc.xpath("//meta"):
        key = (m.get("name") or m.get("property") or m.get("itemprop") or "").lower()
        if key in _PUB_META_KEYS:
            val = parse_pub_date(m.get("content") or "", timezone=timezone)
            if val:
                return val, PUB_FROM_PAGE_META
    for bad in doc.xpath("//script|//style|//noscript|//template|//iframe|//textarea"):
        bad.drop_tree()
    hits = set()
    for el in doc.xpath("//*[@class or @id]"):
        ident = f"{el.get('class') or ''} {el.get('id') or ''}"
        if not _TIME_CONTAINER_HINT.search(ident):
            continue
        if el.xpath(".//p") or el.xpath(
                "ancestor-or-self::*[" + " or ".join(
                    f"@id='{i}'" for i in _BODY_CONTAINER_IDS) + "]"):
            continue
        txt = re.sub(r"\s+", " ", el.text_content() or "").strip()
        if not txt or len(txt) > 200:
            continue
        val = _parse_time_line(txt, timezone)
        if val:
            hits.add(val)
    if len(hits) == 1:
        return hits.pop(), PUB_FROM_PAGE_REGEX
    return "", ""


def _apply_cctv_published_at(res: Any, html_text: str) -> Any:
    from .news import PUB_FROM_NONE, PUB_MISSING, PUB_OK

    if res.published_at_source == PUB_FROM_NONE:
        return res
    val, src = cctv_page_published_at(html_text)
    if val:
        res.published_at, res.published_at_source = val, src
        res.published_at_status = PUB_OK
    else:
        # 通用抽取器可能从正文/脚本里「猜」出唯一日期——央视路径一律作废
        res.published_at = ""
        res.published_at_status = PUB_MISSING
    return res


#: 图片说明 / 署名行：整行丢弃。短段以「摄」「摄）」结尾，或行内含
#: 「新华社记者 XX 摄」这类摄影署名。
_CREDIT_PHOTOGRAPHER_RE = re.compile(
    r"(?:新华社|总台|本台|本报)?记者\s*\S{1,8}\s*摄")
_CREDIT_SHORT_CAPTION_RE = re.compile(r"^.{0,80}摄[）\)]?$")
#: 整行就是编辑 / 责任编辑署名
_CREDIT_EDITOR_LINE_RE = re.compile(
    r"^[（(]?\s*(?:责任编辑|编辑)\s*[：:].{0,40}[）)]?$")
#: 段落末尾附加的「（责任编辑：…）」——只剥后缀，保留正文
_CREDIT_EDITOR_SUFFIX_RE = re.compile(
    r"[（(]\s*(?:责任编辑|编辑)\s*[：:][^）)]{1,40}[）)]\s*$")
#: 视为「短」的上限（字符），避免误删以「摄」收尾的长正文
_CREDIT_SHORT_MAX = 80


def is_credit_or_caption_line(line: str) -> bool:
    """该行是图片说明或署名，应从正文剔除。"""
    s = re.sub(r"\s+", " ", str(line or "")).strip()
    if not s:
        return False
    if _CREDIT_EDITOR_LINE_RE.match(s):
        return True
    if _CREDIT_PHOTOGRAPHER_RE.search(s) and len(s) <= _CREDIT_SHORT_MAX + 20:
        return True
    if len(s) <= _CREDIT_SHORT_MAX and _CREDIT_SHORT_CAPTION_RE.match(s):
        return True
    return False


def strip_cctv_credit_lines(text: str) -> str:
    """剔除图片说明与署名行；行末「（责任编辑：…）」只剥后缀。

    只用于央视路径。这些文字里的数字不得进入正文，也就不会进入
    ``allowed_numbers``。
    """
    from .news import clean_content

    kept: List[str] = []
    for line in str(text or "").split("\n"):
        s = re.sub(r"\s+", " ", line).strip()
        if not s or is_credit_or_caption_line(s):
            continue
        s = _CREDIT_EDITOR_SUFFIX_RE.sub("", s).strip()
        if s and not is_credit_or_caption_line(s):
            kept.append(s)
    return clean_content("\n".join(kept))


def cctv_origin_source(html_text: str) -> str:
    """从详情页 ``<meta name="source">``（及同义属性）取声明来源。

    转载稿保留，来源只作留痕，不作为准入依据。取不到返回空串。
    """
    if not html_text:
        return ""
    try:
        from lxml import html as lxml_html
        doc = lxml_html.fromstring(html_text)
    except Exception:                               # noqa: BLE001
        return ""
    for xp in ("//meta[@name='source']/@content",
               "//meta[@property='og:site_name']/@content",
               "//meta[@name='mediaid']/@content"):
        got = doc.xpath(xp)
        if got:
            val = re.sub(r"\s+", " ", str(got[0] or "")).strip()
            if val:
                return val[:80]
    return ""


def _refresh_body(res: Any, text: str, min_length: int) -> Any:
    """按剔除后的正文重算长度、哈希与状态（可能从 OK 降为 TOO_SHORT）。"""
    from .news import CONTENT_OK, CONTENT_TOO_SHORT, CONTENT_UNAVAILABLE

    res.content = text
    res.content_length = len(text)
    res.content_sha256 = hashlib.sha256(text.encode("utf-8")).hexdigest() if text else ""
    if not text:
        res.ok = False
        res.content_status = CONTENT_UNAVAILABLE
        res.error_type = "ContentNotFound"
        res.error = "剔除图片说明与署名行后没有有效正文"
        return res
    if len(text) < max(1, int(min_length)):
        res.ok = False
        res.content_status = CONTENT_TOO_SHORT
        res.error_type = "ContentTooShort"
        res.error = f"正文仅 {len(text)} 字，低于阈值 {min_length}（已剔除图片说明与署名行）"
        return res
    res.ok = True
    res.content_status = CONTENT_OK
    res.error_type = ""
    res.error = ""
    return res


def _finalize_cctv_detail(res: Any, html_text: str, min_length: int) -> Any:
    """央视详情的统一收尾：剔除图片说明/署名 → origin_source_raw → 发布时间只认 meta/时间行。"""
    if res.error_type in ("EmptyHtml", "HtmlParseError"):
        return res
    cleaned = strip_cctv_credit_lines(res.content)
    if cleaned != (res.content or ""):
        res = _refresh_body(res, cleaned, min_length)
    res.origin_source_raw = cctv_origin_source(html_text)
    return _apply_cctv_published_at(res, html_text)


def extract_detail(html_text: str, *, source: NewsSourceConfig, min_length: int,
                   published_at_source: str = "") -> Any:
    from .news import extract_article

    if source.adapter == ADAPTER_CCTV_JSONP:
        # extract_cctv_news_article 自己已做完收尾，这里不再重复处理
        return extract_cctv_news_article(html_text, source=source, min_length=min_length,
                                         published_at_source=published_at_source)
    res = extract_article(html_text, source=source, min_length=min_length,
                          published_at_source=published_at_source)
    return _finalize_cctv_detail(res, html_text, min_length)


def reject_detail(url: str, source: NewsSourceConfig) -> Optional[Tuple[str, str]]:
    """详情最终 URL 不可采时返回 ``(error_type, error)``；可采返回 ``None``。"""
    if not url_allowed(url, source):
        return "DomainNotAllowed", f"详情最终地址不在白名单 {source.domains} 或属禁区：{url}"
    if source.adapter == ADAPTER_CCTV_SPORTS:
        m = _SPORTS_ARTICLE_RE.match(url)
        if not m or m.group("kind") != "ARTI":
            return "NotTextArticle", f"体育详情不是 ARTI 文本稿（视频页不算正文）：{url}"
    elif is_video_url(url):
        return "NotTextArticle", f"详情是 VIDE 视频页（视频页不算正文）：{url}"
    return None


__all__ = [
    "ADAPTER_CCTV_JSONP", "ADAPTER_CCTV_SPORTS", "CCTV_ADAPTERS", "ALLOWED_JSONP_TYPES",
    "CONTENTDATE_EXTRACTOR",
    "normalize_path", "robots_forbidden", "url_allowed", "check_list_url",
    "MAX_REDIRECTS", "list_url_problem", "hop_problem", "url_kind", "is_video_url",
    "parse_cctv_jsonp", "parse_cctv_sports_list", "parse_list",
    "contentdate_text", "extract_cctv_news_article", "extract_detail", "reject_detail",
    "cctv_page_published_at", "strip_cctv_credit_lines", "is_credit_or_caption_line",
    "cctv_origin_source",
]
