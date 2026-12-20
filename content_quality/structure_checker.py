"""§7 正文结构与阅读体验审核：三类体裁**各有一套清单**。

article：段落切分、小标题、结尾完整、重复句
micro_post：开头句、篇幅、感叹号滥用、标签堆砌
video script：前 3 秒是否讲清、口播节奏、画面与解说是否对得上、
              字幕是否与脚本一致、是否有无依据结论、结尾是否收尾
"""
from __future__ import annotations

import re
from difflib import SequenceMatcher
from typing import Any, Dict, List, Optional

from .config import ReviewConfig
from .models import (
    CHECK_FAIL,
    CHECK_NEEDS_REVIEW,
    CHECK_NOT_APPLICABLE,
    CHECK_PASS,
    SEVERITY_BLOCKING,
    SEVERITY_MAJOR,
    SEVERITY_MINOR,
    CheckResult,
    Finding,
    ReviewContext,
)

CHECKER = "structure_checker"

_SENT_SPLIT = re.compile(r"[。！？；\n!?;]")
_FILLER = ("众所周知", "大家都知道", "不得不说", "可以说", "我们可以看到",
           "综上所述", "总而言之", "首先，其次", "话不多说")
_EVIDENCE_FREE = ("必将", "一定会成为", "毫无疑问", "可以预见", "迟早会")


def _finding(code: str, message: str, *, severity: str, location: str,
             evidence: str, suggestion: str, basis: str,
             auto_fixable: bool = False) -> Finding:
    return Finding(code=code, message=message, severity=severity,
                   location=location, evidence=evidence, suggestion=suggestion,
                   basis=basis, auto_fixable=auto_fixable, checker=CHECKER)


def _sentences(text: str) -> List[str]:
    return [s.strip() for s in _SENT_SPLIT.split(text or "") if s.strip()]


def _dup_sentence_findings(text: str, findings: List[Finding],
                           *, location_prefix: str = "body") -> None:
    """文内重复句。三类体裁都要查——微头条与脚本同样会复读。"""
    seen: Dict[str, int] = {}
    for i, s in enumerate(_sentences(text)):
        key = re.sub(r"\s", "", s)
        if len(key) < 12:
            continue
        if key in seen:
            findings.append(_finding(
                "STRUCT_DUPLICATE_SENTENCE",
                f"第 {i + 1} 句与第 {seen[key] + 1} 句完全相同",
                severity=SEVERITY_MAJOR, location=f"{location_prefix}#{i + 1}",
                evidence=s[:60], suggestion="删除重复句",
                basis="§7：重复句影响阅读", auto_fixable=True))
        else:
            seen[key] = i


def _check_article(ctx: ReviewContext, cfg: ReviewConfig,
                   findings: List[Finding], minors: List[Finding],
                   data: Dict[str, Any]) -> None:
    lim = cfg.limits_for(ctx.limits_key)       # D-069：weitoutiao 用自己的长度阈值
    body = ctx.body
    paras = ctx.paragraphs()
    data["paragraph_count"] = len(paras)
    data["body_length"] = len(body)
    if ctx.limits_key == "weitoutiao":
        _check_weitoutiao(ctx, lim, findings, data)

    if len(body) < lim.body_min:
        findings.append(_finding(
            "STRUCT_BODY_TOO_SHORT",
            f"正文 {len(body)} 字，低于文章下限 {lim.body_min} 字，信息量不足",
            severity=SEVERITY_MAJOR, location="body", evidence=body[:60],
            suggestion="补充事件经过、背景与影响面",
            basis="§7 article：结构完整性与信息量"))
    if len(body) > lim.body_max:
        minors.append(_finding(
            "STRUCT_BODY_TOO_LONG", f"正文 {len(body)} 字，超过上限 {lim.body_max}",
            severity=SEVERITY_MINOR, location="body", evidence=f"{len(body)} 字",
            suggestion="删减冗余段落", basis="§7 article：可读性"))

    if len(body) > 300 and len(paras) < 2:
        findings.append(_finding(
            "STRUCT_NO_PARAGRAPH_SPLIT",
            f"正文 {len(body)} 字却没有分段，手机端几乎无法阅读",
            severity=SEVERITY_MAJOR, location="body", evidence=body[:80],
            suggestion="按语义拆成 3 段以上",
            basis="§7 article：段落切分", auto_fixable=True))

    for i, p in enumerate(paras):
        if len(p) > 500:
            minors.append(_finding(
                "STRUCT_WALL_OF_TEXT", f"第 {i + 1} 段长达 {len(p)} 字，属大段文字墙",
                severity=SEVERITY_MINOR, location=f"body#{i + 1}", evidence=p[:60],
                suggestion="拆成 2-3 段", basis="§7 article：可读性",
                auto_fixable=True))

    # 重复句（文内）
    _dup_sentence_findings(body, findings)

    # 小标题
    subs = getattr(ctx.draft, "subheadings", []) or []
    data["subheading_count"] = len(subs)
    if len(body) > 800 and not subs:
        minors.append(_finding(
            "STRUCT_NO_SUBHEADING", f"正文 {len(body)} 字但没有小标题，长文缺少导航",
            severity=SEVERITY_MINOR, location="body", evidence="",
            suggestion="加 2-3 个小标题",
            basis="§7 article：结构层次"))

    # 结尾完整性
    if paras:
        last = paras[-1].rstrip()
        if last and last[-1] not in "。！？…”』」)）":
            findings.append(_finding(
                "STRUCT_ABRUPT_ENDING", "正文结尾缺少收束标点，疑似被截断",
                severity=SEVERITY_MAJOR, location=f"body#{len(paras)}",
                evidence=last[-40:], suggestion="补完整结尾句",
                basis="§7：结尾必须完整", auto_fixable=True))

    # 空话套话
    filler = [w for w in _FILLER if w in body]
    data["filler_hits"] = filler
    if len(filler) >= 2:
        minors.append(_finding(
            "STRUCT_FILLER_HEAVY", f"套话偏多：{'、'.join(filler[:4])}",
            severity=SEVERITY_MINOR, location="body", evidence="、".join(filler[:4]),
            suggestion="删掉套话，直接给信息",
            basis="§7：信息密度"))


