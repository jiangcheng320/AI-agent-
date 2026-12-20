"""§12 自动修改：**只做无风险修改，绝不补写事实。**

允许自动修的（白名单，写死在代码里）：
    错别字标点 / 重复句 / 重复段 / 长段拆分 / 套话删除 / 标题里的纯修饰词 / 多余空格

禁止自动修的（黑名单，同样是硬约束）：
    任何数字、任何日期、任何引语、任何"据 XX 表示"、任何事实性补充。
    §12 原话："不得自动猜测或补写未经核实的事实。"
    所以本模块的正则里**没有任何"插入内容"的路径**，只有"删除/替换标点"。

修改后必须：保存新版本、记录 diff、重算 SHA-256、**重新跑全部审核**。
旧版本的通过结果一律作废——这一点由编排层强制，不靠自觉。
"""
from __future__ import annotations

import copy
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .models import (
    SEVERITY_BLOCKING,
    SEVERITY_MAJOR,
    SEVERITY_MINOR,
    CheckResult,
    Finding,
    ReviewContext,
    compute_content_hash,
)

CHECKER = "revision_engine"

#: 允许删除的套话
_FILLER_PATTERNS = (
    "众所周知，", "众所周知,", "大家都知道，", "不得不说，", "可以说，",
    "我们可以看到，", "话不多说，", "首先，", "其次，", "最后，",
)
#: 标题里可安全删除的纯修饰词（不含任何事实信息）
_TITLE_MODIFIERS = (
    "震惊！", "震惊:", "震惊，", "不看后悔！", "必看！", "速看！",
    "史上最", "史上", "火爆全网", "全网刷屏", "炸裂", "逆天",
)
_FULLWIDTH_MAP = {
    ",": "，", ";": "；", ":": "：", "?": "？", "!": "！",
}


@dataclass
class RevisionIssue:
    code: str
    location: str
    severity: str
    original: str
    suggestion: str
    basis: str
    auto_fixable: bool = True

    def to_dict(self) -> Dict[str, Any]:
        return {
            "code": self.code, "location": self.location,
            "severity": self.severity, "original": self.original,
            "suggestion": self.suggestion, "basis": self.basis,
            "auto_fixable": self.auto_fixable,
        }


@dataclass
class Change:
    field: str
    before: str
    after: str
    reason: str

    def to_dict(self) -> Dict[str, Any]:
        return {"field": self.field, "before": self.before,
                "after": self.after, "reason": self.reason}


@dataclass
class RevisionResult:
    applied: bool = False
    new_draft: Any = None
    old_sha256: str = ""
    new_sha256: str = ""
    changes: List[Change] = field(default_factory=list)
    skipped: List[Dict[str, str]] = field(default_factory=list)
    #: 修改后**必须**重新审核；旧结论作废
    invalidates_previous_review: bool = True

    def to_dict(self) -> Dict[str, Any]:
        return {
            "applied": self.applied,
            "old_sha256": self.old_sha256,
            "new_sha256": self.new_sha256,
            "change_count": len(self.changes),
            "changes": [c.to_dict() for c in self.changes],
            "skipped": list(self.skipped),
            "invalidates_previous_review": self.invalidates_previous_review,
        }


def _eligible(issue: Any) -> bool:
    return (issue.auto_fixable is True and isinstance(issue.code, str) and bool(issue.code)
            and not issue.code.startswith(("FACT_", "LICENSE_", "MEDIA_", "POLICY_")))


def plan(ctx: ReviewContext, results: Dict[str, CheckResult]) -> List[RevisionIssue]:
    """从检查结果里挑出**可安全自动修**的问题。"""
    issues: List[RevisionIssue] = []
    for name, res in (results or {}).items():
        for f in res.findings:
            if not _eligible(f):
                continue
            issues.append(RevisionIssue(
                code=f.code, location=f.location, severity=f.severity,
                original=f.evidence, suggestion=f.suggestion, basis=f.basis,
                auto_fixable=True))
    return issues


