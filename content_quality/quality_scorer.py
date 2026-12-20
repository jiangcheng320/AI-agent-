"""§10 质量评分：100 分制，**每一分都要能说出理由**。

权重（严格按指令）：
    事实准确性与证据 25 / 信息价值与深度 15 / 原创性与重复度 15 /
    标题与正文一致性 10 / 结构和可读性 10 / 合规及风险 10 /
    素材质量和版权 10 / 体裁适配 5

两条硬规则：
1. **分数不能抵消硬闸门失败。** 任何 blocking finding 都会让最终判定变成 REJECT，
   与总分无关（由 :func:`content_quality.models.decide` 保证）。
2 **评分不调模型。** 纯规则计算。让生成模型给自己打分必然虚高，
   那正是 §11 要求"生成者与复审者分离"的原因。
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional, Sequence

from .config import SCORE_LABELS, SCORE_WEIGHTS, ReviewConfig
from .structure_checker import _FILLER
from .value_signals import value_score
from .models import (
    CHECK_ERROR,
    CHECK_FAIL,
    CHECK_NEEDS_REVIEW,
    SEVERITY_BLOCKING,
    SEVERITY_MAJOR,
    SEVERITY_MINOR,
    CheckResult,
    QualityScore,
    ReviewContext,
    ScoreItem,
)

CHECKER = "quality_scorer"


def _find(result: Optional[CheckResult], severity: str) -> List[Any]:
    if result is None:
        return []
    return [f for f in result.findings if f.severity == severity]


def _penalise(base: float, result: Optional[CheckResult],
              *, blocking: float, major: float, minor: float) -> float:
    """按发现条数扣分，扣到 0 为止。"""
    score = base
    score -= len(_find(result, SEVERITY_BLOCKING)) * blocking
    score -= len(_find(result, SEVERITY_MAJOR)) * major
    score -= len(_find(result, SEVERITY_MINOR)) * minor
    return max(0.0, score)


def _status_factor(result: Optional[CheckResult]) -> float:
    """检查状态的兜底系数：ERROR 归零，NEEDS_REVIEW 打对折。"""
    if result is None:
        return 0.0
    if result.status == CHECK_ERROR:
        return 0.0
    if result.status == CHECK_NEEDS_REVIEW:
        return 0.5
    return 1.0


def score(ctx: ReviewContext, results: Dict[str, CheckResult], *,
          config: Optional[ReviewConfig] = None) -> QualityScore:
    """按 8 个维度打分。``results`` 的键是 checker 名。"""
    cfg = config or ctx.config or ReviewConfig()
    items: List[ScoreItem] = []

    fact_r = results.get("fact_checker")
    title_r = results.get("title_checker")
    struct_r = results.get("structure_checker")
    policy_r = results.get("policy_checker")
    orig_r = results.get("originality_checker")
    media_r = results.get("media_checker")
    license_r = results.get("license_checker")
    topic_r = results.get("topic_gate")
    source_r = results.get("source_verifier")

    # ---- 1) 事实准确性与证据 (25) ----
    w = SCORE_WEIGHTS["fact"]
    fact_data = fact_r.data if fact_r is not None and isinstance(fact_r.data, dict) else {}
    claim_count = fact_data.get("claim_count")
    verified = fact_data.get("verified")
    if fact_r is None or fact_r.status == CHECK_ERROR:
        raw = 0.0
        basis = "事实核验缺失或异常，不计分"
    elif (fact_r.status == "NOT_APPLICABLE"
          and type(fact_data.get("claim_count", 0)) is int and fact_data.get("claim_count", 0) == 0
          and type(fact_data.get("verified", 0)) is int and fact_data.get("verified", 0) == 0):
        # Preserve the explicit no-claims convention used by fact_checker.
        raw = w * 0.8
        basis = "正文无可核验的具体断言（无数字/日期/引语），按 80% 计基础分"
    elif (fact_r.status != "NOT_APPLICABLE" and type(claim_count) is int
          and type(verified) is int and 0 <= verified <= claim_count and claim_count > 0):
        raw = w * (verified / claim_count)
        basis = f"{verified}/{claim_count} 条可核验断言与采集载荷一致"
    else:
        raw = 0.0
        basis = "事实核验计数缺失或不一致，不计分"
    raw = _penalise(raw, fact_r, blocking=w, major=w * 0.4, minor=1)
    if fact_r is not None and fact_r.status == CHECK_NEEDS_REVIEW:
        raw *= _status_factor(fact_r)
        basis += "；待复核，得分减半"
    if source_r is not None and _find(source_r, SEVERITY_BLOCKING):
        raw = 0.0
        basis += "；来源核验存在否决级问题，事实分归零"
    items.append(ScoreItem("fact", SCORE_LABELS["fact"], w, raw, basis,
                           evidence=[f.code for f in (fact_r.findings if fact_r else [])][:5]))

    # ---- 2) 信息价值与深度 (15) ----
    w = SCORE_WEIGHTS["value"]
    lim = cfg.limits_for(ctx.content_type)
    filler = (struct_r.data.get("filler_hits") if struct_r else None) or []
    topic = ctx.topic or {}
    signals = value_score(
        ctx.body, lim.body_min, w, filler_phrases=_FILLER,
        existing_filler_count=len(filler),
        has_heat=topic.get("hot_value") is not None or topic.get("rank") is not None)
    basis = (f"正文 {signals['raw_chars']} 字，去标点空白及重复句后"
             f" {signals['effective_chars']} 字（下限 {lim.body_min}），"
             f"重复字符 {signals['duplicate_chars']}，"
             f"套话扣分计数 {signals['filler_count_for_penalty']}；"
             "仅字面信息量代理，不证明阅读价值或盈利")
    items.append(ScoreItem("value", SCORE_LABELS["value"], w,
                           signals["score"], basis))

    # ---- 3) 原创性与重复度 (15) ----
    w = SCORE_WEIGHTS["originality"]
    orig_data = orig_r.data if orig_r is not None and isinstance(orig_r.data, dict) else {}
    worst = orig_data.get("worst_history_ratio")
    if (orig_r is None or orig_r.status in (CHECK_ERROR, "NOT_APPLICABLE")
            or type(worst) not in (int, float) or not 0 <= worst <= 1):
        raw = 0.0
        basis = "原创性检测缺失、异常或相似度无效，不计分"
    else:
        raw = w * max(0.0, 1.0 - worst / max(1e-6, cfg.similarity_fail))
        raw = _penalise(raw, orig_r, blocking=w, major=w * 0.3, minor=1)
        basis = f"与历史最高相似度 {worst:.2f}（硬线 {cfg.similarity_fail:.2f}）"
        if orig_r.status == CHECK_NEEDS_REVIEW:
            raw *= _status_factor(orig_r)
            basis += "；待复核，得分减半"
    items.append(ScoreItem("originality", SCORE_LABELS["originality"], w,
                           max(0.0, raw), basis))

    # ---- 4) 标题与正文一致性 (10) ----
    w = SCORE_WEIGHTS["title"]
    raw = _penalise(w, title_r, blocking=w, major=w * 0.3, minor=1)
    raw *= _status_factor(title_r)
    basis = ("标题无否决级问题" if title_r and not _find(title_r, SEVERITY_BLOCKING)
             else "标题存在否决级问题")
    items.append(ScoreItem("title", SCORE_LABELS["title"], w, max(0.0, raw), basis))

    # ---- 5) 结构和可读性 (10) ----
    w = SCORE_WEIGHTS["structure"]
    raw = _penalise(w, struct_r, blocking=w, major=w * 0.3, minor=0.5)
    raw *= _status_factor(struct_r)
    basis = f"{ctx.content_type} 结构清单检查"
    items.append(ScoreItem("structure", SCORE_LABELS["structure"], w,
                           max(0.0, raw), basis))

    # ---- 6) 合规及风险 (10) ----
    w = SCORE_WEIGHTS["compliance"]
    raw = _penalise(w, policy_r, blocking=w, major=w * 0.4, minor=0.5)
    raw *= _status_factor(policy_r)
    policy_data = (policy_r.data if policy_r else {}) or {}
    high_risk = bool(policy_data.get("high_risk"))
    if high_risk:
        raw = min(raw, w * 0.7)
    basis = ("命中高风险领域，合规分上限 70%" if high_risk
             else "未命中违规规则")
    items.append(ScoreItem("compliance", SCORE_LABELS["compliance"], w,
                           max(0.0, raw), basis,
                           evidence=[h.get("rule_id", "") for h in
                                     (policy_data.get("hits") or [])][:5]))

    # ---- 7) 素材质量和版权 (10) ----
    w = SCORE_WEIGHTS["media"]
    if not ctx.media_required and not ctx.assets:
        raw = w
        basis = f"{ctx.content_type} 不要求素材，按满分计"
    else:
        raw = _penalise(w, media_r, blocking=w, major=w * 0.5, minor=1)
        raw = _penalise(raw, license_r, blocking=w, major=w * 0.5, minor=1)
        raw *= min(_status_factor(media_r), _status_factor(license_r))
        basis = f"{len(ctx.assets)} 份素材，技术校验与授权链双查"
    items.append(ScoreItem("media", SCORE_LABELS["media"], w, max(0.0, raw), basis))

    # ---- 8) 体裁适配 (5) ----
    w = SCORE_WEIGHTS["genre"]
    raw = w
    notes = []
    if ctx.content_type == "video":
        subs = getattr(ctx.draft, "subtitles", []) or []
        shots = getattr(ctx.draft, "shots", []) or []
        if not subs:
            raw -= 1.5
            notes.append("缺字幕")
        if not shots:
            raw -= 1.5
            notes.append("缺镜头脚本")
    elif ctx.content_type == "micro_post":
        if not getattr(ctx.draft, "opening", ""):
            raw -= 2
            notes.append("缺开头句")
    else:
        if not getattr(ctx.draft, "subheadings", []):
            raw -= 1
            notes.append("缺小标题")
    if ctx.content_type and ctx.content_type not in ("article", "micro_post", "video"):
        raw = 0.0
        notes.append("未知体裁")
    if topic_r is not None and topic_r.status == CHECK_FAIL:
        raw = 0.0
        notes.append("选题审核未通过")
    items.append(ScoreItem("genre", SCORE_LABELS["genre"], w, max(0.0, raw),
                           "；".join(notes) or "体裁要素齐备"))

    return QualityScore(items=items)


def veto(score_obj: QualityScore, codes: Sequence[str]) -> QualityScore:
    """硬闸门失败时把总分置零（保留分项，便于追查）。"""
    score_obj.vetoed_by = list(codes)
    return score_obj


__all__ = ["score", "veto", "CHECKER"]