_WTT_AI_LABEL = "本文由AI生成。"


def weitoutiao_lead(body: str) -> str:
    """D-069：weitoutiao 的首句导语 = 第一段里第一个句末标点（。！？!?）为止的句子。"""
    raw = (body or "").replace("\r\n", "\n").strip()
    first = raw.split("\n\n", 1)[0].strip()
    m = re.search(r"[。！？!?]", first)
    return first[:m.end()].strip() if m else first


def _check_weitoutiao(ctx: ReviewContext, lim: Any,
                      findings: List[Finding], data: Dict[str, Any]) -> None:
    """D-069：weitoutiao 格式附加项（只收紧，不替代 article 清单）。

    - 正文超过上限：major（article 的超长只记 minor）；
    - 段落数（不计末段 AI 标识）须在 [paragraph_min, 4]；
    - 首句导语须是陈述句（以「。」收尾，不得以问号/感叹号收尾）；
    - 草稿 title 必须等于当前正文首句（标题类检查改查首句；revise 改动首句后不一致即拦）。
    """
    body = ctx.body
    paras = [p for p in ctx.paragraphs() if p != _WTT_AI_LABEL]
    lead = weitoutiao_lead(body)
    data.update({"output_format": "weitoutiao", "content_paragraph_count": len(paras),
                 "lead": lead[:80]})
    if len(body) > lim.body_max:
        findings.append(_finding(
            "STRUCT_WTT_BODY_TOO_LONG", f"微头条正文 {len(body)} 字，超过上限 {lim.body_max} 字",
            severity=SEVERITY_MAJOR, location="body", evidence=f"{len(body)} 字",
            suggestion="压缩到 800 字以内", basis="D-069 weitoutiao：正文 300–800 字"))
    if not (max(1, lim.paragraph_min) <= len(paras) <= 4):
        findings.append(_finding(
            "STRUCT_WTT_PARAGRAPH_COUNT", f"微头条正文 {len(paras)} 段，应为 2–4 段",
            severity=SEVERITY_MAJOR, location="body", evidence=f"{len(paras)} 段",
            suggestion="整理为 2–4 个短段落", basis="D-069 weitoutiao：2–4 段"))
    if not lead.endswith("。"):
        findings.append(_finding(
            "STRUCT_WTT_LEAD_NOT_DECLARATIVE", "首句导语不是以「。」收尾的陈述句",
            severity=SEVERITY_MAJOR, location="body#1", evidence=lead[:60],
            suggestion="首句直接陈述事实，不用问句、感叹句或悬念",
            basis="D-069 weitoutiao：首句为事实导语"))
    if ctx.title.strip() != lead:
        findings.append(_finding(
            "STRUCT_WTT_LEAD_MISMATCH", "草稿标题字段与正文首句不一致，标题类检查无法覆盖实际首句",
            severity=SEVERITY_MAJOR, location="title", evidence=f"{ctx.title[:30]} ≠ {lead[:30]}",
            suggestion="重新生成", basis="D-069 weitoutiao：标题类检查改查首句"))


