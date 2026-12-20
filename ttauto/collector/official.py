"""官方通报采集适配器（V4.1.3）。

## 为什么单独一套，不并进 ``ADAPTER_REGISTRY``

抖音/头条那套是**热点来源**：产出"今天什么在热"，可信度用 ``adapter_key``
+ 域名白名单判定（V4.1.2 F-02）。

官方通报是**证据来源**：产出"这件事官方怎么说的"。两者语义完全不同：

* 热点来源进 ``tasks`` 表，参与选题、排序、配额；
* 官方通报进 ``official_notices`` 表，只作为核实他人报道的依据。

混在一起会带来两个后果：一是官方通报会被当成可生成的热点选题；
二是"来源可信"这条判断会被证据来源污染，等于变相扩大白名单——

**而 V4.1.3 明确要求不得扩大现有来源白名单，因此必须是两套注册表。**

## 七条硬约束的落点

1. 独立 adapter_key：``adapter_key`` 类属性，且**不在** ``TRUSTED_ADAPTERS`` 里。
2. 每个来源有明确官方域名白名单：``official_domains`` 类属性（写在代码里，
   配置只能**收窄**不能扩大）。
3. 验证实际 URL 主机名：请求 URL、重定向后的 ``final_url``、每条详情 URL
   三处都要过白名单校验，任一不符直接抛错（不是跳过）。
4. 保存原始 URL/标题/发布时间/采集时间/原文摘要：见 :meth:`build_item`。
5. 官方通报不能自动证明所有报道都准确：本模块**只负责采集**，
   比对逻辑在 ``content_quality.evidence_linkage.verify_candidate``。
6. 不能让二次转载伪装官方：转载站在 ``official_domains`` 之外，采集阶段就被拒。
7. 不扩大来源白名单：见本节开头。
"""
from __future__ import annotations

import html as html_lib
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple

from ..config import OfficialSourceConfig
from ..timeutil import now_iso
from .base import BaseAdapter, HotItem
from .errors import SourceUnavailableError, SourceValidationError
from .http import HttpClient, HttpResult

# --------------------------------------------------------------------- 域名工具
def _normalize_host(value: Any) -> str:
    host = str(value or "").strip().lower().rstrip(".")
    if host.startswith("www."):
        host = host[4:]
    return host


def host_in(url_or_host: Any, domains: Sequence[str]) -> bool:
    """主机名是否属于给定域名（含子域）。

    与 ``content_quality.topic_gate.host_matches`` 同语义，但这里**故意单独实现**：
    采集层不应依赖审核层的包，否则会出现"审核包坏了连采集都跑不起来"的耦合。
    两边一致性由一个专门的测试用例锁住。
    """
    raw = str(url_or_host or "").strip()
    if not raw:
        return False
    if "://" in raw:
        try:
            from urllib.parse import urlparse
            host = urlparse(raw).hostname or ""
        except ValueError:
            return False
    else:
        host = raw
    h = _normalize_host(host)
    if not h:
        return False
    for d in domains or ():
        nd = _normalize_host(d)
        if nd and (h == nd or h.endswith("." + nd)):
            return True
    return False


# --------------------------------------------------------------------- HTML 工具
_TAG_RE = re.compile(r"<[^>]+>")
_SCRIPT_STYLE_RE = re.compile(r"<(script|style)\b[^>]*>.*?</\1>", re.S | re.I)
_WS_RE = re.compile(r"[\s\u3000\xa0]+")
_META_TAG_RE = re.compile(r"<meta\b[^>]*>", re.I)
_ATTR_RE = r"""{name}\s*=\s*(?P<q>["'])(?P<v>.*?)(?P=q)"""


def strip_tags(fragment: str) -> str:
    """去标签 + 反转义 + 压缩空白。"""
    text = _SCRIPT_STYLE_RE.sub(" ", fragment or "")
    text = _TAG_RE.sub(" ", text)
    text = html_lib.unescape(text)
    return _WS_RE.sub(" ", text).strip()


