"""新闻来源准入（V4.2-B1.2）。

## 这个模块只回答一个问题

**「这家媒体值不值得把它写的东西当作待核验的证据材料？」**

它**不**回答「这篇报道说的对不对」——那是 ``fact_checker`` 的事；
也不回答「这件事有没有官方依据」——那是 ``official_evidence`` 的事。
三条链路独立，结论不可传递。

## 红线（改这个文件前必读）

    ``approval_status`` 是**来源准入**，不是**内容审核**。
    任何代码不得用 ``SOURCE_APPROVED`` 直接产生 ``fact_verified=True``
    或 ``decision=PASS``。

``SOURCE_APPROVED`` 只解锁一件事：该来源的正文**可以**进入
``allowed_numbers`` 白名单（且还要满足时间/完整性/哈希四个条件）。
它不解锁任何一个 PASS。

## 为什么热榜白名单（``topic_gate.TRUSTED_ADAPTERS``）不能复用到新闻源

1. ``adapter_key`` 对全部新闻源恒为 ``"news_rss"``，而 host 白名单是
   「一个 adapter → 一组固定 host」的一对多映射。新闻源是**用户可配置的开放集合**，
   把 ``news_rss`` 加进白名单等于**任何被写进配置的 feed 都自动可信**（含投毒域名）。
2. 编辑那组常量要改代码，而来源准入是**运营决策**，必须能在配置里审阅、diff、回滚。
3. 热榜的"可信"= 这个榜单是平台官方接口；新闻源的"可信"= 这家媒体是原始发布方。
   **两者语义不同，共用一个白名单会把语义抹平。**

## 七属性分开记录，不压缩成一个布尔

============================  ==============================  ==========================
属性                            由谁判定                          证据
============================  ==============================  ==========================
P1 来源身份真实性               采集器 + 注册表                    ``source_key`` 可解析 + host 匹配
P2 来源域名可信程度             人工审批                          ``approval_status`` / ``basis``
P3 是否为原始发布内容           采集器                            ``final_url`` host 与注册表一致
P4 内容是否为转载               采集器                            ``is_reprint`` / ``duplicate_of``
P5 内容是否与其他来源独立       采集器                            ``independent_source``
P6 正文是否完整                 采集器                            ``content_status`` / 长度
P7 发布时间是否可靠             采集器                            ``published_at_status``
============================  ==============================  ==========================

P2 **只**回答"这家媒体值不值得作为原始素材源"，不回答"这篇报道的事实是否成立"。

## ``effective_status`` 只能向下、不能向上

配置里写 ``APPROVED`` 但 host 不匹配时，结果是 ``SOURCE_UNKNOWN``，不是 ``APPROVED``。
这条防的是「声明即通过」。
"""
from __future__ import annotations

import hashlib
import logging
import re
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Dict, Iterator, List, Optional, Sequence, Tuple

logger = logging.getLogger("content_quality.source_registry")

# ---------------------------------------------------------------- 分级
SOURCE_UNKNOWN = "SOURCE_UNKNOWN"
SOURCE_KNOWN = "SOURCE_KNOWN"
SOURCE_APPROVED = "SOURCE_APPROVED"
SOURCE_REJECTED = "SOURCE_REJECTED"

#: 全部分级（顺序即"从宽到严"的展示顺序，不参与比较）
SOURCE_GRADES: Tuple[str, ...] = (
    SOURCE_APPROVED, SOURCE_KNOWN, SOURCE_UNKNOWN, SOURCE_REJECTED,
)

#: 允许出现在配置里的 ``source_type``。只是描述性标签，**不参与任何判定**。
SOURCE_TYPES: Tuple[str, ...] = (
    "state_media", "news_agency", "portal", "reprint_hub", "unknown",
)

#: 合法正文哈希的形态（64 位小写十六进制）
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")

#: 注册表覆盖（供管道注入与测试使用；``None`` 表示按配置文件解析）
_registry_override: Optional[Dict[str, Dict[str, Any]]] = None
#: 配置文件解析结果缓存：``(signature, registry, enabled)``
_file_cache: Optional[Tuple[str, Dict[str, Dict[str, Any]], bool]] = None