def _check_micro_post(ctx: ReviewContext, cfg: ReviewConfig,
                      findings: List[Finding], minors: List[Finding],
                      data: Dict[str, Any]) -> None:
    lim = cfg.limits_for("micro_post")
    body = ctx.body
    opening = str(getattr(ctx.draft, "opening", "") or "").strip()
    data.update({"opening_length": len(opening), "body_length": len(body)})

    if not opening:
        findings.append(_finding(
            "STRUCT_NO_OPENING", "微头条缺少开头句，读者第一眼拿不到信息",
            severity=SEVERITY_MAJOR, location="opening", evidence="",
            suggestion="补一句 40 字内、带信息量的开头",
            basis="§7 micro_post：开头句"))
    elif len(opening) > 40:
        minors.append(_finding(
            "STRUCT_OPENING_TOO_LONG", f"开头句 {len(opening)} 字，超过 40 字",
            severity=SEVERITY_MINOR, location="opening", evidence=opening[:60],
            suggestion="压缩到 40 字内",
            basis="§7 micro_post：开头句", auto_fixable=True))

    if len(body) < lim.micro_body_min:
        findings.append(_finding(
            "STRUCT_BODY_TOO_SHORT",
            f"正文 {len(body)} 字，低于微头条下限 {lim.micro_body_min} 字",
            severity=SEVERITY_MAJOR, location="body", evidence=body[:60],
            suggestion="补充一个具体信息点", basis="§7 micro_post：篇幅"))
    elif len(body) > lim.body_max:
        minors.append(_finding(
            "STRUCT_BODY_TOO_LONG", f"正文 {len(body)} 字，超过 {lim.body_max} 字，已不像微头条",
            severity=SEVERITY_MINOR, location="body", evidence=f"{len(body)} 字",
            suggestion="删减或改发文章", basis="§7 micro_post：体裁适配"))

    _dup_sentence_findings(body, findings)

    if body.count("！") + body.count("!") >= 3:
        minors.append(_finding(
            "STRUCT_EXCLAMATION_ABUSE", "感叹号过多，语气浮夸",
            severity=SEVERITY_MINOR, location="body", evidence="",
            suggestion="最多保留一个感叹号",
            basis="§7 micro_post：语气", auto_fixable=True))

    tags = getattr(ctx.draft, "tags", []) or []
    data["tag_count"] = len(tags)
    if len(tags) > 5:
        minors.append(_finding(
            "STRUCT_TAG_STUFFING", f"标签 {len(tags)} 个，属堆砌",
            severity=SEVERITY_MINOR, location="tags", evidence="、".join(map(str, tags[:6])),
            suggestion="保留 3 个以内高相关标签",
            basis="§7：标签堆砌", auto_fixable=True))