def meta_content(page: str, name: str) -> str:
    """从 ``<meta name="X" content="...">`` 取值（属性顺序/引号风格都不敏感）。"""
    target = name.strip().lower()
    for tag in _META_TAG_RE.findall(page or ""):
        m_name = re.search(_ATTR_RE.format(name="name"), tag, re.S | re.I)
        if not m_name or m_name.group("v").strip().lower() != target:
            continue
        m_val = re.search(_ATTR_RE.format(name="content"), tag, re.S | re.I)
        if m_val:
            return html_lib.unescape(m_val.group("v")).strip()
    return ""


# --------------------------------------------------------------------- 数据结构
#: 官方来源配置在配置层定义（``ttauto.config``），这里只复用。
#: 不在此处重复定义，避免"两个同名类各自校验一遍"的分裂。
@dataclass
class OfficialCollectOutcome:
    """单次官方来源采集的结果（用于 CLI 输出与报告）。"""

    name: str
    adapter: str
    ok: bool
    notice_count: int = 0
    detail_ok: int = 0
    detail_failed: int = 0
    error: str = ""
    error_type: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "name": self.name, "adapter": self.adapter,
            "status": "OK" if self.ok else "FAILED",
            "notice_count": self.notice_count,
            "detail_ok": self.detail_ok,
            "detail_failed": self.detail_failed,
            "error_type": self.error_type, "error": self.error,
        }