# ---------------------------------------------------------------- 工具
def normalize_host(value: str) -> str:
    """标准化主机名：小写、去尾点、去掉 ``www.`` 前缀。"""
    host = str(value or "").strip().lower().rstrip(".")
    if host.startswith("www."):
        host = host[4:]
    return host


def host_matches(host: str, domains: Any) -> bool:
    """主机名是否属于给定域名（含子域）。域名先标准化，避免 ``WWW.`` 绕过。

    这是**字符串后缀匹配**，不做 DNS/证书校验。子域名泛化（``*.x.com``）
    会放宽准入面，故不采用。
    """
    h = normalize_host(host)
    if not h:
        return False
    for raw in domains or ():
        d = normalize_host(raw)
        if d and (h == d or h.endswith("." + d)):
            return True
    return False


def normalize_status(value: Any) -> str:
    """把配置里的字符串归一成四级之一。**任何不认识的值一律降到 UNKNOWN**。"""
    text = str(value or "").strip().upper()
    if text in SOURCE_GRADES:
        return text
    return SOURCE_UNKNOWN


def is_valid_sha256(value: Any) -> bool:
    return bool(_SHA256_RE.match(str(value or "").strip()))


def _host_of(url: Any) -> str:
    try:
        from urllib.parse import urlparse
        return normalize_host(urlparse(str(url or "")).hostname or "")
    except ValueError:
        return ""


# ---------------------------------------------------------------- 注册表
def profile_from_config_entry(source_key: str, entry: Dict[str, Any]) -> Dict[str, Any]:
    """把配置里 ``news.sources[]`` 的一项转成注册表条目（纯字典，便于缓存与序列化）。"""
    entry = entry if isinstance(entry, dict) else {}
    reg = entry.get("registry")
    reg = reg if isinstance(reg, dict) else {}
    return {
        "source_key": str(source_key or ""),
        "source_name": str(entry.get("source_name") or entry.get("name") or ""),
        "allowed_hosts": [str(d).strip().lower() for d in (entry.get("domains") or ())
                          if str(d).strip()],
        "source_type": str(reg.get("source_type") or "unknown").strip().lower(),
        "approval_status": normalize_status(reg.get("approval_status")),
        "approval_basis": str(reg.get("approval_basis") or "").strip(),
        "checked_at": str(reg.get("checked_at") or "").strip(),
        "approved_by": str(reg.get("approved_by") or "").strip(),
        "notes": str(reg.get("notes") or "").strip(),
    }


def build_registry(sources: Sequence[Any]) -> Dict[str, Dict[str, Any]]:
    """从 ``NewsSourceConfig`` 列表构建注册表（key = ``source_key`` = 配置里的 ``name``）。"""
    out: Dict[str, Dict[str, Any]] = {}
    for item in sources or ():
        name = str(getattr(item, "name", "") or "").strip()
        if not name:
            continue
        out[name] = profile_from_config_entry(name, {
            "name": name,
            "source_name": getattr(item, "source_name", "") or "",
            "domains": getattr(item, "domains", ()) or (),
            "registry": {
                "source_type": getattr(item, "source_type", "unknown"),
                "approval_status": getattr(item, "approval_status", SOURCE_UNKNOWN),
                "approval_basis": getattr(item, "approval_basis", ""),
                "checked_at": getattr(item, "checked_at", ""),
                "approved_by": getattr(item, "approved_by", ""),
                "notes": getattr(item, "registry_notes", ""),
            },
        })
    return out


def set_registry_override(registry: Optional[Dict[str, Dict[str, Any]]]) -> None:
    """显式指定注册表（``None`` = 恢复按配置文件解析）。

    管道/CLI 用它在启动时注入一次；测试用它做确定性构造。
    覆盖不是"更宽松"：覆盖里的条目与配置走**完全同一套** ``resolve()`` 规则。
    """
    global _registry_override
    _registry_override = registry