def _strip_filler(text: str) -> Tuple[str, List[str]]:
    removed: List[str] = []
    out = text
    for pat in _FILLER_PATTERNS:
        if pat in out:
            out = out.replace(pat, "")
            removed.append(pat)
    return out, removed


#: 旧的字数门槛仍忽略空白和标点；它不再用于判断可删除的文本身份。
_DEDUP_IGNORE = re.compile(r"[\s。！？；!?;，,、]+")


def _dedupe_key(text: str) -> str:
    """删除比检测更保守：保留内部标点、空格及疑问语气。"""
    # 保留历史句号/感叹号变体去重，但不把问句与陈述句合并。
    return (text or "").strip().rstrip("。！!").rstrip()


def _dedupe_sentences(text: str) -> Tuple[str, int]:
    parts = re.split(r"(?<=[。！？!?])", text)
    seen: set = set()
    out: List[str] = []
    removed = 0
    for p in parts:
        key = _dedupe_key(p)
        if len(_DEDUP_IGNORE.sub("", key)) >= 12 and key in seen:
            removed += 1
            continue
        if key:
            seen.add(key)
        out.append(p)
    return "".join(out), removed


def _dedupe_paragraphs(text: str) -> Tuple[str, int]:
    """删除**完全相同**的重复段落。

    ``originality_checker`` 的 ``ORIG_PARAGRAPH_DUPLICATE`` 是按段落判的，
    而按句去重抓不到"整段重复但前一句没打句号"的情况（V3.3 实测案例 B）。
    这里只删归一化后**逐字相同**的段落：只要有差异就留给人看，
    因为"相近但不同"的段落删掉哪个都可能删掉信息。
    """
    paras = text.split("\n\n")
    seen: set = set()
    out: List[str] = []
    removed = 0
    for p in paras:
        key = _dedupe_key(p)
        if len(_DEDUP_IGNORE.sub("", key)) >= 20 and key in seen:
            removed += 1
            continue
        if key:
            seen.add(key)
        out.append(p)
    return "\n\n".join(out), removed


def _normalise_punct(text: str) -> Tuple[str, int]:
    count = 0
    out = text
    # 连续感叹号/句号收敛
    for pat, rep in ((r"[！!]{2,}", "！"), (r"[。]{2,}", "。"),
                     (r"[？?]{2,}", "？"), (r"[，,]{2,}", "，")):
        new, n = re.subn(pat, rep, out)
        if n:
            count += n
            out = new
    # 半角标点转全角（只处理中文句子里的）
    for half, full in _FULLWIDTH_MAP.items():
        if half in out:
            new = re.sub(rf"(?<=[\u4e00-\u9fa5]){re.escape(half)}", full, out)
            if new != out:
                count += 1
                out = new
    # 行尾空格
    cleaned = "\n".join(line.rstrip() for line in out.split("\n"))
    if cleaned != out:
        count += 1
        out = cleaned
    return out, count


def _split_long_paragraphs(text: str, limit: int = 400) -> Tuple[str, int]:
    paras = text.split("\n\n")
    out: List[str] = []
    changes = 0
    for p in paras:
        if len(p) <= limit:
            out.append(p)
            continue
        sents = re.split(r"(?<=[。！？])", p)
        buf = ""
        chunks: List[str] = []
        for s in sents:
            if len(buf) + len(s) > limit and buf:
                chunks.append(buf)
                buf = s
            else:
                buf += s
        if buf:
            chunks.append(buf)
        if len(chunks) > 1:
            changes += 1
        out.extend(c.strip() for c in chunks if c.strip())
    return "\n\n".join(out), changes


def _clean_title(title: str) -> Tuple[str, List[str]]:
    removed: List[str] = []
    out = title
    for mod in _TITLE_MODIFIERS:
        if mod in out:
            out = out.replace(mod, "")
            removed.append(mod)
    out = re.sub(r"[！!]{2,}", "！", out)
    out = re.sub(r"\s{2,}", " ", out).strip()
    return out, removed


