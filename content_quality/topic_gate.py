"""§3 选题审核：进入生成之前，先把"这个热点值不值得做、能不能做"判掉。

10 项检查（逐条对应指令）：
    1. 是否真实存在          2. 是否有可核验发布时间
    3. 是否仍然有效          4. 来源是否可追溯
    5. 是否有多个来源互证    6. 是否为旧闻重炒
    7. 是否标题党/误导扩散   8. 是否适配目标受众
    9. 是否具备内容价值      10. 是否与近期已发布重复

关键约束（写在代码里，不只是文档里）：
* **不得把模型生成的摘要当作原始证据。** 证据必须来自采集器原始载荷
  （``source_url`` / ``collected_at`` / 原始标题 / 原始 extra）。
  载荷里带 ``*_by_model`` / ``llm_`` 前缀的字段一律视为不可用证据。
* **无法核验或时间不明的选题 → NEEDS_REVIEW**，不是 PASS，也不是 REJECT。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone as dt_timezone
from difflib import SequenceMatcher
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

from .config import ReviewConfig
from .models import (
    CHECK_FAIL,
    CHECK_NEEDS_REVIEW,
    CHECK_PASS,
    SEVERITY_BLOCKING,
    SEVERITY_MAJOR,
    SEVERITY_MINOR,
    CheckResult,
    Finding,
    ReviewContext,
)
from .ruleset import default_ruleset

CHECKER = "topic_gate"

#: 采集器已知的可信来源适配器名（与 config.collector.DEFAULT_SOURCES 对齐）
TRUSTED_ADAPTERS = frozenset({
    "douyin_billboard", "douyin_web_hot", "toutiao_hot_board",
})

#: 每个可信适配器**允许出现的接口域名**（V4.1.2 / F-02）。
#: 用途：识破「声明可信适配器类型 + 伪造域名」——只信 adapter_key 而不看域名，
#: 等于允许任意 URL 挂一个白名单类型就能通过来源检查。
ADAPTER_TRUSTED_HOSTS: Dict[str, tuple] = {
    "douyin_billboard": ("iesdouyin.com", "douyin.com"),
    "douyin_web_hot": ("douyin.com",),
    "toutiao_hot_board": ("toutiao.com",),
}

#: 允许的 URL 协议。``http`` 允许但会记一条 minor（来源安全策略：优先 https）。
ALLOWED_URL_SCHEMES = ("http", "https")


def normalize_adapter_key(value: Any) -> str:
    """标准化适配器标识：去空白、转小写。空值返回空串（空串永远不在白名单里）。"""
    return str(value or "").strip().lower()


def normalize_host(value: str) -> str:
    """标准化主机名：小写、去尾点、去掉 ``www.`` 前缀。"""
    host = str(value or "").strip().lower().rstrip(".")
    if host.startswith("www."):
        host = host[4:]
    return host


def host_matches(host: str, domains: Any) -> bool:
    """主机名是否属于给定域名（含子域）。域名先标准化，避免 ``WWW.`` 绕过。"""
    h = normalize_host(host)
    if not h:
        return False
    for raw in domains or ():
        d = normalize_host(raw)
        if d and (h == d or h.endswith("." + d)):
            return True
    return False


def validate_url(raw: Any) -> tuple:
    """校验并标准化 URL，返回 ``(scheme, host, problem)``。

    ``problem`` 非空即表示不合法，调用方必须按**失败关闭**处理——这正是
    V4.1.2 修的那个洞：旧实现只判断"URL 非空"，于是 ``"abc"`` / ``"not a url"``
    这类字符串既解析不出主机名，又不触发任何 finding，最后被当成 PASS。
    """
    text = str(raw or "").strip()
    if not text:
        return "", "", "missing"
    if any(ch.isspace() for ch in text):
        return "", "", "contains_whitespace"
    try:
        parsed = urlparse(text)
    except ValueError:
        return "", "", "unparsable"
    scheme = (parsed.scheme or "").strip().lower()
    if not scheme:
        return "", "", "missing_scheme"
    if scheme not in ALLOWED_URL_SCHEMES:
        return scheme, "", f"scheme_not_allowed:{scheme}"
    host = (parsed.hostname or "").strip().lower()
    if not host:
        return scheme, "", "no_host"
    if "." not in host:
        return scheme, host, "host_not_fqdn"
    if len(host) > 253 or any(c in host for c in " /\\"):
        return scheme, host, "host_invalid"
    return scheme, host, ""

#: 载荷里出现这些键，说明是模型生成物，不能当原始证据
_MODEL_DERIVED_KEYS = ("summary_by_model", "model_summary", "llm_summary",
                       "ai_summary", "rewritten_title", "llm_title")

#: 与 :data:`ttauto.collector.news.PUB_MISSING` 取值一致。
#: 单独定义而不是 import，是为了让 content_quality 不依赖采集器实现细节
#: （审核模块只认载荷字段，不认某个具体采集器的类）。
_PUB_STATUS_MISSING = "MISSING"


def _parse_ts(value: Any) -> Optional[datetime]:
    if not value:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=dt_timezone(timedelta(hours=8)))
    return dt


def _similar(a: str, b: str) -> float:
    if not a or not b:
        return 0.0
    return SequenceMatcher(None, a, b).ratio()


@dataclass
class TopicEvidence:
    """选题证据包。**只允许装原始采集物，不允许装模型输出。**"""

    original_url: str = ""
    collected_at: str = ""
    #: **原文发布时间**（V4.2-B1 新增）。只能来自原文本身（RSS 的 pubDate、
    #: 页面 meta/时间区），取不到就是空串。**绝不能填成本系统抓取的时间。**
    #: 与 ``collected_at``（本系统抓取时间）语义完全分离。
    published_at: str = ""
    #: 发布时间的判定结论：``OK`` / ``MISSING``（已尝试但原文没有）/ ``""``（不适用，
    #: 例如热榜条目结构上就没有发布时间字段）。
    published_at_status: str = ""
    #: 新闻正文可用性：``OK`` / ``UNAVAILABLE`` / ``""``（非新闻类选题）。
    news_content_status: str = ""
    original_title: str = ""
    source_platform: str = ""
    #: 稳定适配器类型标识（config.collector.sources[].adapter）。可信来源按**类型**判断，
    #: 实例名 source_platform 可被改名，不能作为安全判据。
    adapter_key: str = ""
    trend_id: str = ""
    hot_value: Any = None
    rank: Any = None
    evidence_origin: str = "collector_payload"
    model_derived_fields: List[str] = None  # type: ignore[assignment]
    raw_excerpt: str = ""

    # ---- V4.2-B1.2：新闻来源身份（只记录，不定级）----
    #: 是否带 ``news`` 段（= 新闻类选题）
    has_news: bool = False
    #: 来源键与展示名（``source_key`` 是注册表主键）
    news_source_key: str = ""
    news_source_name: str = ""
    #: 事件键（跨任务聚合用；热榜没有）
    news_event_key: str = ""
    #: 正文身份（用于转载/独立来源判定与指纹）
    news_content_sha256: str = ""
    news_content_status: str = ""
    news_final_url: str = ""
    news_is_reprint: bool = False
    news_independent_source: bool = False

    def __post_init__(self) -> None:
        if self.model_derived_fields is None:
            self.model_derived_fields = []

    @property
    def usable(self) -> bool:
        return bool(self.original_url and self.original_title)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "original_url": self.original_url,
            "collected_at": self.collected_at,
            "published_at": self.published_at,
            "published_at_status": self.published_at_status,
            "news_content_status": self.news_content_status,
            "original_title": self.original_title,
            "source_platform": self.source_platform,
            "adapter_key": self.adapter_key,
            "trend_id": self.trend_id,
            "hot_value": self.hot_value,
            "rank": self.rank,
            "evidence_origin": self.evidence_origin,
            "model_derived_fields": list(self.model_derived_fields or []),
            "raw_excerpt": self.raw_excerpt,
            "usable_as_evidence": self.usable,
            "has_news": self.has_news,
            "news_source_key": self.news_source_key,
            "news_source_name": self.news_source_name,
            "news_content_status": self.news_content_status,
            "news_content_sha256": self.news_content_sha256,
            "news_is_reprint": self.news_is_reprint,
            "news_independent_source": self.news_independent_source,
        }


def extract_evidence(ctx: ReviewContext) -> TopicEvidence:
    """从采集器原始载荷里抽取证据。**这是唯一合法的证据来源。**

    V4.2-B1：新闻类选题的正文/发布时间/来源身份在 ``payload["news"]`` 里
    （见 :meth:`ttauto.collector.news.NewsItem.news_block`）。这里只读原始字段，
    **不读取任何模型生成的摘要**——``news`` 块由采集器写入，不是模型产物。
    """
    topic = ctx.topic or {}
    extra = topic.get("extra") or {}
    news = topic.get("news") or {}
    if not isinstance(news, dict):
        news = {}
    derived = [k for k in extra if any(m in str(k) for m in _MODEL_DERIVED_KEYS)]
    raw_bits = []
    for key in ("title", "source", "source_url", "hot_value", "rank", "collected_at"):
        if topic.get(key) is not None:
            raw_bits.append(f"{key}={topic.get(key)}")
    if news:
        for key in ("published_at", "published_at_status", "content_status"):
            if news.get(key):
                raw_bits.append(f"news.{key}={news.get(key)}")
    return TopicEvidence(
        original_url=str(topic.get("source_url") or ""),
        collected_at=str(topic.get("collected_at") or ""),
        published_at=str(news.get("published_at") or ""),
        published_at_status=str(news.get("published_at_status") or ""),
        news_content_status=str(news.get("content_status") or ""),
        original_title=str(topic.get("title") or ""),
        source_platform=str(topic.get("source") or ""),
        adapter_key=str(topic.get("adapter_key") or ""),
        trend_id=str(topic.get("trend_id") or ""),
        hot_value=topic.get("hot_value"),
        rank=topic.get("rank"),
        model_derived_fields=derived,
        raw_excerpt="; ".join(raw_bits)[:300],
        has_news=bool(news),
        news_source_key=str(news.get("source_key") or ""),
        news_source_name=str(news.get("source_name") or ""),
        news_event_key=str(news.get("event_key") or ""),
        news_content_sha256=str(news.get("content_sha256") or ""),
        news_final_url=str(news.get("final_url") or ""),
        news_is_reprint=bool(news.get("is_reprint")),
        news_independent_source=bool(news.get("independent_source")),
    )


def _finding(code: str, message: str, *, severity: str, location: str,
             evidence: str, suggestion: str, basis: str,
             auto_fixable: bool = False) -> Finding:
    return Finding(
        code=code, message=message, severity=severity, location=location,
        evidence=evidence, suggestion=suggestion, basis=basis,
        auto_fixable=auto_fixable, checker=CHECKER,
    )


# ============================================================ 时效判定（共用一个实现）
#
# V4.2 Phase 1-R：把"时效"拆成**两个互不替代**的概念，并只在这里实现一次。
# 消费者（``topic_gate.check`` 与 ``fact_checker.check`` / 写作前置闸门）都调用
# :func:`evaluate_freshness`，各自只做"中性 code → 本层 code"的命名映射。
# 这样既满足"两套时间规则"，又不产生第二套时间校验器。
#
#   publication_freshness  原文发布时间是否还在有效期内 —— 决定能不能当"当前新闻"
#   collection_freshness   我方采集快照是否过期 —— 防止旧快照被反复复用
#
# 三个时间字段**语义不同，不得互相顶替**：
#   ``published_at``  原文发布时刻（来源声称）
#   ``collected_at``  我方采集时刻（任务载荷顶层）
#   ``fetched_at``    活动正文抓取时刻（``news.collected_at``，逐条落库）

#: 内容在时效上的角色。旧闻不是一律丢弃：历史背景与知识科普允许长期有效，
#: 但**必须被标记为历史/非时效证据**，不得冒充当前新闻。
ROLE_CURRENT_NEWS = "current_news"
ROLE_HISTORICAL = "historical_background"
ROLE_KNOWLEDGE = "knowledge"
FRESHNESS_ROLES = (ROLE_CURRENT_NEWS, ROLE_HISTORICAL, ROLE_KNOWLEDGE)

#: 发布时间允许的"未来"容差。超过即视为时钟异常/伪造，阻断。
FUTURE_TOLERANCE_MINUTES = 30

#: 中性 code（不含任何一层的业务前缀，便于两层各自映射）
F_PUB_FRESH = "PUBLISHED_FRESH"
F_PUB_STALE = "PUBLISHED_STALE"
F_PUB_MISSING = "PUBLISHED_MISSING"
F_PUB_UNAVAILABLE = "PUBLISHED_UNAVAILABLE"
F_PUB_INVALID = "PUBLISHED_INVALID"
F_PUB_FUTURE = "PUBLISHED_FUTURE"
F_PUB_MIXED = "PUBLISHED_MIXED_SOURCES"
F_COL_MISSING = "COLLECTED_MISSING"
F_COL_STALE = "COLLECTED_STALE"
F_COL_SKEW = "COLLECTED_SKEW"


@dataclass(frozen=True)
class FreshnessItem:
    """一条时效判定（单个时间维度或单个来源）。"""

    code: str
    severity: str
    blocking: bool
    message: str
    basis_field: str
    evidence: str

    def to_dict(self) -> Dict[str, Any]:
        return {
            "code": self.code,
            "severity": self.severity,
            "blocking": self.blocking,
            "message": self.message,
            "basis_field": self.basis_field,
            "evidence": self.evidence,
        }


@dataclass(frozen=True)
class FreshnessVerdict:
    """一次完整的时效判定。**七项都可读**，不是一个布尔。"""

    role: str
    applicable: bool
    publication: Dict[str, Any]
    collection: Dict[str, Any]
    items: tuple
    sources: tuple = ()

    @property
    def blocked(self) -> bool:
        return any(i.blocking for i in self.items)

    @property
    def needs_review(self) -> bool:
        return any(i.severity == SEVERITY_MAJOR for i in self.items)

    @property
    def codes(self) -> tuple:
        return tuple(i.code for i in self.items)

    @property
    def blocking_codes(self) -> tuple:
        return tuple(i.code for i in self.items if i.blocking)

    @property
    def usable_as_current_news(self) -> bool:
        """能否充当**当前新闻**证据。

        ``publication.status == "FRESH"`` 且未被判为历史/非时效角色。
        旧闻可以是背景资料，但这里必须是 False。
        """
        return (self.role == ROLE_CURRENT_NEWS
                and self.publication.get("status") == "FRESH")

    def to_dict(self) -> Dict[str, Any]:
        return {
            "role": self.role,
            "applicable": self.applicable,
            "publication": dict(self.publication),
            "collection": dict(self.collection),
            "items": [i.to_dict() for i in self.items],
            "sources": [dict(s) for s in self.sources],
            "blocked": self.blocked,
            "needs_review": self.needs_review,
            "codes": list(self.codes),
            "usable_as_current_news": self.usable_as_current_news,
        }


def freshness_role(topic: Any) -> str:
    """内容角色。显式声明优先，否则新闻载荷一律按"当前新闻"。"""
    topic = topic if isinstance(topic, dict) else {}
    extra = topic.get("extra") if isinstance(topic.get("extra"), dict) else {}
    declared = str(extra.get("content_role") or topic.get("content_role") or "").strip().lower()
    if declared in FRESHNESS_ROLES:
        return declared
    return ROLE_CURRENT_NEWS


def _item(code: str, severity: str, message: str, *, basis_field: str,
          evidence: str = "") -> FreshnessItem:
    return FreshnessItem(code=code, severity=severity,
                         blocking=severity == SEVERITY_BLOCKING,
                         message=message, basis_field=basis_field,
                         evidence=evidence)


def evaluate_freshness(topic: Any, *, cfg: Optional[ReviewConfig] = None,
                       now: Optional[datetime] = None,
                       content_type: str = "") -> FreshnessVerdict:
    """判定 ``publication_freshness`` 与 ``collection_freshness``。

    ## 规则（对应 Phase 1-R 指令四）

    1. 发布时间在窗口内 → 可作当前新闻证据；
    2. 发布时间超窗 → **不得**作当前新闻证据；角色为历史背景/知识科普时降级为
       ``HISTORICAL_ONLY``（非阻断），否则阻断；
    3. 发布时间缺失 → ``PUBLISHED_MISSING``，**绝不回退到采集时间**，
       当前新闻场景直接阻断；
    4. 发布时间格式错误 → ``PUBLISHED_INVALID`` 阻断；
    5. 发布时间晚于 now + 容差 → ``PUBLISHED_FUTURE`` 阻断并留痕；
    6. 历史新闻只能当背景（见 2）；
    7. 多来源：取**最老**的来源作为结论依据。一个来源新鲜**不能**把另一个过期
       来源"提鲜"——过期来源单独标 ``stale`` 并记录，整体转人工。

    ``collection_freshness`` 独立判定：采集快照超窗即 ``COLLECTED_STALE``，
    防止旧采集数据被反复使用；采集时间缺失为 ``COLLECTED_MISSING``。
    """
    cfg = cfg or ReviewConfig()
    topic = topic if isinstance(topic, dict) else {}
    now = now or datetime.now(dt_timezone(timedelta(hours=8)))
    news = topic.get("news") if isinstance(topic.get("news"), dict) else {}
    role = freshness_role(topic)

    pub_window = int(getattr(cfg, "stale_news_days", 7) or 7)
    col_window = int(getattr(cfg, "collection_max_age_days", 7) or 7)
    long_window = int(getattr(cfg, "background_max_age_days", 3650) or 3650)
    window = long_window if role in (ROLE_HISTORICAL, ROLE_KNOWLEDGE) else pub_window

    items: List[FreshnessItem] = []
    publication: Dict[str, Any] = {
        "status": "NOT_APPLICABLE",
        "window_days": window,
        "age_days": None,
        "basis_field": "published_at",
        "historical_only": role in (ROLE_HISTORICAL, ROLE_KNOWLEDGE),
        "content_type": content_type,
    }
    collection: Dict[str, Any] = {
        "status": "UNKNOWN", "window_days": col_window, "age_days": None,
        "basis_field": "collected_at",
    }
    sources: List[Dict[str, Any]] = []

    # ---------------- publication_freshness ----------------
    if news:
        raw_pub = str(news.get("published_at") or "").strip()
        pub_status_field = str(news.get("published_at_status") or "").strip()
        pub_ts = _parse_ts(raw_pub)

        ages: List[float] = []
        if raw_pub and pub_ts is None:
            publication.update(status="INVALID", basis_field="published_at")
            items.append(_item(
                F_PUB_INVALID, SEVERITY_BLOCKING,
                f"发布时间无法解析（{raw_pub!r}），无法判断时效性，按阻断处理",
                basis_field="published_at", evidence=raw_pub[:80]))
        elif pub_ts is None:
            publication.update(
                status="MISSING" if pub_status_field == _PUB_STATUS_MISSING else "UNAVAILABLE",
                basis_field="published_at")
            if role == ROLE_CURRENT_NEWS:
                items.append(_item(
                    F_PUB_MISSING, SEVERITY_BLOCKING,
                    "当前新闻场景要求可核验的原文发布时间，但该条缺失"
                    "（采集时间不能替代发布时间，因此不得视为新鲜）",
                    basis_field="published_at",
                    evidence=(f"published_at_status={pub_status_field or '(空)'}；"
                              f"collected_at={topic.get('collected_at') or '(空)'}")))
            else:
                items.append(_item(
                    F_PUB_UNAVAILABLE, SEVERITY_MINOR,
                    "该内容角色不要求硬性时效，但缺少原文发布时间，已降级为无时效证据",
                    basis_field="published_at"))
        else:
            age_days = (now - pub_ts).total_seconds() / 86400.0
            publication.update(age_days=round(age_days, 2), basis_field="published_at")
            if age_days < -(FUTURE_TOLERANCE_MINUTES / 1440.0):
                publication["status"] = "FUTURE"
                items.append(_item(
                    F_PUB_FUTURE, SEVERITY_BLOCKING,
                    f"发布时间晚于当前时间 {-age_days:.1f} 天，时钟异常或时间被伪造，按阻断处理",
                    basis_field="published_at", evidence=raw_pub))
            elif age_days > window:
                publication["status"] = "STALE"
                if role == ROLE_CURRENT_NEWS:
                    items.append(_item(
                        F_PUB_STALE, SEVERITY_BLOCKING,
                        f"距原文发布时间已 {age_days:.1f} 天，超过 {window} 天时效线，"
                        "不得作为当前新闻证据（旧闻不得冒充新闻）",
                        basis_field="published_at", evidence=raw_pub))
                else:
                    publication["historical_only"] = True
                    items.append(_item(
                        F_PUB_UNAVAILABLE, SEVERITY_MINOR,
                        f"距原文发布时间已 {age_days:.1f} 天，仅可作为历史/背景资料，"
                        "不得充当当前新闻证据",
                        basis_field="published_at", evidence=raw_pub))
            else:
                publication["status"] = "FRESH"
            ages.append(age_days)

        # ---- 多来源：过期来源不得被新鲜来源"提鲜" ----
        merged = topic.get("merged_sources") or []
        for entry in merged if isinstance(merged, (list, tuple)) else ():
            if not isinstance(entry, dict):
                continue
            m_key = str(entry.get("source_key") or entry.get("source_name") or "")
            m_raw = str(entry.get("published_at") or "").strip()
            m_ts = _parse_ts(m_raw)
            rec = {"source_key": m_key, "published_at": m_raw,
                   "age_days": None, "status": "UNKNOWN"}
            if m_raw and m_ts is None:
                rec["status"] = "INVALID"
            elif m_ts is None:
                rec["status"] = "UNAVAILABLE"
            else:
                m_age = (now - m_ts).total_seconds() / 86400.0
                rec["age_days"] = round(m_age, 2)
                rec["status"] = "STALE" if m_age > window else "FRESH"
                ages.append(m_age)
            sources.append(rec)

        stale_sources = [s for s in sources if s["status"] == "STALE"]
        if stale_sources and publication["status"] == "FRESH":
            names = "、".join(s["source_key"] or "?" for s in stale_sources)
            # 阻断而非"转人工"：一个来源新鲜**不能**把另一个过期来源提鲜，
            # 而"哪个来源算数"没有可自动判定的答案 —— 不确定即阻断
            # （与 :mod:`fact_checker` 的失败关闭口径一致）。
            items.append(_item(
                F_PUB_MIXED, SEVERITY_BLOCKING,
                f"多来源发布时间互相矛盾：{names} 已超过 {window} 天时效线，"
                "不能因为主来源新鲜就把它一并视为新鲜",
                basis_field="published_at",
                evidence="; ".join(f"{s['source_key']}={s['published_at']}"
                                   for s in stale_sources)[:200]))
            publication["mixed_sources"] = True
            publication["stale_sources"] = [s["source_key"] for s in stale_sources]

        if ages:
            publication["max_age_days"] = round(max(ages), 2)
    else:
        # 热榜条目结构上就没有发布时间字段：不是数据缺陷，只降分不拦截，
        # 但必须留痕，避免"没有发布时间"被当成"发布时间合格"。
        items.append(_item(
            F_PUB_UNAVAILABLE, SEVERITY_MINOR,
            "该来源不提供原文发布时间，时效性只能以采集时间近似判断",
            basis_field="published_at",
            evidence=f"source={(topic.get('source') or '(空)')} / "
                     f"adapter={(topic.get('adapter_key') or '(空)')}"))

    # ---------------- collection_freshness ----------------
    col_raw = str(topic.get("collected_at") or "").strip()
    col_ts = _parse_ts(col_raw)
    if col_ts is None:
        collection.update(status="UNKNOWN", basis_field="collected_at")
        items.append(_item(
            F_COL_MISSING, SEVERITY_MAJOR,
            "采集时间缺失或无法解析，无法判断采集快照是否过期",
            basis_field="collected_at", evidence=col_raw[:80]))
    else:
        col_age = (now - col_ts).total_seconds() / 86400.0
        collection.update(age_days=round(col_age, 2), basis_field="collected_at")
        if col_age > col_window:
            collection["status"] = "STALE"
            items.append(_item(
                F_COL_STALE, SEVERITY_BLOCKING,
                f"距采集时刻已 {col_age:.1f} 天，超过 {col_window} 天快照有效期，"
                "旧采集快照不得被复用",
                basis_field="collected_at", evidence=col_raw))
        else:
            collection["status"] = "FRESH"

    # 活动正文抓取时刻（``news.collected_at``）与顶层采集时间必须一致；
    # 不一致时**不**取任何一个去顶替，而是留痕待查。
    fetched_raw = str(news.get("collected_at") or "").strip() if news else ""
    if fetched_raw and col_raw:
        fetched_ts = _parse_ts(fetched_raw)
        if fetched_ts is not None and col_ts is not None:
            skew_min = abs((fetched_ts - col_ts).total_seconds()) / 60.0
            collection["fetched_at"] = fetched_raw
            collection["fetched_skew_minutes"] = round(skew_min, 1)
            if skew_min > 10:
                items.append(_item(
                    F_COL_SKEW, SEVERITY_MINOR,
                    f"正文抓取时刻与任务采集时刻相差 {skew_min:.0f} 分钟，"
                    "两者按各自字段留痕，不互相替代",
                    basis_field="fetched_at", evidence=fetched_raw))

    return FreshnessVerdict(role=role, applicable=bool(news),
                            publication=publication, collection=collection,
                            items=tuple(items), sources=tuple(sources))


#: 中性 code → ``topic_gate`` 既有 code（保持既有测试与日报口径不变）
_TOPIC_CODE = {
    F_PUB_STALE: "TOPIC_STALE",
    F_PUB_MISSING: "TOPIC_PUBLISHED_AT_MISSING",
    F_PUB_UNAVAILABLE: "TOPIC_PUBLISHED_AT_UNAVAILABLE",
    F_PUB_INVALID: "TOPIC_PUBLISHED_AT_INVALID",
    F_PUB_FUTURE: "TOPIC_PUBLISHED_AT_FUTURE",
    F_PUB_MIXED: "TOPIC_PUBLICATION_MIXED",
    F_COL_MISSING: "TOPIC_TIME_UNKNOWN",
    # 采集快照过期沿用既有 ``TOPIC_STALE``：对热榜类内容，"过期"本来就只能按
    # 采集时间判；与新闻类的 published_at 过期共用同一个用户可见 code，
    # 具体依据在 ``data["freshness"]`` 的 publication/collection 两块里区分。
    F_COL_STALE: "TOPIC_STALE",
    F_COL_SKEW: "TOPIC_COLLECTION_SKEW",
}


def check(ctx: ReviewContext, *, config: Optional[ReviewConfig] = None,
          now: Optional[datetime] = None) -> CheckResult:
    """执行 §3 的 10 项选题检查。"""
    cfg = config or ctx.config or ReviewConfig()
    topic = ctx.topic or {}
    ev = extract_evidence(ctx)
    # 时钟优先级：显式入参 > 上下文注入的测试时钟 > 系统时间。
    # Phase 1-R：引入 ``ReviewContext.now`` 是为了让时效判定可被固定，
    # 测试不再随真实日期漂移（此前 20 项用例因硬编码日期过线而失败）。
    # ---- REVISE 时钟 ③ ----
    # 旧实现把两种情况混为一谈：
    #   未注入（"")           → 用系统时间（生产行为，正确）
    #   注入但解析失败（垃圾） → **也**用系统时间（静默失败开放，错误）
    # 现在区分开：后者留下 blocking finding，最终结论必然被否决。
    _clock_unparsable = ""
    if now is None:
        _raw_clock = str(getattr(ctx, "now", "") or "").strip()
        if not _raw_clock:
            now = datetime.now(dt_timezone(timedelta(hours=8)))
        else:
            now = _parse_ts(_raw_clock)
            if now is None:
                _clock_unparsable = _raw_clock[:60]
                now = datetime.now(dt_timezone(timedelta(hours=8)))
    findings: List[Finding] = []       # blocking：单独即否决
    if _clock_unparsable:
        findings.append(_finding(
            "TOPIC_CLOCK_UNPARSABLE",
            "注入的判定时钟无法解析（{0!r}）：无法判定时效，按失败关闭处理".format(
                _clock_unparsable),
            severity=SEVERITY_BLOCKING, location="ctx.now",
            evidence=_clock_unparsable[:120],
            suggestion="检查 ReviewContext.now 的取值；不得让非法时钟退回系统时间",
            basis="Phase 1-S.2 §4.4：参数注入必须显式可判定，不得静默退回"))
    pending: List[Finding] = []        # major 且无法自动消解 → NEEDS_REVIEW
    minors: List[Finding] = []         # 只降分，不改变检查状态
    data: Dict[str, Any] = {"evidence": ev.to_dict(), "checks": {}}

    def mark(key: str, status: str, note: str = "") -> None:
        data["checks"][key] = {"status": status, "note": note}

    # ---- 1) 是否真实存在 ----
    if not ev.original_title.strip():
        findings.append(_finding(
            "TOPIC_TITLE_MISSING", "热点没有原始标题，无法确认选题真实存在",
            severity=SEVERITY_BLOCKING, location="topic.title", evidence="",
            suggestion="丢弃该任务，不得凭空补标题",
            basis="选题审核第 1 项：真实存在性（标题是唯一可核查锚点）"))
        mark("exists", "FAIL")
    elif not ev.original_url.strip():
        findings.append(_finding(
            "TOPIC_URL_MISSING", "热点没有来源链接，无法追溯",
            severity=SEVERITY_BLOCKING, location="topic.source_url", evidence="",
            suggestion="丢弃或先补齐来源链接",
            basis="选题审核第 4 项：来源可追溯"))
        mark("exists", "FAIL")
    else:
        mark("exists", "PASS")

    # ---- 1b) URL 必须是可解析的合法地址（V4.1.2 / F-02）----
    raw_url = ev.original_url.strip()
    url_scheme, url_host, url_problem = validate_url(raw_url)
    if raw_url and url_problem:
        findings.append(_finding(
            "TOPIC_URL_INVALID",
            f"来源链接不是可用的合法地址（{url_problem}），无法追溯也无法判定来源可信",
            severity=SEVERITY_BLOCKING, location="topic.source_url",
            evidence=raw_url[:120],
            suggestion="丢弃该任务，或补上真实可访问的 https 链接",
            basis="选题审核第 4 项：来源可追溯；V4.1.2：无法解析的 URL 一律失败关闭"))
        mark("url_valid", "FAIL", url_problem)
    elif raw_url:
        mark("url_valid", "PASS", f"{url_scheme}://{url_host}")
        if url_scheme == "http":
            minors.append(_finding(
                "TOPIC_URL_INSECURE", "来源链接使用 http，未加密传输",
                severity=SEVERITY_MINOR, location="topic.source_url",
                evidence=raw_url[:120],
                suggestion="优先使用 https 来源",
                basis="来源安全策略：优先 https（不单独否决）"))
    else:
        mark("url_valid", "UNKNOWN", "缺失")

    # ---- 2) 发布时间 & 3) 是否仍然有效 / 6) 是否旧闻重炒 ----
    # V4.2 Phase 1-R：这三项统一交给 ``evaluate_freshness``（与 ``fact_checker``
    # 和写作前置闸门**共用同一个实现**）。这里只做"中性 code → TOPIC_* code"映射，
    # 不重复实现任何时间规则。
    #
    # 与旧实现的差别（正是本轮要修的缺陷）：
    #   * 旧实现在发布日期缺失/不可解析时会**回退用 collected_at 算时效**，
    #     于是"刚采集到的 2022 年旧闻"被判成新鲜。现在 publication 与 collection
    #     分开判定，采集时间永远不能顶替发布时间；
    #   * 格式错误、未来时间、旧采集快照、多来源新旧不一致，以前没有判定，现在都有。
    verdict = evaluate_freshness(topic, cfg=cfg, now=now,
                                content_type=ctx.content_type)
    data["freshness"] = verdict.to_dict()
    pub = verdict.publication
    col = verdict.collection
    data["published_at_status"] = (
        "OK" if pub.get("status") == "FRESH"
        else "MISSING" if pub.get("status") == "MISSING"
        else "UNAVAILABLE" if pub.get("status") in ("UNAVAILABLE", "NOT_APPLICABLE")
        else str(pub.get("status") or ""))
    data["fresh_basis"] = "published_at" if verdict.applicable else "collected_at"
    if pub.get("age_days") is not None:
        data["age_days"] = pub["age_days"]

    # 兼容既有日报口径的 checks 区块
    pub_status = str(pub.get("status") or "")
    if not verdict.applicable:
        mark("published_at", "UNKNOWN", "来源不提供发布时间")
    elif pub_status == "FRESH":
        # note 必须是**原文发布时间本身**（既有日报/用例都按这个口径读）
        mark("published_at", "PASS", ev.published_at or str(pub.get("age_days")))
    elif pub_status in ("MISSING",):
        mark("published_at", "NEEDS_REVIEW", "原文无发布时间")
    elif pub_status == "STALE":
        # 当前新闻 → 阻断；历史/背景角色 → 允许但不作时效证据
        mark("published_at",
             "FAIL" if verdict.role == ROLE_CURRENT_NEWS else "UNKNOWN",
             f"{pub.get('age_days')} 天")
    else:
        mark("published_at", "FAIL" if verdict.blocked else "UNKNOWN", pub_status)
    mark("collected_at", "PASS" if col.get("status") == "FRESH" else "NEEDS_REVIEW",
         str(col.get("age_days") if col.get("age_days") is not None else ""))

    for item in verdict.items:
        code = _TOPIC_CODE.get(item.code, item.code)
        target = (findings if item.severity == SEVERITY_BLOCKING
                  else minors if item.severity == SEVERITY_MINOR else pending)
        target.append(_finding(
            code, item.message, severity=item.severity,
            location=f"topic.{item.basis_field}", evidence=item.evidence,
            suggestion=("改用窗口内的新闻；历史内容只能作背景资料，"
                        "确需发稿须人工确认后单独标注为历史回顾"
                        if item.code == F_PUB_STALE else
                        "补齐可核验的原文发布时间/重新采集；不得用采集时间代替"),
            basis="选题审核第 2/3/6 项：必须有可核验原文发布时间、仍有效、非旧闻重炒"
                  "（publication_freshness 与 collection_freshness 分开判定）"))

    # 热榜类（无 news 段）结构上没有"原文发布时间"，此处的"fresh"只反映
    # **采集快照**是否过期，并明确以 collected_at 为依据 —— 这与新闻类
    # "必须按 published_at 判时效"并不矛盾：两者判的是不同对象。
    if not verdict.applicable:
        fresh_ok = col.get("status") == "FRESH"
        fresh_basis = "collected_at"
        fresh_note = str(col.get("age_days"))
    else:
        fresh_ok = pub.get("status") == "FRESH"
        fresh_basis = "published_at"
        fresh_note = f"{pub.get('age_days')} 天（published_at）"
    mark("fresh", "PASS" if fresh_ok else ("FAIL" if verdict.blocked else "UNKNOWN"),
         fresh_note if fresh_ok else str(pub.get("status") or col.get("status")))
    data["fresh_basis"] = fresh_basis

    # ---- 4) 来源可信 ----
    # 可信判断基于**稳定适配器类型**（adapter_key），而不是可改名的实例名（source）。
    # 实例名（如 douyin_billboard_word）与白名单（douyin_billboard）分离后，
    # 判断必须用 adapter_key，否则合法来源会因改名被误判为不可信。
    #
    # V4.1.2 / F-02 加固：
    #   * 类型与域名必须**同时**成立（防止"声明白名单类型 + 伪造域名"）；
    #   * 任何"判定不了"的分支都必须留下 finding —— 旧实现在这里只
    #     ``mark(..., "UNKNOWN")`` 而不产生 finding，UNKNOWN 最终被当成 PASS。
    platform = str(topic.get("source") or "")
    adapter_key = normalize_adapter_key(ev.adapter_key)
    trust_key = adapter_key or normalize_adapter_key(platform)
    if trust_key in TRUSTED_ADAPTERS:
        expected_hosts = ADAPTER_TRUSTED_HOSTS.get(trust_key, ())
        if not url_host:
            pending.append(_finding(
                "TOPIC_SOURCE_UNVERIFIABLE",
                f"来源声明为可信适配器「{trust_key}」，但链接无法解析出主机名，无法核实",
                severity=SEVERITY_MAJOR, location="topic.source_url",
                evidence=f"adapter_key={trust_key} / url={raw_url[:80]} / problem={url_problem}",
                suggestion="补上可访问的原始链接后重跑审核",
                basis="V4.1.2：来源可信必须同时核验适配器类型与域名"))
            mark("trusted_source", "NEEDS_REVIEW", f"{trust_key}@(无主机名)")
        elif expected_hosts and not host_matches(url_host, expected_hosts):
            findings.append(_finding(
                "TOPIC_SOURCE_HOST_MISMATCH",
                f"来源声明为「{trust_key}」，但链接主机名「{url_host}」不属于该来源的登记域名",
                severity=SEVERITY_BLOCKING, location="topic.source_url",
                evidence=f"adapter_key={trust_key} / host={url_host} / "
                         f"允许域名={','.join(expected_hosts)}",
                suggestion="丢弃该任务；域名与声明来源不一致说明来源可能被伪造",
                basis="选题审核第 4 项；V4.1.2：白名单只匹配经过标准化的合法来源"))
            mark("trusted_source", "FAIL", f"{trust_key}≠{url_host}")
        else:
            mark("trusted_source", "PASS", f"{trust_key}@{url_host}")
    elif ev.has_news:
        # ---- V4.2-B1.2：新闻来源走「注册表准入」而不是「adapter 白名单」----
        #
        # 为什么不能复用上面那条：``adapter_key`` 对全部新闻源恒为 ``news_rss``，
        # 而白名单语义是「一个 adapter → 一组固定 host」。新闻源是用户可配置的
        # 开放集合，把 ``news_rss`` 加进白名单等于**任何被写进配置的 feed 都自动可信**。
        # 两套机制并存、互不替代：热榜白名单一个字符没动。
        from . import source_registry as sr

        profile = sr.resolve(topic)
        grade = profile.effective_status if profile else sr.SOURCE_UNKNOWN
        reason = profile.reason if profile else "resolve_failed"
        data["source_profile"] = profile.to_dict() if profile else {}
        if grade == sr.SOURCE_APPROVED:
            # **注意**：这里的 PASS 只表示"这家媒体可以作为证据材料"，
            # 不表示"这篇报道的事实成立"。红线见 source_registry 模块头。
            mark("trusted_source", "PASS", f"{ev.news_source_key}@approved")
        elif grade == sr.SOURCE_REJECTED:
            findings.append(_finding(
                "TOPIC_SOURCE_REJECTED",
                f"新闻来源「{ev.news_source_name or ev.news_source_key}」已被明确拒绝",
                severity=SEVERITY_BLOCKING, location="topic.news.source_key",
                evidence=f"source_key={ev.news_source_key} / reason={reason}",
                suggestion="丢弃该任务；已拒绝的来源不得再作为生产素材",
                basis="V4.2-B1.2 来源准入：SOURCE_REJECTED 为阻断级"))
            mark("trusted_source", "FAIL", "rejected")
        elif grade == sr.SOURCE_KNOWN:
            pending.append(_finding(
                "TOPIC_SOURCE_NOT_APPROVED",
                f"新闻来源「{ev.news_source_name or ev.news_source_key}」身份已确认但未获批，"
                "不得作为可引用事实来源",
                severity=SEVERITY_MAJOR, location="topic.news.source_key",
                evidence=f"source_key={ev.news_source_key} / grade={grade} / reason={reason}",
                suggestion="为该来源补审批依据（approval_basis/checked_at/approved_by）后重跑",
                basis="V4.2-B1.2：SOURCE_KNOWN 只代表身份确认，不代表可以引用其数字"))
            mark("trusted_source", "NEEDS_REVIEW", "known")
        else:
            pending.append(_finding(
                "TOPIC_SOURCE_UNTRUSTED",
                f"新闻来源「{ev.news_source_name or ev.news_source_key or url_host}」"
                "未登记或域名不匹配，正文不得作为可引用事实",
                severity=SEVERITY_MAJOR, location="topic.news.source_key",
                evidence=f"source_key={ev.news_source_key or '(空)'} / "
                         f"host={url_host or '(空)'} / grade={grade} / reason={reason}",
                suggestion="在 news.sources[].registry 中登记该来源并说明可信依据",
                basis="V4.2-B1.2：未准入来源的正文只能作背景，不得作为依据"))
            mark("trusted_source", "NEEDS_REVIEW", "unknown")
    elif url_host:
        # 非白名单来源不是错误，但需要人工确认
        pending.append(_finding(
            "TOPIC_SOURCE_UNTRUSTED", f"来源「{platform or url_host}」不在已登记的可信采集源内",
            severity=SEVERITY_MAJOR, location="topic.source",
            evidence=f"adapter_key={adapter_key or '(空)'} / source={platform} / host={url_host}",
            suggestion="补充该来源的可信度说明，或改用已登记采集源",
            basis="选题审核第 4 项：来源可追溯且可信"))
        mark("trusted_source", "NEEDS_REVIEW", platform or url_host)
    else:
        # 既不在白名单、也拿不到主机名 → 不允许"未判定"变成通过
        pending.append(_finding(
            "TOPIC_SOURCE_UNVERIFIABLE",
            "既无法确认来源类型，也无法从链接中解析出主机名，来源可信性无法判定",
            severity=SEVERITY_MAJOR, location="topic.source",
            evidence=f"adapter_key={adapter_key or '(空)'} / source={platform or '(空)'} / "
                     f"url={raw_url[:80] or '(空)'}",
            suggestion="补齐来源信息后重跑审核；无法补齐则淘汰",
            basis="V4.1.2：UNKNOWN 不得转换成 PASS"))
        mark("trusted_source", "NEEDS_REVIEW", "无法判定")

    # ---- 4b) 证据不得来自模型 ----
    if ev.model_derived_fields:
        pending.append(_finding(
            "TOPIC_EVIDENCE_MODEL_DERIVED",
            "载荷中存在模型生成的标题/摘要字段，不能作为原始证据",
            severity=SEVERITY_MAJOR, location="topic.extra",
            evidence=", ".join(ev.model_derived_fields),
            suggestion="只使用采集器原始字段作为证据",
            basis="§3 明确「不得将模型生成的摘要当作原始证据」"))

    # ---- 4c) 新闻正文可用性（V4.2-B1）----
    # 只有在载荷**明确带有 news 块**时才判定：热榜选题没有正文概念，
    # 不能因为"没有正文"就把全部热榜选题拦掉。
    # 新闻选题若正文不可用，后续写作只能靠模型补，必须失败关闭。
    if ev.news_content_status:
        if ev.news_content_status == "OK":
            mark("news_content", "PASS")
        else:
            findings.append(_finding(
                "TOPIC_NEWS_CONTENT_UNAVAILABLE",
                f"新闻正文不可用（content_status={ev.news_content_status}），"
                "无法据此写出可核查的稿件",
                severity=SEVERITY_BLOCKING, location="topic.news.content_status",
                evidence=f"content_status={ev.news_content_status}",
                suggestion="等正文采集成功后再进入写作；禁止由模型补写正文",
                basis="V4.2-B1：正文缺失一律失败关闭，禁止模型补正文"))
            mark("news_content", "FAIL", ev.news_content_status)
    else:
        mark("news_content", "N/A", "非新闻选题")

    # ---- 5) 多源互证 ----
    # V4.2-B1.2：计数必须按**独立来源**而不是"列表长度"。
    # 旧实现直接 ``len(merged_sources)``：同一篇转载稿出现在两家转载站上，
    # 就会被算成 2 个来源，于是"单一来源"凭空通过多源互证。
    # 现在按 host / content_sha256 去重，显式转载与 not-independent 一律排除，
    # 并把被排除的条目与原因写进 data —— 否则"为什么只有 1 个来源"无法复核。
    corroborating = topic.get("merged_sources") or topic.get("corroborating_sources") or []
    from . import source_registry as sr_multi
    corr_count, corr_excluded = sr_multi.independent_source_count(corroborating)
    data["corroborating_sources"] = corr_count
    data["corroborating_excluded"] = corr_excluded
    data["corroborating_raw_count"] = (len(corroborating)
                                       if isinstance(corroborating, (list, tuple, set))
                                       else 0)
    if corr_count >= 2:
        mark("multi_source", "PASS", str(corr_count))
    elif corr_count == 1:
        mark("multi_source", "PARTIAL", "1")
    else:
        # 单一来源不算错——热榜本身就是单源。但必须在报告里留痕。
        #
        # V4.2-B1.3 更正：这里**降分留痕，不单独否决**（``SEVERITY_MINOR``）。
        # B1.2 的注释曾写成"单一来源永远拿不到 PASS"，与实现不符：
        # ``MINOR`` 不进 ``blocking`` / ``major``，最终状态仍可能是 PASS。
        # 实测：SOURCE_APPROVED + 正文合法 + 单源 → topic_gate = PASS
        # （``corroborating_sources=0``、``multi_source=SINGLE`` 都会写进 data）。
        # 结论以代码为准：单源 = 降分 + 可复核的留痕，不是否决条件。
        minors.append(_finding(
            "TOPIC_SINGLE_SOURCE", "该选题只有单一来源，无第二来源互证",
            severity=SEVERITY_MINOR, location="topic", evidence=ev.source_platform,
            suggestion="若为正点新闻/争议事件，补充第二来源",
            basis="选题审核第 5 项：多源互证（单一来源降分，不单独否决）"))
        mark("multi_source", "SINGLE")

    # ---- 7) 标题党/误导扩散 ----
    rs = ctx.ruleset or default_ruleset()
    title_hits = [h for h in rs.hit(ctx.title or ev.original_title)
                  if h.rule.rule_id in ("PLAT-001",)]
    if title_hits:
        findings.append(_finding(
            "TOPIC_CLICKBAIT", "热榜标题本身带有夸张/诱导词，直接沿用会构成标题党",
            severity=SEVERITY_BLOCKING, location="topic.title",
            evidence=title_hits[0].sentence,
            suggestion="重写标题，只陈述正文能支持的事实",
            basis=f"规则 {title_hits[0].rule.rule_id}@{title_hits[0].rule.version}；"
                  "选题审核第 7 项")
        )
        mark("clickbait", "FAIL")
    else:
        mark("clickbait", "PASS")

    # ---- 8) 受众契合 ----
    title_len = len((ctx.title or ev.original_title).strip())
    if title_len < int(getattr(cfg, "topic_min_title_len", 4) or 4):
        minors.append(_finding(
            "TOPIC_TITLE_TOO_SHORT", f"标题仅 {title_len} 字，信息量不足",
            severity=SEVERITY_MINOR, location="topic.title",
            evidence=ctx.title or ev.original_title,
            suggestion="补充事件主体或动作",
            basis="选题审核第 8/9 项：受众适配与内容价值"))
        mark("audience_fit", "WARN")
    else:
        mark("audience_fit", "PASS", f"{title_len} 字")

    # ---- 9) 内容价值 ----
    if ev.hot_value is None and ev.rank is None:
        minors.append(_finding(
            "TOPIC_NO_HEAT_METRIC", "既无热度值也无排名，无法判断公众关注度",
            severity=SEVERITY_MINOR, location="topic", evidence="",
            suggestion="保留采集器原始热度字段",
            basis="选题审核第 9 项：内容价值"))
        mark("value", "WARN")
    else:
        mark("value", "PASS", f"hot={ev.hot_value} rank={ev.rank}")

    # ---- 10) 与近期已发布重复 ----
    dup_threshold = 0.85
    dup_hit = None
    for item in ctx.history_fingerprints or []:
        other_title = str(item.get("title") or "")
        ratio = _similar(ev.original_title, other_title)
        if ratio >= dup_threshold:
            dup_hit = (other_title, ratio, item.get("content_id") or item.get("task_id"))
            break
    if dup_hit:
        findings.append(_finding(
            "TOPIC_DUPLICATE_RECENT",
            f"与近期已发布内容标题重合度 {dup_hit[1]:.2f}，疑似重复选题",
            severity=SEVERITY_BLOCKING, location="topic.title",
            evidence=f"原标题：{ev.original_title}｜已发布：{dup_hit[0]}",
            suggestion="更换选题角度或放弃该热点",
            basis="选题审核第 10 项：与近期已发布内容重复"))
        mark("duplicate", "FAIL", str(dup_hit[2]))
    else:
        mark("duplicate", "PASS")

    # ---- 汇总 ----
    data["findings_total"] = len(findings) + len(pending) + len(minors)
    data["minors"] = [f.code for f in minors]
    if findings:
        return CheckResult(checker=CHECKER, status=CHECK_FAIL,
                           findings=findings + pending + minors, data=data)
    if pending:
        return CheckResult(checker=CHECKER, status=CHECK_NEEDS_REVIEW,
                           findings=pending + minors, data=data)
    return CheckResult(checker=CHECKER, status=CHECK_PASS,
                       findings=minors, data=data)


__all__ = ["check", "extract_evidence", "TopicEvidence", "CHECKER",
           "TRUSTED_ADAPTERS", "ADAPTER_TRUSTED_HOSTS", "ALLOWED_URL_SCHEMES",
           "normalize_adapter_key", "normalize_host", "host_matches", "validate_url"]