@contextmanager
def override_registry(registry: Optional[Dict[str, Dict[str, Any]]]) -> Iterator[None]:
    """上下文内临时替换注册表，退出时还原。"""
    global _registry_override
    prev = _registry_override
    _registry_override = registry
    try:
        yield
    finally:
        _registry_override = prev


def reset_cache() -> None:
    """清掉配置文件解析缓存（测试/长驻进程改配置后调用）。"""
    global _file_cache
    _file_cache = None


def _load_from_config_file() -> Tuple[Dict[str, Dict[str, Any]], bool]:
    """从项目配置读取注册表。**任何异常都退化为空注册表 + 关闭开关**（失败关闭）。"""
    global _file_cache
    try:
        from ttauto.config import load_config
        cfg = load_config()
    except Exception as exc:                       # pragma: no cover - 配置缺失时兜底
        logger.warning("无法加载配置，来源注册表按空处理（全部 SOURCE_UNKNOWN）：%s", exc)
        return {}, False
    news = getattr(cfg, "news", None)
    sources = getattr(news, "sources", None) or []
    enabled = bool(getattr(news, "registry_enabled", True))
    signature = ""
    try:
        parts = [f"{getattr(s, 'name', '')}:{getattr(s, 'approval_status', '')}:"
                 f"{getattr(s, 'checked_at', '')}" for s in sources]
        signature = hashlib.sha256(
            ("|".join(parts) + f"|enabled={enabled}").encode("utf-8")).hexdigest()
    except Exception:                              # pragma: no cover
        signature = ""
    if _file_cache is not None and signature and _file_cache[0] == signature:
        return _file_cache[1], _file_cache[2]
    registry = build_registry(sources)
    if signature:
        _file_cache = (signature, registry, enabled)
    return registry, enabled


def current_registry() -> Tuple[Dict[str, Dict[str, Any]], bool]:
    """当前生效的注册表与"机制总开关"。返回 ``(registry, enabled)``。"""
    if _registry_override is not None:
        return _registry_override, True
    return _load_from_config_file()


# ---------------------------------------------------------------- 解析
@dataclass(frozen=True)
class SourceProfile:
    """一次来源准入判定的结果。**七属性逐项可读**，不是一个布尔。"""

    source_key: str = ""
    source_name: str = ""
    declared_status: str = SOURCE_UNKNOWN
    effective_status: str = SOURCE_UNKNOWN
    host_ok: bool = False
    approval_basis: str = ""
    checked_at: str = ""
    approved_by: str = ""
    source_type: str = "unknown"
    reason: str = ""
    checked_hosts: Tuple[str, ...] = ()
    dimensions: Dict[str, Any] = field(default_factory=dict)

    @property
    def is_admitted(self) -> bool:
        """是否"可作为证据材料"（**不等于**审核通过）。"""
        return self.effective_status == SOURCE_APPROVED

    @property
    def is_rejected(self) -> bool:
        return self.effective_status == SOURCE_REJECTED

    def to_dict(self) -> Dict[str, Any]:
        return {
            "source_key": self.source_key,
            "source_name": self.source_name,
            "declared_status": self.declared_status,
            "effective_status": self.effective_status,
            "host_ok": self.host_ok,
            "approval_basis": self.approval_basis,
            "checked_at": self.checked_at,
            "approved_by": self.approved_by,
            "source_type": self.source_type,
            "reason": self.reason,
            "checked_hosts": list(self.checked_hosts),
            "dimensions": dict(self.dimensions),
            "is_admitted": self.is_admitted,
        }


def news_block(topic: Any) -> Dict[str, Any]:
    """从 topic 里取 ``news`` 块（非字典/缺失一律返回空字典）。"""
    news = (topic or {}).get("news") if isinstance(topic, dict) else None
    return news if isinstance(news, dict) else {}