def apply(ctx: ReviewContext, issues: Sequence[RevisionIssue]) -> RevisionResult:
    """执行安全修改。返回新草稿（不落库，落库由调用方负责）。"""
    result = RevisionResult(old_sha256=ctx.content_sha256)
    if ctx.draft is None:
        result.skipped.append({"code": "*", "reason": "没有草稿可修改"})
        return result

    if compute_content_hash(ctx.draft) != ctx.content_sha256:
        raise ValueError("REVISION_CONTENT_IDENTITY_MISMATCH")
    draft = copy.deepcopy(ctx.draft)
    if not any(_eligible(i) for i in issues):
        result.new_draft = draft
        result.new_sha256 = ctx.content_sha256
        result.skipped.append({"code": "*", "reason": "没有可安全自动修改的问题"})
        return result

    # ---- 正文：套话 ----
    body = str(getattr(draft, "body", "") or "")
    new_body, filler_removed = _strip_filler(body)
    if new_body != body:
        result.changes.append(Change("body", body[:120], new_body[:120],
                                     f"删除套话：{'、'.join(filler_removed)}"))
        body = new_body

    # ---- 正文：整段重复（必须先做：按句去重抓不到未终止的重复段）----
    new_body, para_removed = _dedupe_paragraphs(body)
    if new_body != body:
        result.changes.append(Change("body", body[:120], new_body[:120],
                                     f"删除重复段 {para_removed} 处"))
        body = new_body

    # ---- 正文：重复句 ----
    new_body, dup_removed = _dedupe_sentences(body)
    if new_body != body:
        result.changes.append(Change("body", body[:120], new_body[:120],
                                     f"删除重复句 {dup_removed} 处"))
        body = new_body

    # ---- 正文：标点与长段 ----
    new_body, punct_count = _normalise_punct(body)
    if new_body != body:
        result.changes.append(Change("body", body[:120], new_body[:120],
                                     f"标点/空格规范化 {punct_count} 处"))
        body = new_body

    new_body, split_count = _split_long_paragraphs(body)
    if new_body != body:
        result.changes.append(Change("body", body[:120], new_body[:120],
                                     f"拆分过长段落 {split_count} 处"))
        body = new_body

    if body != str(getattr(draft, "body", "") or ""):
        draft.body = body

    # ---- 标题：纯修饰词 ----
    title = str(getattr(draft, "title", "") or "")
    new_title, removed_mods = _clean_title(title)
    if new_title != title and new_title:
        result.changes.append(Change("title", title, new_title,
                                     f"删除夸张修饰：{'、'.join(removed_mods)}"))
        draft.title = new_title

    # ---- 摘要 / 开头句：只做标点规范化 ----
    for attr in ("summary", "opening", "video_caption"):
        val = str(getattr(draft, attr, "") or "")
        if not val:
            continue
        new_val, n = _normalise_punct(val)
        if new_val != val:
            result.changes.append(Change(attr, val[:80], new_val[:80],
                                         f"标点规范化 {n} 处"))
            setattr(draft, attr, new_val)

    # ---- 字幕：标点规范化 ----
    subs = list(getattr(draft, "subtitles", []) or [])
    if subs:
        new_subs = []
        changed = False
        for s in subs:
            ns, _ = _normalise_punct(str(s))
            if ns != s:
                changed = True
            new_subs.append(ns)
        if changed:
            result.changes.append(Change("subtitles", f"{len(subs)} 条",
                                         f"{len(new_subs)} 条", "字幕标点规范化"))
            draft.subtitles = new_subs

    # ---- 不许自动改的，如实登记 ----
    for i in issues:
        if i.code in ("STRUCT_NO_OPENING", "MEDIA_*", "LICENSE_*"):
            result.skipped.append({
                "code": i.code, "reason": "该问题需要补内容或补材料，自动修改会变成编造"})

    result.new_draft = draft
    result.new_sha256 = compute_content_hash(draft)
    result.applied = bool(result.changes) and result.new_sha256 != result.old_sha256
    if not result.applied and not result.changes:
        result.skipped.append({"code": "*", "reason": "没有可安全自动修改的问题"})
    return result


__all__ = ["plan", "apply", "RevisionIssue", "RevisionResult", "Change", "CHECKER"]
