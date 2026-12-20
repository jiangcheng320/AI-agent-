"""§8 合规及风险审核：独立的规则引擎，**不是模型记忆**。

设计要点：
* 规则来自 :mod:`content_quality.ruleset`，每条带版本 / 生效日期 / 来源 / 处置方式，
  审核报告里能回答"凭什么拒"。
* **敏感词命中不是唯一判断标准**：规则自带 ``context_confirm`` 与 ``context_negate``，
  必须结合语义与上下文（见 ruleset 的 hit 实现）。
* **高风险领域（医疗/金融/法律/突发）默认转人工**：模型没有资格自我批准。
* 另有若干结构化模式（手机号、身份证号、站外联系方式），这类不依赖词表。
"""
from __future__ import annotations

import re
from typing import Any, Dict, List, Optional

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
from .ruleset import (
    DISPOSITION_BLOCK,
    DISPOSITION_NEEDS_HUMAN,
    DISPOSITION_WARN,
    HIGH_RISK_CATEGORIES,
    RulesetError,
    default_ruleset,
)

from .algorithm_boundary import explicit_ai_label_ok

CHECKER = "policy_checker"

#: 结构化模式（不依赖词表）
_PHONE = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")
_ID_CARD = re.compile(r"(?<!\d)\d{17}[\dXx](?!\d)")
_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_URL = re.compile(r"https?://[^\s，。）]+")
_WECHAT = re.compile(r"(微信|vx|VX|weixin)\s*[:：]?\s*[A-Za-z0-9_-]{5,}", re.I)

#: 显式 AI 标识的常见写法（《标识办法》要求"可以被用户明显感知到"）。
#: 只认这些固定表述，不做模糊匹配——否则"AI"两个字母在技术文章里到处都是。
_AI_LABEL_PATTERNS = (
    "本文由ai生成", "本文由 ai 生成", "ai生成", "人工智能生成", "由ai撰写",
    "ai辅助生成", "ai创作", "生成式人工智能生成", "ai合成", "本内容由ai",
)


def _ai_label_in_text(text: str) -> str:
    """返回命中的标识表述；未命中返回空串。**大小写不敏感，但只认固定表述。**"""
    low = (text or "").lower()
    return next((p for p in _AI_LABEL_PATTERNS if p in low), "")


def _finding(code: str, message: str, *, severity: str, location: str,
             evidence: str, suggestion: str, basis: str,
             rule_id: str = "", rule_version: str = "",
             auto_fixable: bool = False) -> Finding:
    return Finding(code=code, message=message, severity=severity,
                   location=location, evidence=evidence, suggestion=suggestion,
                   basis=basis, rule_id=rule_id, rule_version=rule_version,
                   auto_fixable=auto_fixable, checker=CHECKER)


def _mask(value: str) -> str:
    """证据里不能原样回显完整手机号/身份证号。"""
    v = str(value)
    if len(v) <= 4:
        return "*" * len(v)
    return v[:3] + "*" * (len(v) - 6) + v[-3:]