def resolve(topic: Any, *, registry: Optional[Dict[str, Dict[str, Any]]] = None,
            enabled: Optional[bool] = None) -> Optional[SourceProfile]:
    """解析某个选题的来源准入级别。

    返回 ``None`` 表示**这不是新闻类选题**（载荷里没有 ``news`` 段）——
    热榜路径完全不受本模块影响。

    规则顺序即优先级，任一步定级后不再往下：

    1. 无 ``news`` 段 → ``None``
    2. 注册表机制被关闭（``news.registry_enabled=false``）→ UNKNOWN
    3. ``source_key`` 不在注册表 → UNKNOWN（``not_registered``）
    4. ``final_url`` / ``original_url`` 的 host 都不在 ``allowed_hosts`` →
       UNKNOWN（``host_mismatch``）
    5. ``approval_status == SOURCE_REJECTED`` → REJECTED
    6. ``approval_status == SOURCE_APPROVED`` → APPROVED
    7. 其余 → KNOWN
    """
    if isinstance(topic, dict):
        from_ctx = topic.get("source_key")
        news = news_block(topic)
    else:                                          # pragma: no cover - 防御
        from_ctx, news = None, {}
    if not news:
        return None

    if registry is None:
        reg, reg_enabled = current_registry()
    else:
        reg, reg_enabled = registry, True
    if enabled is not None:
        reg_enabled = bool(enabled)

    source_key = str(news.get("source_key") or from_ctx or "").strip()
    declared = normalize_status((reg.get(source_key) or {}).get("approval_status"))

    dims: Dict[str, Any] = {
        "P1_identity": "",
        "P2_domain_trust": declared,
        "P3_original_publish": "",
        "P4_reprint": bool(news.get("is_reprint")),
        "P5_independent": bool(news.get("independent_source")),
        "P6_content": str(news.get("content_status") or ""),
        "P7_published_at": str(news.get("published_at_status") or ""),
    }

    def _profile(status: str, reason: str, **kw: Any) -> SourceProfile:
        base = dict(
            source_key=source_key,
            source_name=str(news.get("source_name") or ""),
            declared_status=declared,
            effective_status=status,
            reason=reason,
            dimensions=dict(dims),
        )
        base.update(kw)
        return SourceProfile(**base)

    if not reg_enabled:
        dims["P1_identity"] = "registry_disabled"
        return _profile(SOURCE_UNKNOWN, "registry_disabled：来源注册表机制已关闭")

    entry = reg.get(source_key)
    if entry is None:
        dims["P1_identity"] = "not_registered"
        return _profile(SOURCE_UNKNOWN, f"not_registered：来源 {source_key or '(空)'} 未登记")

    allowed = tuple(entry.get("allowed_hosts") or ())
    final_host = _host_of(news.get("final_url"))
    original_host = _host_of(news.get("original_url"))
    # P1/P3 必须看 final_url：一个 302 就能把内容换到任意站点，
    # 只核对请求 URL 的 host 等于给重定向开口子。
    host_ok = bool(
        (final_host and host_matches(final_host, allowed))
        or (original_host and host_matches(original_host, allowed))
    )
    dims["P1_identity"] = "host_ok" if host_ok else "host_mismatch"
    dims["P3_original_publish"] = (
        "consistent" if (final_host and original_host and final_host == original_host)
        else ("redirected" if final_host and final_host != original_host else "unknown"))
    if not host_ok:
        return _profile(
            SOURCE_UNKNOWN,
            f"host_mismatch：final_url={final_host or '(空)'} / "
            f"original_url={original_host or '(空)'} 均不属于 {','.join(allowed) or '(未配置域名)'}",
            checked_hosts=(final_host, original_host), host_ok=False)

    common = dict(
        source_name=str(entry.get("source_name") or news.get("source_name") or ""),
        approval_basis=str(entry.get("approval_basis") or ""),
        checked_at=str(entry.get("checked_at") or ""),
        approved_by=str(entry.get("approved_by") or ""),
        source_type=str(entry.get("source_type") or "unknown"),
        checked_hosts=(final_host, original_host),
        host_ok=True,
    )

    if declared == SOURCE_REJECTED:
        return _profile(SOURCE_REJECTED, "declared_rejected：该来源已被明确拒绝", **common)
    if declared == SOURCE_APPROVED:
        return _profile(SOURCE_APPROVED, "approved：来源已审批（仅表示可作为证据材料）",
                        **common)
    return _profile(SOURCE_KNOWN, "known：来源身份已确认但未审批", **common)


