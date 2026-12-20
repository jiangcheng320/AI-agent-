"""§4 支撑模块：来源与证据核验。

分两层，**默认只跑结构层**（因为本机是离线审计环境）：

* **结构层（默认必跑）**：来源链接形态、采集时间、原始标题一致性、
  证据是否来自模型生成物、URL 是否指向"不存在的页面形态"（如空 host）。
* **网络层（默认关闭）**：URL 可达性、页面发布时间、页面标题与选题标题的一致性。

为什么网络层默认关闭而不是"假装跑了"：
    §15 要求"证据抓取失败必须默认不通过"。如果离线却报"来源已验证"，
    那就是伪造证据。所以网络层关闭时写 ``network_verified=false`` 并产出
    ``SOURCE_NETWORK_UNVERIFIED``；该发现在 dry_run 下是 warning，
    在 ``mode=publish`` 下升级为 blocking（决策 D-026）——**真实发布路径 fail closed**。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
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

CHECKER = "source_verifier"

#: 明显不是"可核验页面"的 URL 形态
_BAD_HOSTS = frozenset({"", "localhost", "0.0.0.0", "example.com",
                        "example.org", "test.com", "invalid"})
_PLACEHOLDER_URL = re.compile(r"(xxx+|placeholder|todo|fake|dummy)", re.I)


@dataclass
class SourceEvidence:
    """来源证据包（写进审核报告的 ``source_evidence`` 字段）。

    ## V4.2-B1.2 / C4：来源身份与正文完整性必须进报告

    旧结构只记 ``original_url / collected_at / title`` 三个来源字段，于是报告里
    看到的是"来源有个链接、我们是几点抓的"，**看不到**：这是哪家媒体、正文完整不完整、
    原文到底什么时候发的、这家媒体有没有被批准。C1/C2/C3 都已经按分级判定，
    报告口径却还停在旧结构上，复核者会读到与实际判定不一致的描述。

    ``page_published_at`` 保留原名（既有测试锁定"离线且无原文时间时为 ``""``"），
    但**不再永远为空**：当原文发布时间确实取自页面时它会被填上；
    新增的 ``published_at`` 才是权威字段，且永远**只来自原文**。
    """

    original_url: str = ""
    url_host: str = ""
    url_scheme: str = ""
    collected_at: str = ""
    original_title: str = ""
    draft_title: str = ""
    title_matches_topic: bool = False
    network_checked: bool = False
    network_verified: bool = False
    http_status: int = 0
    page_published_at: str = ""
    page_title: str = ""
    error: str = ""
    notes: List[str] = field(default_factory=list)

    # ---- V4.2-B1.2 ----
    #: 原文发布时间（**只来自原文**；缺失为空串，绝不用 collected_at 顶替）
    published_at: str = ""
    #: ``OK`` / ``MISSING`` / ``""``（非新闻类选题）
    published_at_status: str = ""
    #: 取法：rss_pubdate / page_meta / none / network
    published_at_source: str = ""
    #: 来源身份（新闻任务）
    source_key: str = ""
    source_name: str = ""
    #: 正文完整性：OK / UNAVAILABLE / TOO_SHORT / ""
    content_status: str = ""
    content_sha256: str = ""
    content_length: int = 0
    #: 来源准入级别（**只表示能否作为证据材料，不表示内容真实**）
    source_grade: str = ""
    source_grade_reason: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "original_url": self.original_url,
            "url_host": self.url_host,
            "url_scheme": self.url_scheme,
            "collected_at": self.collected_at,
            "original_title": self.original_title,
            "draft_title": self.draft_title,
            "title_matches_topic": self.title_matches_topic,
            "network_checked": self.network_checked,
            "network_verified": self.network_verified,
            "http_status": self.http_status,
            "page_published_at": self.page_published_at,
            "page_title": self.page_title,
            "error": self.error,
            "notes": list(self.notes),
            "published_at": self.published_at,
            "published_at_status": self.published_at_status,
            "published_at_source": self.published_at_source,
            "source_key": self.source_key,
            "source_name": self.source_name,
            "content_status": self.content_status,
            "content_sha256": self.content_sha256,
            "content_length": self.content_length,
            "source_grade": self.source_grade,
            "source_grade_reason": self.source_grade_reason,
            "time_semantics": ("collected_at=本系统抓取时刻；published_at=原文发布时间；"
                               "两者不得互相替代"),
        }


def _finding(code: str, message: str, *, severity: str, location: str,
             evidence: str, suggestion: str, basis: str) -> Finding:
    return Finding(code=code, message=message, severity=severity,
                   location=location, evidence=evidence, suggestion=suggestion,
                   basis=basis, checker=CHECKER)


def _http_probe(url: str, timeout: int) -> Dict[str, Any]:
    """抓一次页面，返回状态码与标题。**网络异常必须向上暴露，不许吞掉当成功。**"""
    import requests

    resp = requests.get(url, timeout=timeout, headers={
        "User-Agent": "Mozilla/5.0 (compatible; ttauto-review/3.2)",
    })
    text = getattr(resp, "text", "") or ""
    m = re.search(r"<title[^>]*>(.*?)</title>", text, re.I | re.S)
    return {
        "status": int(getattr(resp, "status_code", 0) or 0),
        "title": (m.group(1).strip()[:200] if m else ""),
        "text_excerpt": text[:500],
    }


def check(ctx: ReviewContext, *, config: Optional[ReviewConfig] = None,
          http_get: Optional[Any] = None) -> CheckResult:
    """执行来源核验。``http_get`` 可注入，便于离线测试网络层分支。"""
    cfg = config or ctx.config or ReviewConfig()
    topic = ctx.topic or {}
    ev = SourceEvidence(
        original_url=str(topic.get("source_url") or ""),
        collected_at=str(topic.get("collected_at") or ""),
        original_title=str(topic.get("title") or ""),
        draft_title=ctx.title,
    )

    # ---- V4.2-B1.2 / C4：把来源身份、原文时间、正文完整性带进报告 ----
    try:
        from . import source_registry as sr
        news = sr.news_block(topic)
        if news:
            profile = sr.resolve(topic)
            ev.published_at = str(news.get("published_at") or "")
            ev.published_at_status = str(news.get("published_at_status") or "")
            ev.published_at_source = str(news.get("published_at_source") or "")
            ev.source_key = str(news.get("source_key") or "")
            ev.source_name = str(news.get("source_name") or "")
            ev.content_status = str(news.get("content_status") or "")
            ev.content_sha256 = str(news.get("content_sha256") or "")
            ev.content_length = int(news.get("content_length") or 0)
            if profile is not None:
                ev.source_grade = profile.effective_status
                ev.source_grade_reason = profile.reason
            # 原文时间确实取自页面时才回填 page_published_at；
            # RSS pubDate 来的不算"页面时间"，不塞进这个字段里混淆来源。
            if ev.published_at and ev.published_at_source in ("page_meta", "network"):
                ev.page_published_at = ev.published_at
    except Exception as exc:                        # pragma: no cover - 依赖异常不影响主流程
        ev.notes.append(f"source_registry_unavailable: {type(exc).__name__}")

    parsed = urlparse(ev.original_url) if ev.original_url else None
    ev.url_host = (parsed.hostname or "").lower() if parsed else ""
    ev.url_scheme = (parsed.scheme or "").lower() if parsed else ""

    findings: List[Finding] = []
    pending: List[Finding] = []
    minors: List[Finding] = []

    # ---- 结构层 ----
    if not ev.original_url:
        findings.append(_finding(
            "SOURCE_MISSING", "选题没有来源链接，无法核验任何事实",
            severity=SEVERITY_BLOCKING, location="topic.source_url", evidence="",
            suggestion="补齐来源链接后再生成",
            basis="§4 第 5 条：不得引用不存在的网页"))
    elif ev.url_scheme not in ("http", "https"):
        findings.append(_finding(
            "SOURCE_SCHEME_INVALID", f"来源链接协议非法：{ev.url_scheme or '(空)'}",
            severity=SEVERITY_BLOCKING, location="topic.source_url",
            evidence=ev.original_url, suggestion="改为 http(s) 链接",
            basis="§4 第 5 条：来源必须是可访问的网页"))
    elif ev.url_host in _BAD_HOSTS or _PLACEHOLDER_URL.search(ev.original_url):
        findings.append(_finding(
            "SOURCE_FAKE_URL", f"来源链接指向不可核验的地址：{ev.original_url}",
            severity=SEVERITY_BLOCKING, location="topic.source_url",
            evidence=ev.original_url,
            suggestion="必须是真实存在的页面，禁止占位链接",
            basis="§4 第 5 条：不得引用不存在的网页"))

    if not ev.collected_at:
        pending.append(_finding(
            "SOURCE_TIME_MISSING", "缺少采集时间，无法判断信息是否为旧闻",
            severity=SEVERITY_MAJOR, location="topic.collected_at", evidence="",
            suggestion="补采集时间",
            basis="§4 第 9 条：必须检查发布时间与事件时间"))

    # 标题一致性：正文标题不应与选题完全无关（完全无关意味着换了题）
    if ev.original_title and ctx.title:
        from difflib import SequenceMatcher
        ratio = SequenceMatcher(None, ev.original_title, ctx.title).ratio()
        ev.title_matches_topic = ratio >= 0.30
        ev.notes.append(f"标题相似度={ratio:.2f}")
        if ratio < 0.15:
            findings.append(_finding(
                "TITLE_TOPIC_DIVERGED",
                f"正文标题与选题标题几乎无关联（相似度 {ratio:.2f}），疑似跑题",
                severity=SEVERITY_BLOCKING, location="title",
                evidence=f"选题：{ev.original_title}｜正文：{ctx.title}",
                suggestion="标题必须围绕选题事实，不得另起话题",
                basis="§6 第 1 项：标题必须与正文/选题一致"))

    # ---- 网络层（默认关闭）----
    if ev.original_url and not findings:
        if not getattr(cfg, "network_verification", False):
            severity = SEVERITY_BLOCKING if ctx.is_publish_mode else SEVERITY_MINOR
            f = _finding(
                "SOURCE_NETWORK_UNVERIFIED",
                "来源链接的可达性与发布时间未做网络核验（本环境离线）",
                severity=severity, location="topic.source_url",
                evidence=ev.original_url,
                suggestion="在联网环境开启 quality.network_verification 后重跑审核",
                basis="§15：证据抓取失败默认不通过；dry_run 下降级为提示（D-026）")
            # dry_run 下这是一条提示，不能否决；publish 下必须阻断
            (findings if severity == SEVERITY_BLOCKING else minors).append(f)
            ev.notes.append("network_verification=off")
        else:
            getter = http_get or _http_probe
            ev.network_checked = True
            try:
                result = getter(ev.original_url, int(cfg.http_timeout_seconds))
            except Exception as exc:  # 网络失败 = 不通过（§15）
                ev.error = f"{type(exc).__name__}: {exc}"
                findings.append(_finding(
                    "SOURCE_FETCH_FAILED",
                    f"来源页面抓取失败：{ev.error}",
                    severity=SEVERITY_BLOCKING, location="topic.source_url",
                    evidence=ev.original_url,
                    suggestion="换用可访问的官方来源",
                    basis="§15：证据抓取失败必须默认不通过"))
            else:
                ev.http_status = int(result.get("status") or 0)
                ev.page_title = str(result.get("title") or "")
                if ev.http_status >= 400 or ev.http_status == 0:
                    findings.append(_finding(
                        "SOURCE_HTTP_ERROR",
                        f"来源页面返回 {ev.http_status}，页面可能不存在",
                        severity=SEVERITY_BLOCKING, location="topic.source_url",
                        evidence=ev.original_url,
                        suggestion="核对链接有效性",
                        basis="§4 第 5 条：不得引用不存在的网页"))
                else:
                    ev.network_verified = True

    data = {"source_evidence": ev.to_dict()}
    data["minors"] = [f.code for f in minors]
    if findings:
        return CheckResult(checker=CHECKER, status=CHECK_FAIL,
                           findings=findings + pending + minors, data=data)
    if pending:
        return CheckResult(checker=CHECKER, status=CHECK_NEEDS_REVIEW,
                           findings=pending + minors, data=data)
    return CheckResult(checker=CHECKER, status=CHECK_PASS,
                       findings=minors, data=data)


__all__ = ["check", "SourceEvidence", "CHECKER"]