def _check_video(ctx: ReviewContext, cfg: ReviewConfig,
                 findings: List[Finding], minors: List[Finding],
                 data: Dict[str, Any]) -> None:
    lim = cfg.limits_for("video")
    script = ctx.body
    sents = _sentences(script)
    shots = [s for s in (getattr(ctx.draft, "shots", []) or []) if isinstance(s, dict)]
    subs = [str(s) for s in (getattr(ctx.draft, "subtitles", []) or [])]
    data.update({"script_length": len(script), "shot_count": len(shots),
                 "subtitle_count": len(subs)})

    if len(script) < lim.script_min:
        findings.append(_finding(
            "STRUCT_SCRIPT_TOO_SHORT",
            f"口播脚本 {len(script)} 字，低于 {lim.script_min} 字，撑不起一条视频",
            severity=SEVERITY_MAJOR, location="body", evidence=script[:60],
            suggestion="补足信息点与展开", basis="§7 video：脚本完整性"))

    # 前 3 秒：第一句必须含主体或事件，不能是寒暄/铺垫
    _dup_sentence_findings(script, findings)
    first = sents[0] if sents else ""
    data["first_sentence"] = first[:60]
    greeting = ("大家好", "欢迎来到", "今天我们来", "Hello", "哈喽", "各位朋友")
    if first and (any(g in first for g in greeting) or len(first) < 8):
        findings.append(_finding(
            "STRUCT_WEAK_HOOK",
            f"第一句「{first[:24]}」是寒暄或过短，前 3 秒没有信息增量",
            severity=SEVERITY_MAJOR, location="body#1", evidence=first[:60],
            suggestion="第一句直接给事件或结论",
            basis="§7 video：前 3 秒必须讲清楚", auto_fixable=True))

    # 口播节奏：中文口播约 4-6 字/秒；按 30 秒估一版时长
    chars_per_sec = len(script) / 30.0
    data["estimated_chars_per_second"] = round(chars_per_sec, 2)
    if chars_per_sec > 8:
        minors.append(_finding(
            "STRUCT_PACING_TOO_FAST",
            f"脚本约 {chars_per_sec:.1f} 字/秒（按 30 秒估算），口播会赶",
            severity=SEVERITY_MINOR, location="body", evidence="",
            suggestion="删减或分镜", basis="§7 video：解说节奏"))

    # 画面与解说一致性
    if shots:
        mismatched = []
        for i, sh in enumerate(shots):
            narration = str(sh.get("narration") or "")
            shot = str(sh.get("shot") or "")
            if not narration or not shot:
                mismatched.append((i + 1, "缺少画面或解说"))
                continue
            if not any(c in script for c in re.findall(r"[\u4e00-\u9fa5]{2,4}", narration)[:3]):
                r = SequenceMatcher(None, narration, script).ratio()
                if r < 0.10:
                    mismatched.append((i + 1, f"画面解说与脚本重合度仅 {r:.2f}"))
        data["shot_mismatch"] = mismatched
        if mismatched:
            first_bad = mismatched[0]
            findings.append(_finding(
                "STRUCT_SHOT_NARRATION_MISMATCH",
                f"共 {len(mismatched)} 个镜头的画面/解说不匹配（首个：镜头 {first_bad[0]}，{first_bad[1]}）",
                severity=SEVERITY_MAJOR, location="shots", evidence=str(mismatched[:3]),
                suggestion="逐镜对齐画面描述与对应解说",
                basis="§7 video：画面与解说必须一致"))

    # 字幕与脚本一致性
    if subs:
        bad_subs = []
        for i, s in enumerate(subs):
            if not s.strip():
                bad_subs.append(i + 1)
                continue
            r = SequenceMatcher(None, s, script).ratio()
            if r < 0.25 and s not in script:
                bad_subs.append(i + 1)
        data["subtitle_mismatch"] = bad_subs
        if bad_subs:
            findings.append(_finding(
                "STRUCT_SUBTITLE_MISMATCH",
                f"{len(bad_subs)} 条字幕与脚本对不上（第 {bad_subs[:5]} 条）",
                severity=SEVERITY_MAJOR, location="subtitles",
                evidence="；".join(subs[i - 1][:20] for i in bad_subs[:3]),
                suggestion="字幕必须逐句对应口播内容",
                basis="§7 video：字幕准确性"))

    # 无依据结论
    hit = next((w for w in _EVIDENCE_FREE if w in script), None)
    if hit:
        minors.append(_finding(
            "STRUCT_EVIDENCE_FREE_CONCLUSION", f"脚本含无依据的断言「{hit}」",
            severity=SEVERITY_MINOR, location="body", evidence=hit,
            suggestion="改为限定表述或补依据",
            basis="§7 video：不得给无依据结论"))

    # 结尾完整
    last = sents[-1] if sents else ""
    data["last_sentence"] = last[:60]
    if script and script.rstrip()[-1] not in "。！？…”』」)）":
        findings.append(_finding(
            "STRUCT_ABRUPT_ENDING", "脚本结尾缺少收束标点，疑似被截断",
            severity=SEVERITY_MAJOR, location="body", evidence=script[-40:],
            suggestion="补完整结尾", basis="§7 video：结尾完整",
            auto_fixable=True))


def check(ctx: ReviewContext, *, config: Optional[ReviewConfig] = None) -> CheckResult:
    cfg = config or ctx.config or ReviewConfig()
    findings: List[Finding] = []
    minors: List[Finding] = []
    data: Dict[str, Any] = {"genre": ctx.content_type}

    if not ctx.body.strip():
        return CheckResult(
            checker=CHECKER, status=CHECK_FAIL,
            findings=[_finding(
                "STRUCT_BODY_EMPTY", "正文为空", severity=SEVERITY_BLOCKING,
                location="body", evidence="", suggestion="重新生成",
                basis="§7：没有正文谈不上结构")],
            data=data)

    if ctx.content_type == "article":
        _check_article(ctx, cfg, findings, minors, data)
    elif ctx.content_type == "micro_post":
        _check_micro_post(ctx, cfg, findings, minors, data)
    elif ctx.content_type == "video":
        _check_video(ctx, cfg, findings, minors, data)
    else:
        return CheckResult(
            checker=CHECKER, status=CHECK_NOT_APPLICABLE,
            data={"reason": f"未知体裁 {ctx.content_type}，无对应结构清单"})

    if findings:
        return CheckResult(checker=CHECKER, status=CHECK_FAIL,
                           findings=findings + minors, data=data)
    return CheckResult(checker=CHECKER, status=CHECK_PASS,
                       findings=minors, data=data)


__all__ = ["check", "CHECKER"]