# ---------------------------------------------------------------- 正文能否作证据
def body_usable_as_evidence(topic: Any, *,
                            registry: Optional[Dict[str, Dict[str, Any]]] = None,
                            ) -> Tuple[bool, str]:
    """正文里的数字**能否**进入 ``allowed_numbers`` 白名单。

    四个条件**全部满足**才允许：

    ==========================  ==============================================
    条件                          理由
    ==========================  ==============================================
    ``content_status == "OK"``    没有正文就没有证据
    正文非空                      同上
    ``content_sha256`` 合法       无合法哈希 = 无法证明这段文本是当时抓到的
    ``effective_status ==
    SOURCE_APPROVED``             未审批来源不得为其数字背书
    ``published_at_status ==
    "OK"`` 且时间非空             时间不明的文本，无法回答"这条信息是发布前
                                  就有的，还是发布后被人补进去的"
    ==========================  ==============================================

    返回 ``(ok, reason)``。``reason`` 在 ``ok=False`` 时给出**具体是哪一条不满足**，
    便于报告解释"为什么这个数字不算有据"。

    注意：这不影响正文能否被用于**语义反转比对**（那是判断"稿件是否歪曲原文"，
    要求更低、也更要紧），也不影响它能否作为**背景**给写作模块。
    """
    news = news_block(topic)
    if not news:
        return False, "no_news_block：不是新闻类选题"
    profile = resolve(topic, registry=registry)
    status = profile.effective_status if profile else SOURCE_UNKNOWN

    content = str(news.get("content") or "")
    content_status = str(news.get("content_status") or "")
    content_sha = str(news.get("content_sha256") or "")
    published = str(news.get("published_at") or "")
    published_status = str(news.get("published_at_status") or "")

    if content_status != "OK":
        return False, f"content_status={content_status or '(空)'}：正文不可用"
    if not content.strip():
        return False, "content_empty：正文为空"
    if not is_valid_sha256(content_sha):
        return False, f"content_sha256_invalid：{content_sha or '(空)'}"
    if status != SOURCE_APPROVED:
        return False, f"source_not_approved：{status}（来源准入未获批，不得为其数字背书）"
    if published_status != "OK" or not published:
        return False, (f"published_at_unusable：status={published_status or '(空)'} / "
                       f"value={published or '(空)'}（时间不明不得作证据）")
    return True, "ok"


def topic_from_merged_entry(entry: Any) -> Dict[str, Any]:
    """把 ``merged_sources`` 的一条转成可供 ``resolve`` / ``body_usable_as_evidence`` 使用的 topic。

    旧的 7 字段条目缺少正文或发布时间时，这里只填已有值，其余留空——
    可用性判定会失败关闭，不会凭空补证据。
    """
    if not isinstance(entry, dict):
        return {"news": {}}
    url = str(entry.get("original_url") or entry.get("url") or "")
    content = str(entry.get("content") or entry.get("text") or "")
    news = {
        "source_key": str(entry.get("source_key") or ""),
        "source_name": str(entry.get("source_name") or ""),
        "source_host": str(entry.get("source_host") or ""),
        "original_url": url,
        "final_url": str(entry.get("final_url") or url),
        "title": str(entry.get("title") or ""),
        "content": content,
        "content_status": str(entry.get("content_status") or ""),
        "content_sha256": str(entry.get("content_sha256") or ""),
        "published_at": entry.get("published_at"),
        "published_at_status": str(entry.get("published_at_status") or ""),
        "is_reprint": bool(entry.get("is_reprint")),
        "independent_source": False if entry.get("independent_source") is False else True,
    }
    return {"news": news, "source_key": news["source_key"]}