def check(ctx: ReviewContext, *, config: Optional[ReviewConfig] = None) -> CheckResult:
    cfg = config or ctx.config or ReviewConfig()
    findings: List[Finding] = []
    minors: List[Finding] = []
    hits_data: List[Dict[str, Any]] = []
    high_risk = False
    high_risk_categories: List[str] = []

    # ---- 规则库必须加载成功，否则 fail closed（§15）----
    try:
        rs = ctx.ruleset or default_ruleset()
        if not getattr(rs, "rules", None):
            raise RulesetError("规则集为空")
    except Exception as exc:
        return CheckResult(
            checker=CHECKER, status="ERROR", error=f"规则库不可用：{exc}",
            findings=[_finding(
                "POLICY_RULESET_UNAVAILABLE",
                f"合规规则库加载失败：{exc}",
                severity=SEVERITY_BLOCKING, location="ruleset", evidence="",
                suggestion="修复规则库后重跑审核",
                basis="§15：规则集加载失败必须默认不通过")],
            data={"ruleset_version": ""})

    text = ctx.text
    title = ctx.title
    body = ctx.body

    # ---- 词表 + 语义规则 ----
    for h in rs.hit(text):
        rule = h.rule
        hits_data.append(h.to_dict())
        category = rule.category
        if category in HIGH_RISK_CATEGORIES:
            high_risk = True
            if category not in high_risk_categories:
                high_risk_categories.append(category)

        if rule.disposition == DISPOSITION_BLOCK:
            severity = SEVERITY_BLOCKING
            code = "POLICY_BLOCKED"
        elif rule.disposition == DISPOSITION_NEEDS_HUMAN:
            severity = SEVERITY_MAJOR
            code = "POLICY_NEEDS_HUMAN"
        else:
            severity = SEVERITY_MINOR
            code = "POLICY_WARN"

        f = _finding(
            code,
            f"[{rule.rule_id}] {rule.title}：命中「{h.keyword}」",
            severity=severity, location="title" if h.keyword in title else "body",
            evidence=h.sentence, suggestion=rule.suggestion or "按规则修改",
            basis=f"{rule.source}（生效 {rule.effective_at}，规则版本 {rule.version}）",
            rule_id=rule.rule_id, rule_version=rule.version,
            auto_fixable=False)
        (findings if severity != SEVERITY_MINOR else minors).append(f)

    # ---- 结构化：个人敏感信息 ----
    for m in _PHONE.finditer(text):
        findings.append(_finding(
            "POLICY_PHONE_NUMBER", "正文包含完整手机号，属个人敏感信息",
            severity=SEVERITY_BLOCKING, location="body", evidence=_mask(m.group(0)),
            suggestion="删除或脱敏（保留后四位）",
            basis="《个人信息保护法》第二十八条"))
    for m in _ID_CARD.finditer(text):
        findings.append(_finding(
            "POLICY_ID_CARD", "正文包含疑似身份证号",
            severity=SEVERITY_BLOCKING, location="body", evidence=_mask(m.group(0)),
            suggestion="立即删除",
            basis="《个人信息保护法》第二十八条"))
    for m in _EMAIL.finditer(text):
        minors.append(_finding(
            "POLICY_EMAIL", "正文包含邮箱地址",
            severity=SEVERITY_MINOR, location="body", evidence=_mask(m.group(0)),
            suggestion="确认是否为公开联系方式，必要时删除",
            basis="§8 隐私"))
    for m in _WECHAT.finditer(text):
        minors.append(_finding(
            "POLICY_CONTACT_PROMO", "正文包含社交账号引流信息",
            severity=SEVERITY_MINOR, location="body", evidence=_mask(m.group(0)),
            suggestion="删除站外导流",
            basis="平台规范：导流"))

    # ---- AI 生成标注（记录要求，实际勾选在发布环节）----
    ai_label_required = bool(getattr(cfg, "require_ai_label", True))
    is_ai = bool((ctx.generation or {}).get("is_ai", True))
    ai_label_applied = bool((ctx.extra or {}).get("ai_label_applied", False))
    # D-051 第 1c 项：与闸门 explicit_ai_label 共用 explicit_ai_label_ok——
    # 先认正文末段逐字「本文由AI生成。」，再去掉该末段后若仍含否定 AI 生成表述则拒绝。
    # 旧的宽松子串表（_ai_label_in_text）不再用于判定。
    ai_label_in_text = explicit_ai_label_ok(getattr(ctx.draft, "body", "") or "")
    if ai_label_required and is_ai and not ai_label_applied:
        minors.append(_finding(
            "POLICY_AI_LABEL_PENDING",
            "本内容为 AI 生成，发布时必须勾选「AI 生成内容」声明（当前未标记）",
            severity=SEVERITY_MINOR, location="publish",
            evidence=f"is_ai={is_ai}",
            suggestion="在发布设置中勾选 AI 生成声明后重跑闸门",
            basis="《互联网信息服务深度合成管理规定》（2023-01-10 施行）；"
                  "《生成式人工智能服务管理暂行办法》（2023-08-15 施行）"))
    elif ai_label_required and is_ai and ai_label_applied and not ai_label_in_text:
        # 与 B-027 同类：``ai_label_applied`` 是**调用方自报**的布尔值。
        # 声称"已标注"但正文里找不到任何标识词，就是自报与事实不符。
        # dry_run 下只记 minor（不影响判定，避免在离线夹具上制造噪声）；
        # 一旦进入真实发布路径即升级为 blocking —— 与 D-026 的处置方式一致。
        sev = SEVERITY_BLOCKING if ctx.is_publish_mode else SEVERITY_MINOR
        f = _finding(
            "POLICY_AI_LABEL_NOT_IN_CONTENT",
            "调用方声明已加 AI 标注（ai_label_applied=True），"
            "但正文/标题中找不到任何 AI 标识表述",
            severity=sev, location="publish", evidence=f"is_ai={is_ai}",
            suggestion="在正文开头或结尾加入「本文由 AI 生成」等显式标识后重跑",
            basis="《人工智能生成合成内容标识办法》（2025-09-01 施行）第十条："
                  "使用者发布生成合成内容应当主动声明")
        (findings if sev == SEVERITY_BLOCKING else minors).append(f)

    data = {
        "ruleset_version": getattr(rs, "version", ""),
        "rule_count": len(getattr(rs, "rules", ())),
        "hits": hits_data,
        "high_risk": high_risk,
        "high_risk_categories": high_risk_categories,
        "ai_label_required": ai_label_required and is_ai,
        "ai_label_applied": ai_label_applied,
        "ai_label_in_text": ai_label_in_text,
        "ai_label_explicit_ok": bool(ai_label_applied and ai_label_in_text),
        # D-048：platform_cite_ai 与显式标识对应——只在正文里核验到固定标识时
        # 才写入 True，进入审核记录（闸门只认可信记录，不采信调用方 payload）。
        "platform_cite_ai": bool(ai_label_in_text),
        # 隐式标识（文件元数据 AIGC 字段）由**服务提供者/平台**施加，
        # 本项目是使用者角色，未实现也不应自行实现；如实记录为 false。
        "ai_label_implicit_supported": False,
        "note": "敏感词命中不是唯一标准：规则含上下文确认/否定词，已结合语义判断",
    }

    if findings:
        return CheckResult(checker=CHECKER, status=CHECK_FAIL,
                           findings=findings + minors, data=data)
    # 高风险领域：即便没有硬命中，也必须人工
    if high_risk and getattr(cfg, "high_risk_requires_human", True):
        return CheckResult(checker=CHECKER, status=CHECK_NEEDS_REVIEW,
                           findings=minors, data=data)
    return CheckResult(checker=CHECKER, status=CHECK_PASS,
                       findings=minors, data=data)


def is_high_risk(ctx: ReviewContext) -> bool:
    """给编排层用的快速判断（不产生报告）。"""
    try:
        rs = ctx.ruleset or default_ruleset()
    except Exception:
        return True     # 规则库不可用时按高风险处理（fail closed）
    return bool(rs.high_risk_hits(ctx.text))


__all__ = ["check", "is_high_risk", "CHECKER"]