# --------------------------------------------------------------------- 适配器
class HtmlOfficialNoticeAdapter(BaseAdapter):
    """通用「HTML 列表页 + 详情页」官方通报适配器。

    子类需提供：``adapter_key``、``official_domains``、``list_item_re``、
    ``link_re``、``date_re``、``body_re``（详情正文容器）。
    """

    adapter_key = ""
    expect = "HTML 列表页（含通报标题、详情链接、发布日期）"

    #: 该来源**允许出现的主机名**（写在代码里，配置只能收窄）
    official_domains: Tuple[str, ...] = ()

    #: 列表项容器
    list_item_re = re.compile(r"<li[^>]*>(?P<item>.*?)</li>", re.S | re.I)
    #: 列表项里的详情链接 + 标题
    link_re = re.compile(
        r"<a[^>]+href=[\"'](?P<href>[^\"']+)[\"'][^>]*>(?P<title>[^<]{6,200})</a>", re.I)
    #: 列表项里的发布日期
    date_re = re.compile(r"(\d{4}-\d{1,2}-\d{1,2})")
    #: 详情页正文容器
    body_re = re.compile(
        r"<div[^>]+class=[\"'][^\"']*\bcontent\b[^\"']*[\"'][^>]*>(?P<body>.*?)</div>",
        re.S | re.I)

    #: 列表项标题必须包含的中文最少字数（过滤导航链接）
    min_title_cjk = 6
    #: 详情页原文摘要最大长度
    excerpt_max_chars = 600

    def __init__(self, source: OfficialSourceConfig, http: HttpClient, *,
                 max_items: int = 50, timezone: str = "Asia/Shanghai",
                 max_detail_fetch: int = 20) -> None:
        super().__init__(source, http, max_items=max_items, timezone=timezone)  # type: ignore[arg-type]
        self.max_detail_fetch = max(0, int(max_detail_fetch))
        self.domains = self._effective_domains()
        # 构造即校验列表页地址：让"官方适配器配了个转载站地址"在建立适配器的那一刻
        # 就失败，而不是等到抓回来一整页数据之后才炸。fetch() 里仍会再校验一次，
        # 因为 URL 也可能来自配置热更新。
        self.assert_official(self.url, where="列表页地址")

    # ------------------------------------------------------------------ 白名单
    def _effective_domains(self) -> Tuple[str, ...]:
        """计算生效域名白名单。

        规则：配置里给域名 → 必须是代码声明范围的**子集**（只能收窄）；
        配置没给 → 用代码声明范围。任一条配置域名越界 → 抛错，**不静默忽略**。
        """
        declared = tuple(self.official_domains)
        if not declared:
            raise SourceValidationError(
                f"[{self.name}] 适配器 {self.adapter_key!r} 没有声明官方域名白名单，拒绝采集")

        configured = tuple(getattr(self.source, "domains", ()) or ())
        if not configured:
            return declared
        for d in configured:
            if not host_in("https://" + str(d).lstrip("."), declared):
                raise SourceValidationError(
                    f"[{self.name}] 配置试图扩大官方域名白名单：{d!r} 不在 "
                    f"{declared} 之内（V4.1.3 第 7 条：不得扩大来源白名单）")
        return configured

    def assert_official(self, url: str, *, where: str) -> str:
        """校验 URL 主机名属于官方白名单；不符直接抛错（失败关闭）。"""
        if not host_in(url, self.domains):
            raise SourceValidationError(
                f"[{self.name}] {where} 的主机名不属于官方白名单 "
                f"{self.domains}：{url}")
        return url

    # ------------------------------------------------------------------ 采集
    def fetch(self) -> HttpResult:
        self.assert_official(self.url, where="列表页地址")
        result = self.http.get(self.url, referer=None)
        # 重定向后仍必须是官方域名——只校验请求地址的话，一个 302 就能换源
        self.assert_official(result.effective_url, where="列表页重定向地址")
        return result

    def parse(self, result: HttpResult) -> List[HotItem]:
        page = self._decode(result)
        rows = self.parse_list(page, base_url=result.effective_url)
        if not rows:
            raise SourceUnavailableError(
                f"[{self.name}] 列表页解析结果为空（页面结构可能已变更）")

        items: List[HotItem] = []
        stamp = self._stamp()
        details = 0
        for idx, row in enumerate(rows[: self.max_items]):
            detail: Dict[str, str] = {}
            status = "skipped"
            if details < self.max_detail_fetch:
                detail, status = self.fetch_detail(row["url"])
                details += 1
            items.append(self.build_item(row, detail=detail, detail_status=status,
                                         rank=idx + 1, collected_at=stamp))
        return items

    def parse_list(self, page: str, *, base_url: str) -> List[Dict[str, str]]:
        from urllib.parse import urljoin

        out: List[Dict[str, str]] = []
        seen: set = set()
        for block in self.list_item_re.findall(page):
            m = self.link_re.search(block)
            if not m:
                continue
            title = strip_tags(m.group("title"))
            if len(re.findall(r"[\u4e00-\u9fa5]", title)) < self.min_title_cjk:
                continue
            href = m.group("href").strip()
            if not href or href.lower().startswith(("javascript:", "#", "mailto:")):
                continue
            url = urljoin(base_url, href)
            if url in seen:
                continue
            # 单条详情链接也必须落在官方域名内，否则整批作废
            self.assert_official(url, where=f"列表项「{title[:20]}」的详情链接")
            seen.add(url)
            dm = self.date_re.search(block)
            out.append({
                "url": url,
                "title": title,
                "published_at": _normalize_date(dm.group(1)) if dm else "",
            })
        return out

    def fetch_detail(self, url: str) -> Tuple[Dict[str, str], str]:
        """取详情页。失败**不抛错**，而是返回空字典 + 失败原因。

        这样一条详情页挂掉不会让整批采集失败；但因为没有原文摘要，
        后续核实会判 ``EXCERPT_MISSING`` 并失败关闭 —— 既不连坐，也不放行。
        """
        try:
            self.assert_official(url, where="详情页地址")
            result = self.http.get(url, referer=self.url)
            self.assert_official(result.effective_url, where="详情页重定向地址")
        except Exception as exc:  # noqa: BLE001 - 任何取数失败都降级为"无摘要"
            return {}, f"FAILED:{type(exc).__name__}:{str(exc)[:80]}"
        return self.parse_detail(self._decode(result)), "OK"

    def parse_detail(self, page: str) -> Dict[str, str]:
        title = meta_content(page, "ArticleTitle") or meta_content(page, "Articletitle")
        published = meta_content(page, "PubDate")
        source = meta_content(page, "ContentSource")
        body = ""
        m = self.body_re.search(page or "")
        if m:
            body = strip_tags(m.group("body"))
        return {
            "title": title,
            "published_at": _normalize_date(published),
            "official_source": source,
            "excerpt": body[: self.excerpt_max_chars],
        }

    # ------------------------------------------------------------------ 组装
    def build_item(self, row: Dict[str, str], *, detail: Dict[str, str],
                   detail_status: str, rank: int, collected_at: str) -> HotItem:
        title = (detail.get("title") or row.get("title") or "").strip()
        published = detail.get("published_at") or row.get("published_at") or ""
        return HotItem(
            source=self.name,
            adapter_key=self.adapter_key,
            source_url=row["url"],
            title=title,
            trend_id=None,
            hot_value=None,
            rank=rank,
            collected_at=collected_at,
            extra={
                # 指令四要求保存的五个字段，全部落在这里
                "official_source_url": row["url"],
                "official_source": (detail.get("official_source")
                                    or f"官方域名 {_host_of(row['url'])}"),
                "published_at": published,
                "collected_at": collected_at,
                "excerpt": detail.get("excerpt") or "",
                "detail_status": detail_status,
                "list_url": self.url,
                "source_host": _host_of(row["url"]),
                "evidence_kind": "official_notice",
            },
        )

    # ------------------------------------------------------------------ 其他
    def collect(self) -> List[HotItem]:
        result = self.fetch()
        items = self.parse(result)
        cleaned = [it for it in items if it.title.strip()]
        if not cleaned:
            raise SourceUnavailableError(
                f"[{self.name}] 所有通报标题为空，判定为不可用")
        return cleaned[: self.max_items]

    @staticmethod
    def _decode(result: HttpResult) -> str:
        raw = result.body or b""
        for enc in ("utf-8", "gb18030"):
            try:
                return raw.decode(enc)
            except UnicodeDecodeError:
                continue
        return raw.decode("utf-8", errors="replace")

    def _referer(self) -> Optional[str]:  # noqa: D102 - 官方站点不校验 Referer
        return None


