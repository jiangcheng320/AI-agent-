"""§5 原创性与重复内容审核。

必须说清的一件事：
    **"原创性检查"不是"规避版权检测"。** 本模块的产出只有两类动作——
    ① 要求补来源与署名；② 要求改写/降重。**绝不会给出"删掉来源""抹掉出处"
    "换同义词绕过检测"这类建议**，那既违反 §5 也违反基本职业伦理。
    相似度指标只是**辅助证据**，最终判定必须落到"这段文字与哪份材料高度重合"。

六项检查：
    1. 与原始来源的相似度        2. 与历史生成内容的相似度
    3. 标题重复                  4. 段落级重复
    5. 同义改写式"伪原创"        6. 跨题材异常重合
另外记录改写谱系（``rewrite_of`` / ``source_url``），保证任何一条内容都能回答
"它是从哪份材料改出来的"。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from difflib import SequenceMatcher
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .config import ReviewConfig
from .source_copy import news_body_matches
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

CHECKER = "originality_checker"

_SENT_SPLIT = re.compile(r"[。！？；\n!?;]")
_WORD_RE = re.compile(r"[\u4e00-\u9fa5]{2,}|[A-Za-z]{2,}")


def _norm(text: str) -> str:
    """归一化：去掉空白与常见标点，只保留可比较的字。"""
    return re.sub(r"[\s\u3000，。！？、；：“”‘’（）()《》【】…—\-·,.!?;:\"'\[\]]", "",
                  text or "")


def _ratio(a: str, b: str) -> float:
    a, b = _norm(a), _norm(b)
    if not a or not b:
        return 0.0
    return SequenceMatcher(None, a, b).ratio()


def _shingles(text: str, k: int = 8) -> set:
    t = _norm(text)
    if len(t) < k:
        return {t} if t else set()
    return {t[i:i + k] for i in range(len(t) - k + 1)}


def _jaccard(a: str, b: str, k: int = 8) -> float:
    sa, sb = _shingles(a, k), _shingles(b, k)
    if not sa or not sb:
        return 0.0
    return len(sa & sb) / len(sa | sb)


@dataclass
class Similarity:
    target: str
    target_id: str
    ratio: float
    jaccard: float
    kind: str = "history"     # source | history | title | paragraph

    def to_dict(self) -> Dict[str, Any]:
        return {
            "target": self.target[:120],
            "target_id": self.target_id,
            "ratio": round(self.ratio, 4),
            "jaccard": round(self.jaccard, 4),
            "kind": self.kind,
        }


def _finding(code: str, message: str, *, severity: str, location: str,
             evidence: str, suggestion: str, basis: str,
             auto_fixable: bool = False) -> Finding:
    return Finding(code=code, message=message, severity=severity,
                   location=location, evidence=evidence, suggestion=suggestion,
                   basis=basis, auto_fixable=auto_fixable, checker=CHECKER)


def _history_items(ctx: ReviewContext) -> List[Dict[str, Any]]:
    out = []
    for item in ctx.history_fingerprints or []:
        if isinstance(item, dict):
            out.append(item)
    return out


def check(ctx: ReviewContext, *, config: Optional[ReviewConfig] = None) -> CheckResult:
    cfg = config or ctx.config or ReviewConfig()
    fail_line = float(getattr(cfg, "similarity_fail", 0.85) or 0.85)
    warn_line = float(getattr(cfg, "similarity_warn", 0.60) or 0.60)

    findings: List[Finding] = []
    minors: List[Finding] = []
    sims: List[Similarity] = []
    data: Dict[str, Any] = {}

    text = ctx.text
    body = ctx.body
    title = ctx.title

    # ---- 改写谱系（必须留痕）----
    topic = ctx.topic or {}
    lineage = {
        "source_url": str(topic.get("source_url") or ""),
        "source_platform": str(topic.get("source") or ""),
        "trend_id": str(topic.get("trend_id") or ""),
        "rewrite_of": str((ctx.extra or {}).get("rewrite_of") or ""),
        "generation_model": str((ctx.generation or {}).get("model") or ""),
    }
    data["lineage"] = lineage
    if not lineage["source_url"]:
        findings.append(_finding(
            "ORIG_NO_SOURCE", "缺少来源链接，无法证明内容的材料出处",
            severity=SEVERITY_BLOCKING, location="source_url", evidence="",
            suggestion="补齐来源链接并在正文标注出处",
            basis="§5：必须保留来源与改写谱系；不得要求隐藏来源"))

    # ---- 1) 与原始来源的相似度 ----
    source_text = " ".join(str(topic.get(k) or "")
                           for k in ("title", "extra_text", "digest"))
    extra = topic.get("extra") or {}
    if isinstance(extra, dict):
        source_text += " " + " ".join(
            str(v) for k, v in extra.items()
            if isinstance(v, (str, int, float)) and "model" not in str(k).lower())
    if source_text.strip():
        r = _ratio(body, source_text)
        j = _jaccard(body, source_text)
        sims.append(Similarity(source_text, "source", r, j, kind="source"))
        if r >= fail_line:
            findings.append(_finding(
                "ORIG_COPIED_FROM_SOURCE",
                f"正文与来源材料字面重合度 {r:.2f}（阈值 {fail_line:.2f}），属搬运而非原创",
                severity=SEVERITY_BLOCKING, location="body",
                evidence=source_text[:120],
                suggestion="用自己的话重写，并保留来源标注（不得删除出处）",
                basis="§5 第 1 项：与原始来源的相似度"))
        elif r >= warn_line:
            minors.append(_finding(
                "ORIG_SOURCE_OVERLAP",
                f"正文与来源材料重合度 {r:.2f}，建议增加独立分析",
                severity=SEVERITY_MINOR, location="body",
                evidence=f"{r:.2f}",
                suggestion="补充自己的观察与解释，降低重合",
                basis="§5：相似度仅作辅助指标"))

    # 正文实际来自 news.content / merged_sources；不能仅查旧标题和摘要。
    # 原始来源不论准入等级，均可用于识别重合风险，绝不因此成为事实证据。
    body_matches = news_body_matches(body, topic, normalize=_norm)
    data["news_body_comparisons"] = []
    for source_id, raw, r, exact_excerpt in body_matches:
        j = _jaccard(body, raw)
        sims.append(Similarity(raw, source_id, r, j, kind="source"))
        data["news_body_comparisons"].append({
            "source_id": source_id, "ratio": round(r, 4),
            "jaccard": round(j, 4), "exact_long_excerpt": exact_excerpt,
        })
        if r >= fail_line or exact_excerpt:
            findings.append(_finding(
                "ORIG_COPIED_FROM_SOURCE",
                f"正文与采集正文 {source_id} 高度重合（整体相似度 {r:.2f}；"
                f"长稿完整摘录={exact_excerpt}），存在搬运风险",
                severity=SEVERITY_BLOCKING, location="body",
                evidence=body[:120] if exact_excerpt else raw[:120],
                suggestion="重新组织事实、补充有依据的独立分析并保留来源标注",
                basis="§5 第 1 项：独立比较采集正文；完整摘录至少80个归一化字符"))
        elif r >= warn_line:
            minors.append(_finding(
                "ORIG_SOURCE_OVERLAP",
                f"正文与采集正文 {source_id} 重合度 {r:.2f}，建议增加独立分析",
                severity=SEVERITY_MINOR, location="body",
                evidence=raw[:120],
                suggestion="补充有依据的观察与解释，保留出处",
                basis="§5：相似度仅作辅助指标"))

    # ---- 2) 与历史生成内容的相似度 ----
    worst_hist: Optional[Similarity] = None
    for item in _history_items(ctx):
        other_text = str(item.get("text") or item.get("body") or "")
        other_title = str(item.get("title") or "")
        other_id = str(item.get("content_id") or item.get("task_id") or "")
        if other_text:
            r = _ratio(body, other_text)
            j = _jaccard(body, other_text)
            s = Similarity(other_text, other_id, r, j, kind="history")
        elif other_title:
            r = _ratio(title, other_title)
            j = _jaccard(title, other_title, k=4)
            s = Similarity(other_title, other_id, r, j, kind="title")
        else:
            continue
        sims.append(s)
        if worst_hist is None or s.ratio > worst_hist.ratio:
            worst_hist = s

        # ---- 6) 跨题材异常重合：标题几乎无关，正文却高度重合 ----
        if other_title and other_text:
            t_ratio = _ratio(title, other_title)
            b_ratio = _ratio(body, other_text)
            if b_ratio >= fail_line and t_ratio < 0.30:
                findings.append(_finding(
                    "ORIG_CROSS_TOPIC_OVERLAP",
                    f"与另一题材内容正文重合度 {b_ratio:.2f} 但标题几乎无关"
                    f"（{t_ratio:.2f}），疑似换题复用旧稿",
                    severity=SEVERITY_BLOCKING, location="body",
                    evidence=f"{other_id}: {other_title[:40]}",
                    suggestion="重写正文，不得换标题复用旧稿",
                    basis="§5 第 6 项：跨题材异常重合"))

    if worst_hist and worst_hist.ratio >= fail_line:
        findings.append(_finding(
            "ORIG_DUPLICATE_HISTORY",
            f"与历史内容 {worst_hist.target_id[:8]} 重合度 {worst_hist.ratio:.2f}，"
            f"超过 {fail_line:.2f} 硬线",
            severity=SEVERITY_BLOCKING, location="body",
            evidence=worst_hist.target[:120],
            suggestion="更换选题角度或重写正文",
            basis="§5 第 2 项：与历史生成内容的相似度"))
    elif worst_hist and worst_hist.ratio >= warn_line:
        minors.append(_finding(
            "ORIG_HISTORY_OVERLAP",
            f"与历史内容重合度 {worst_hist.ratio:.2f}，建议差异化",
            severity=SEVERITY_MINOR, location="body",
            evidence=worst_hist.target[:80],
            suggestion="增加与历史内容不同的信息点",
            basis="§5：相似度辅助判断"))

    # ---- 3) 标题重复 ----
    dup_title = None
    for item in _history_items(ctx):
        other_title = str(item.get("title") or "")
        if not other_title:
            continue
        r = _ratio(title, other_title)
        if r >= 0.92:
            dup_title = (other_title, r)
            break
    if dup_title:
        findings.append(_finding(
            "ORIG_TITLE_DUPLICATE",
            f"标题与历史内容重合度 {dup_title[1]:.2f}，属重复标题",
            severity=SEVERITY_BLOCKING, location="title",
            evidence=f"{dup_title[0]}",
            suggestion="重写标题，突出本条内容独有的信息",
            basis="§5 第 3 项：标题重复"))

    # ---- 4) 段落级重复（文内 + 历史）----
    paras = [p for p in ctx.paragraphs() if len(p) >= 20]
    for i in range(len(paras)):
        for j in range(i + 1, len(paras)):
            r = _ratio(paras[i], paras[j])
            if r >= 0.90:
                findings.append(_finding(
                    "ORIG_PARAGRAPH_DUPLICATE",
                    f"正文第 {i + 1} 段与第 {j + 1} 段几乎相同（{r:.2f}）",
                    severity=SEVERITY_MAJOR, location=f"body#{i + 1}",
                    evidence=paras[i][:80],
                    suggestion="删除重复段落，或合并为一段",
                    basis="§5 第 4 项：段落重复", auto_fixable=True))

    for item in _history_items(ctx):
        other_text = str(item.get("text") or item.get("body") or "")
        if not other_text:
            continue
        other_paras = [p for p in _SENT_SPLIT.split(other_text) if len(p) >= 20]
        for p in paras:
            for op in other_paras:
                if _ratio(p, op) >= 0.90:
                    findings.append(_finding(
                        "ORIG_PARAGRAPH_COPIED",
                        "存在与历史内容几乎相同的段落",
                        severity=SEVERITY_BLOCKING, location="body",
                        evidence=p[:80],
                        suggestion="重写该段",
                        basis="§5 第 4 项：段落级重复"))
                    break

    # ---- 5) 同义改写式"伪原创" ----
    # 特征：整体相似度处于"可疑带"，但用词分布被明显替换（雅卡尔低、序列比高），
    # 且长度接近原稿 —— 典型的"换词不换骨架"。
    pseudo = None
    for s in sims:
        if s.kind == "source" and warn_line <= s.ratio < fail_line and s.jaccard < 0.25:
            pseudo = s
            break
    if pseudo:
        findings.append(_finding(
            "ORIG_PSEUDO_REWRITE",
            f"与来源材料序列相似度 {pseudo.ratio:.2f} 但片段重合仅 {pseudo.jaccard:.2f}，"
            "呈「换同义词不换结构」的伪原创特征",
            severity=SEVERITY_MAJOR, location="body",
            evidence=pseudo.target[:100],
            suggestion="改变论述结构并补充独立信息，而不是替换词汇",
            basis="§5 第 5 项：同义改写式伪原创"))

    # ---- 引用 / 转述 / 原创分析 的构成（写进报告，供人工判读）----
    quoted = re.findall(r"[「『“\"]([^」』”\"]{4,120})[」』”\"]", text)
    attribution_markers = ("据", "来源", "报道", "援引", "原文", "记者")
    attribution_count = sum(1 for m in attribution_markers if m in text)
    data.update({
        "similarities": [s.to_dict() for s in sims],
        "worst_history_ratio": round(worst_hist.ratio, 4) if worst_hist else 0.0,
        "quoted_spans": len(quoted),
        "attribution_markers": attribution_count,
        "composition_note": "引用（带引号）/ 事实转述 / 原创分析 的区分需人工判读，此处只给计数",
        "thresholds": {"fail": fail_line, "warn": warn_line},
        "metric_note": "相似度仅作辅助证据，判定依据必须落到具体重合材料",
    })

    if findings:
        return CheckResult(checker=CHECKER, status=CHECK_FAIL,
                           findings=findings + minors, data=data)
    return CheckResult(checker=CHECKER, status=CHECK_PASS,
                       findings=minors, data=data)


__all__ = ["check", "Similarity", "CHECKER"]
