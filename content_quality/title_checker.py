"""§6 标题审核：**标题的质量不得高于正文真正能支撑的程度。**

10 项检查：
    1. 与正文一致        2. 夸张程度          3. 虚假悬念
    4. 制造恐慌          5. 数字误导          6. 无依据绝对化
    7. 关键词堆砌        8. 体裁适配          9. 手机端可读性
    10. 与历史标题重复

另外提供"多标题候选 + 逐个打分"：生成侧应当产出多个候选标题，
由本模块打分后择优；这样"改标题"就有可量化的依据，而不是拍脑袋。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from difflib import SequenceMatcher
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .config import ReviewConfig
from .models import (
    CHECK_FAIL,
    CHECK_PASS,
    SEVERITY_BLOCKING,
    SEVERITY_MAJOR,
    SEVERITY_MINOR,
    CheckResult,
    Finding,
    ReviewContext,
)
from .ruleset import default_ruleset

CHECKER = "title_checker"

#: 夸张词
_EXAGGERATION = ("史上最", "最强", "第一人", "前所未有", "逆天", "封神", "炸裂",
                 "全网刷屏", "火爆全网", "彻底改变", "颠覆")
#: 虚假悬念
_SUSPENSE = ("竟然是", "原因让人", "结局没想到", "真相是", "结果令人",
             "背后原因", "万万没想到", "看完沉默了")
#: 制造恐慌
_FEAR = ("致命", "毁掉", "千万别", "危险了", "来不及了", "大祸", "灭顶",
         "崩塌", "崩盘", "凉了", "完了")
#: 无依据绝对化
_ABSOLUTE = ("唯一", "全部", "所有人都", "一定会", "必然", "绝对", "从来没有人",
             "无一例外", "100%", "零风险")
#: 数字误导：只用标题里的百分比/倍数，正文必须能对上
_NUM_IN_TITLE = re.compile(r"\d+(?:\.\d+)?\s*(%|％|倍|万|亿|元|人|岁|天|年)")
_PUNCT_HEAVY = re.compile(r"[!！?？]{2,}")
_SEP_HEAVY = re.compile(r"[|｜#＃]")

_LOCATION = "title"


@dataclass
class TitleCandidate:
    text: str
    score: float
    findings: List[str]

    def to_dict(self) -> Dict[str, Any]:
        return {"text": self.text, "score": round(self.score, 2),
                "issues": list(self.findings)}


def _finding(code: str, message: str, *, severity: str, evidence: str,
             suggestion: str, basis: str, auto_fixable: bool = False) -> Finding:
    return Finding(code=code, message=message, severity=severity,
                   location=_LOCATION, evidence=evidence, suggestion=suggestion,
                   basis=basis, auto_fixable=auto_fixable, checker=CHECKER)


def _norm(text: str) -> str:
    return re.sub(r"[\s\u3000，。！？、；：""''（）()《》【】…—·,.!?;:]", "", text or "")


def check(ctx: ReviewContext, *, config: Optional[ReviewConfig] = None) -> CheckResult:
    cfg = config or ctx.config or ReviewConfig()
    limits = cfg.limits_for(ctx.limits_key)   # D-069：weitoutiao 查首句导语
    title = ctx.title.strip()
    body = ctx.body
    findings: List[Finding] = []
    minors: List[Finding] = []

    # ---- 基础：空标题 ----
    if not title:
        findings.append(_finding(
            "TITLE_EMPTY", "标题为空", severity=SEVERITY_BLOCKING, evidence="",
            suggestion="生成标题", basis="§6 第 1 项：标题必须与正文一致"))
        return CheckResult(checker=CHECKER, status=CHECK_FAIL, findings=findings,
                           data={"title": title})

    # ---- 8) 体裁适配（长度）----
    if len(title) < limits.title_min:
        minors.append(_finding(
            "TITLE_TOO_SHORT", f"标题仅 {len(title)} 字，低于 {ctx.content_type} 建议下限 {limits.title_min}",
            severity=SEVERITY_MINOR, evidence=title,
            suggestion="补充主体或动作", basis="§6 第 8 项：体裁适配"))
    elif len(title) > limits.title_max:
        minors.append(_finding(
            "TITLE_TOO_LONG", f"标题 {len(title)} 字，超过建议上限 {limits.title_max}",
            severity=SEVERITY_MINOR, evidence=title,
            suggestion="压缩到 30 字以内", basis="§6 第 8/9 项：体裁适配与手机端可读性",
            auto_fixable=False))

    # ---- 2) 夸张 ----
    hit = next((w for w in _EXAGGERATION if w in title), None)
    if hit:
        findings.append(_finding(
            "TITLE_EXAGGERATED", f"标题含夸张表述「{hit}」",
            severity=SEVERITY_BLOCKING if getattr(cfg, "title_clickbait_block", True)
            else SEVERITY_MAJOR, evidence=title,
            suggestion="删除夸张修饰，只保留事实",
            basis="§6 第 2 项：夸张程度", auto_fixable=True))

    # ---- 2b) 规则库里的标题党词 ----
    rs = ctx.ruleset or default_ruleset()
    for h in rs.hit(title):
        if h.rule.rule_id in ("PLAT-001",):
            findings.append(_finding(
                "TITLE_CLICKBAIT", f"标题命中标题党规则「{h.keyword}」",
                severity=SEVERITY_BLOCKING, evidence=h.sentence,
                suggestion="改为陈述式标题",
                basis=f"规则 {h.rule.rule_id}@{h.rule.version}（{h.rule.source}）"))

    # ---- 3) 虚假悬念 ----
    hit = next((w for w in _SUSPENSE if w in title), None)
    if hit:
        findings.append(_finding(
            "TITLE_FALSE_SUSPENSE", f"标题用「{hit}」制造悬念，正文无法兑现",
            severity=SEVERITY_MAJOR, evidence=title,
            suggestion="把答案写进标题", basis="§6 第 3 项：虚假悬念",
            auto_fixable=True))

    # ---- 4) 制造恐慌 ----
    hit = next((w for w in _FEAR if w in title), None)
    if hit:
        findings.append(_finding(
            "TITLE_FEAR_MONGERING", f"标题含制造恐慌的表述「{hit}」",
            severity=SEVERITY_MAJOR, evidence=title,
            suggestion="删除恐吓性用语", basis="§6 第 4 项：制造恐慌",
            auto_fixable=True))

    # ---- 5) 数字误导 ----
    for m in _NUM_IN_TITLE.finditer(title):
        token = m.group(0).strip()
        num = m.group(1)
        if token in body:
            continue
        if num and num in body:
            minors.append(_finding(
                "TITLE_NUMBER_UNIT_MISMATCH",
                f"标题中的「{token}」单位与正文表述不一致",
                severity=SEVERITY_MINOR, evidence=token,
                suggestion="标题与正文使用同一写法",
                basis="§6 第 5 项：数字误导"))
        else:
            findings.append(_finding(
                "TITLE_NUMBER_UNSUPPORTED",
                f"标题出现数字「{token}」，正文中找不到对应事实",
                severity=SEVERITY_BLOCKING, evidence=title,
                suggestion="删除该数字，或把它写进正文并给出处",
                basis="§6 第 5 项：数字误导；§4：不得编造数字"))

    # ---- 6) 无依据绝对化 ----
    hit = next((w for w in _ABSOLUTE if w in title), None)
    if hit:
        findings.append(_finding(
            "TITLE_ABSOLUTE_CLAIM", f"标题含绝对化断言「{hit}」，正文无法支撑",
            severity=SEVERITY_MAJOR, evidence=title,
            suggestion="改为限定表述（多数/部分/在此次比赛中）",
            basis="§6 第 6 项：无依据绝对化", auto_fixable=True))

    # ---- 7) 关键词堆砌 ----
    if len(_SEP_HEAVY.findall(title)) >= 3:
        findings.append(_finding(
            "TITLE_KEYWORD_STUFFING", "标题分隔符过多，属关键词堆砌",
            severity=SEVERITY_MAJOR, evidence=title,
            suggestion="去掉堆砌的标签，只留一个主话题",
            basis="§6 第 7 项：关键词堆砌", auto_fixable=True))
    if len(_PUNCT_HEAVY.findall(title)) >= 1:
        findings.append(_finding(
            "TITLE_PUNCT_ABUSE", "标题连续使用多个感叹号/问号",
            severity=SEVERITY_MINOR, evidence=title,
            suggestion="保留一个标点",
            basis="§6 第 9 项：手机端可读性", auto_fixable=True))

    # ---- 1) 与正文一致 ----
    # 判据分两层：
    #   a) 标题的**主体**（第一个停顿之前的部分）必须出现在正文里；
    #   b) 标题字符在正文中的覆盖率作为辅助证据写进报告。
    # 不用"关键词全命中"，因为正文合理转述时本来就不会逐字复现标题。
    subject = re.split(r"[，、：:；;！!？?]", title)[0].strip()
    subject_hit = ""
    coverage = 0.0
    if body:
        title_chars = {c for c in title if "\u4e00" <= c <= "\u9fa5"}
        if title_chars:
            coverage = sum(1 for c in title_chars if c in body) / len(title_chars)
        # 主体判定：取标题开头 4/3/2 字，任一在正文出现即视为"讲的是同一件事"。
        # 不用整串前缀，因为正文合理转述时不会逐字复现标题。
        for k in (4, 3, 2):
            if len(subject) >= k and subject[:k] in body:
                subject_hit = subject[:k]
                break
        if not subject_hit:
            findings.append(_finding(
                "TITLE_BODY_MISMATCH",
                f"标题主体「{subject[:6]}」在正文中找不到，标题与正文可能不一致",
                severity=SEVERITY_MAJOR, evidence=title,
                suggestion="标题必须描述正文实际写了什么",
                basis="§6 第 1 项：准确反映正文"))

    # ---- 9) 手机端可读性 ----
    if len(title) > 20 and not re.search(r"[，、：:]", title):
        minors.append(_finding(
            "TITLE_MOBILE_HARD_TO_READ", f"标题 {len(title)} 字且无停顿标点，手机端难读",
            severity=SEVERITY_MINOR, evidence=title,
            suggestion="加一个停顿，或压缩长度",
            basis="§6 第 9 项：手机端可读性"))

    # ---- 10) 与历史标题重复 ----
    dup = None
    for item in ctx.history_fingerprints or []:
        other = str(item.get("title") or "")
        if not other:
            continue
        r = SequenceMatcher(None, _norm(title), _norm(other)).ratio()
        if r >= 0.90:
            dup = (other, r)
            break
    if dup:
        findings.append(_finding(
            "TITLE_DUPLICATE_HISTORY",
            f"标题与历史内容「{dup[0][:24]}」重合度 {dup[1]:.2f}",
            severity=SEVERITY_BLOCKING, evidence=title,
            suggestion="重写标题，突出本次内容的新信息",
            basis="§6 第 10 项：与历史标题重复"))

    data = {
        "title": title,
        "title_length": len(title),
        "limits": {"min": limits.title_min, "max": limits.title_max},
        "genre": ctx.content_type,
        "candidates": [],
    }
    if findings:
        return CheckResult(checker=CHECKER, status=CHECK_FAIL,
                           findings=findings + minors, data=data)
    return CheckResult(checker=CHECKER, status=CHECK_PASS,
                       findings=minors, data=data)


def score_title(title: str, ctx: ReviewContext, *,
                config: Optional[ReviewConfig] = None) -> TitleCandidate:
    """给单个候选标题打分（0-100），并列出问题。用于多候选择优。"""
    cfg = config or ctx.config or ReviewConfig()
    limits = cfg.limits_for(ctx.limits_key)   # D-069：weitoutiao 查首句导语
    issues: List[str] = []
    score = 100.0

    if not title.strip():
        return TitleCandidate(title, 0.0, ["TITLE_EMPTY"])

    for table, code, penalty in (
        (_EXAGGERATION, "TITLE_EXAGGERATED", 30),
        (_SUSPENSE, "TITLE_FALSE_SUSPENSE", 15),
        (_FEAR, "TITLE_FEAR_MONGERING", 20),
        (_ABSOLUTE, "TITLE_ABSOLUTE_CLAIM", 10),
    ):
        if any(w in title for w in table):
            issues.append(code)
            score -= penalty

    if len(title) < limits.title_min or len(title) > limits.title_max:
        issues.append("TITLE_LENGTH")
        score -= 8

    for m in _NUM_IN_TITLE.finditer(title):
        if m.group(0).strip() not in ctx.body:
            issues.append("TITLE_NUMBER_UNSUPPORTED")
            score -= 25
            break

    chunks = [c for c in re.findall(r"[\u4e00-\u9fa5]{2,}", title) if len(c) >= 2]
    if chunks:
        ratio = sum(1 for c in chunks if c in ctx.body) / len(chunks)
        if ratio < 0.34:
            issues.append("TITLE_BODY_MISMATCH")
            score -= 30
        elif ratio < 0.6:
            score -= 10

    return TitleCandidate(title, max(0.0, score), issues)


def best_of(candidates: Sequence[str], ctx: ReviewContext, *,
            config: Optional[ReviewConfig] = None) -> Optional[TitleCandidate]:
    """从多个候选标题里挑分数最高的一个。"""
    scored = [score_title(t, ctx, config=config) for t in candidates if str(t).strip()]
    if not scored:
        return None
    return max(scored, key=lambda c: c.score)


__all__ = ["check", "score_title", "best_of", "TitleCandidate", "CHECKER"]