def _host_of(url: str) -> str:
    from urllib.parse import urlparse
    try:
        return (urlparse(str(url or "")).hostname or "").lower()
    except ValueError:
        return ""


def _normalize_date(value: str) -> str:
    """把 ``2026-10-31 17:30`` / ``2026-10-31`` 统一成 ISO 8601（带时区）。"""
    text = str(value or "").strip()
    if not text:
        return ""
    m = re.match(r"(\d{4})-(\d{1,2})-(\d{1,2})(?:[ T](\d{1,2}):(\d{2}))?", text)
    if not m:
        return ""
    y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
    hh = int(m.group(4) or 0)
    mm = int(m.group(5) or 0)
    return f"{y:04d}-{mo:02d}-{d:02d}T{hh:02d}:{mm:02d}:00+08:00"


# --------------------------------------------------------------------- 具体来源
class CcdiNoticeAdapter(HtmlOfficialNoticeAdapter):
    """中央纪委国家监委网站 —— 审查调查栏目。

    实测（2026-11-02）：
    * 列表页 ``https://www.ccdi.gov.cn/scdcn/``，结构为
      ``<li><a href="./zggb/zjsc/202611/t20261101_519869.html">标题</a>…<span>2026-10-31</span></li>``
    * 详情页含 ``<meta name="ArticleTitle"|"PubDate"|"ContentSource">``
      与 ``<div class="content">`` 正文。

    免费、公开、无需登录、无 API Key。
    """

    adapter_key = "ccdi_notice"
    official_domains = ("ccdi.gov.cn",)