def merged_body_usable_as_evidence(
    entry: Any, *,
    registry: Optional[Dict[str, Dict[str, Any]]] = None,
) -> Tuple[bool, str]:
    """单条 merged 来源的正文能否进入核验白名单。

    先走与主来源完全同一套 ``body_usable_as_evidence`` 四条件；
    额外要求：若同时有正文与哈希，二者必须一致。哈希脱钩的正文不得扩大白名单。
    """
    import hashlib

    topic = topic_from_merged_entry(entry)
    ok, reason = body_usable_as_evidence(topic, registry=registry)
    if not ok:
        return False, reason
    news = news_block(topic)
    content = str(news.get("content") or "")
    declared = str(news.get("content_sha256") or "").strip().lower()
    actual = hashlib.sha256(content.encode("utf-8")).hexdigest()
    if declared and actual != declared:
        return False, "content_sha256_mismatch：声明哈希与正文实算不一致"
    return True, "ok"


# ---------------------------------------------------------------- 独立来源计数
def independent_source_count(entries: Any) -> Tuple[int, List[Dict[str, Any]]]:
    """统计**独立**来源数量，并记录被排除的条目及原因。

    规则（对应指令「单一来源不得通过多源互证」「转载不得重复计算」）：

    1. 按 ``source_host`` 去重 —— 同站不同栏目只算 1 家；
    2. 按 ``content_sha256`` 去重 —— 转载稿同正文，第二条起一律不计数；
    3. 显式 ``is_reprint=True`` 或 ``independent_source=False`` 的条目直接排除；
    4. 字符串条目（历史 ``merged_sources`` 只有来源名）无法去重，
       按**名称去重**后计数，并在排除理由里明确写 ``legacy_string_entry``，
       让报告能看出"这次计数没有哈希依据"。

    返回 ``(count, excluded)``。``excluded`` 里每一项是
    ``{"source": ..., "reason": ...}``，不允许只返回一个数字——
    否则"为什么只有 1 个来源"无法复核。
    """
    if not isinstance(entries, (list, tuple, set)):
        return 0, []
    seen_hosts: set = set()
    seen_sha: set = set()
    seen_names: set = set()
    count = 0
    excluded: List[Dict[str, Any]] = []
    for raw in entries:
        if isinstance(raw, dict):
            host = normalize_host(raw.get("source_host") or _host_of(raw.get("url")))
            sha = str(raw.get("content_sha256") or "").strip().lower()
            name = str(raw.get("source_name") or raw.get("source") or host or "").strip()
            if raw.get("is_reprint") is True:
                excluded.append({"source": name or host, "reason": "reprint"})
                continue
            if raw.get("independent_source") is False:
                excluded.append({"source": name or host, "reason": "not_independent"})
                continue
            if sha and sha in seen_sha:
                excluded.append({"source": name or host, "reason": "same_content"})
                continue
            if host and host in seen_hosts:
                excluded.append({"source": host, "reason": "same_host"})
                continue
            if not sha and name and name in seen_names:
                excluded.append({"source": name, "reason": "same_name"})
                continue
            if sha:
                seen_sha.add(sha)
            if host:
                seen_hosts.add(host)
            if name:
                seen_names.add(name)
            count += 1
        else:
            name = str(raw or "").strip()
            if not name:
                continue
            if name in seen_names:
                excluded.append({"source": name, "reason": "same_name"})
                continue
            seen_names.add(name)
            excluded.append({"source": name, "reason": "legacy_string_entry"})
            count += 1
    return count, excluded


__all__ = [
    "SOURCE_UNKNOWN", "SOURCE_KNOWN", "SOURCE_APPROVED", "SOURCE_REJECTED",
    "SOURCE_GRADES", "SOURCE_TYPES",
    "SourceProfile", "normalize_host", "host_matches", "normalize_status",
    "is_valid_sha256", "news_block",
    "profile_from_config_entry", "build_registry",
    "set_registry_override", "override_registry", "reset_cache",
    "current_registry", "resolve", "body_usable_as_evidence",
    "independent_source_count",
]