class CcdiLocalNoticeAdapter(CcdiNoticeAdapter):
    """中央纪委网站的地方/部委通报栏目（同一主站，同一域名白名单）。"""

    adapter_key = "ccdi_local_notice"


#: 官方来源适配器注册表 —— **与 ``adapters.ADAPTER_REGISTRY`` 完全隔离**
OFFICIAL_ADAPTER_REGISTRY: Dict[str, type[HtmlOfficialNoticeAdapter]] = {
    CcdiNoticeAdapter.adapter_key: CcdiNoticeAdapter,
    CcdiLocalNoticeAdapter.adapter_key: CcdiLocalNoticeAdapter,
}

#: 所有官方适配器用到的域名并集（供审核层做"这是不是官方域名"的快速判断）
OFFICIAL_DOMAINS: Tuple[str, ...] = tuple(sorted({
    d for cls in set(OFFICIAL_ADAPTER_REGISTRY.values())
    for d in cls.official_domains
}))


def build_official_adapter(source: OfficialSourceConfig, http: HttpClient, *,
                           max_items: int = 50, max_detail_fetch: int = 20,
                           timezone: str = "Asia/Shanghai"
                           ) -> Optional[HtmlOfficialNoticeAdapter]:
    cls = OFFICIAL_ADAPTER_REGISTRY.get(getattr(source, "adapter", ""))
    if cls is None:
        return None
    return cls(source, http, max_items=max_items,
               max_detail_fetch=max_detail_fetch, timezone=timezone)


@dataclass
class OfficialCollectResult:
    items: List[HotItem] = field(default_factory=list)
    outcomes: List[OfficialCollectOutcome] = field(default_factory=list)
    started_at: str = ""
    finished_at: str = ""

    @property
    def any_success(self) -> bool:
        return any(o.ok for o in self.outcomes)

    def stats(self) -> Dict[str, Any]:
        return {
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "sources": [o.to_dict() for o in self.outcomes],
            "notice_count": len(self.items),
        }


def collect_official(sources: Sequence[OfficialSourceConfig], *,
                     http: Optional[HttpClient] = None,
                     max_items: int = 50,
                     max_detail_fetch: int = 20,
                     timezone: str = "Asia/Shanghai") -> OfficialCollectResult:
    """跑一遍官方来源，返回结果（**不写库**，写库在 ``ttauto.queue.evidence``）。"""
    result = OfficialCollectResult(started_at=now_iso(timezone))
    for src in sources:
        if not getattr(src, "enabled", True):
            continue
        adapter = build_official_adapter(
            src, http or HttpClient(), max_items=max_items,
            max_detail_fetch=max_detail_fetch, timezone=timezone)
        if adapter is None:
            result.outcomes.append(OfficialCollectOutcome(
                name=src.name, adapter=src.adapter, ok=False,
                error=f"未知官方适配器 {src.adapter!r}", error_type="UnknownAdapter"))
            continue
        try:
            items = adapter.collect()
        except Exception as exc:  # noqa: BLE001
            result.outcomes.append(OfficialCollectOutcome(
                name=src.name, adapter=src.adapter, ok=False,
                error=str(exc)[:300], error_type=type(exc).__name__))
            continue
        detail_ok = sum(1 for it in items
                        if (it.extra or {}).get("detail_status") == "OK")
        result.items.extend(items)
        result.outcomes.append(OfficialCollectOutcome(
            name=src.name, adapter=src.adapter, ok=True,
            notice_count=len(items), detail_ok=detail_ok,
            detail_failed=len(items) - detail_ok))
    result.finished_at = now_iso(timezone)
    return result


__all__ = [
    "OfficialSourceConfig", "OfficialCollectOutcome", "OfficialCollectResult",
    "HtmlOfficialNoticeAdapter", "CcdiNoticeAdapter", "CcdiLocalNoticeAdapter",
    "OFFICIAL_ADAPTER_REGISTRY", "OFFICIAL_DOMAINS",
    "build_official_adapter", "collect_official",
    "host_in", "strip_tags", "meta_content",
]
