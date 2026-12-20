"""V4.0 Phase 1 —— 热点批量筛选排序（Hot Selector）。

定位：与 ``topic_gate`` 互补，职责不同。

* ``topic_gate`` 是**单条硬审核**：判断"这一条能不能做"，产出 PASS / FAIL / NEEDS_REVIEW。
* ``hot_selector`` 是**批量软排序**：从一堆 COLLECTED 候选里，按多个维度算出优先级分，
  挑出"最值得做的 Top N"，产出排序列表。它**不改任务状态、不写数据库**，
  状态流转（COLLECTED → SELECTED）由调用方显式执行。

评分只依赖**采集器原始字段**（热度 / 排名 / 采集时间 / 来源），
**绝不使用模型生成的分数或摘要**判断新闻真假或价值——这与 §三.2 的要求一致：
"不能只按照 AI 自己给出的分数决定新闻真假"。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone as dt_timezone
from typing import Any, Dict, List, Optional, Sequence

from .models import (
    CHECK_FAIL,
    SEVERITY_BLOCKING,
    CheckResult,
    Finding,
    ReviewContext,
)
from . import public_event_checker, topic_gate, topic_qualification
from .ruleset import CATEGORY_LABELS, default_ruleset
from .score_inputs import valid_heat, valid_rank, heat_score, freshness_score
from .source_registry import independent_source_count
from .topic_gate import (
    TRUSTED_ADAPTERS,
    TopicEvidence,
    extract_evidence,
    normalize_adapter_key,
)


# ------------------------------------------------------------------ 权重
# 对齐 V4.0 §三.2 的筛选维度，权重可调（不写死成"唯一真理"）。
RANKING_POLICY_VERSION = "v2-012"

DEFAULT_WEIGHTS: Dict[str, float] = {
    "heat": 0.40,          # 热度与传播趋势
    "freshness": 0.20,     # 新闻时效性
    "multi_source": 0.15,  # 去重补充来源（非事实核验）
    "news_value": 0.15,    # 新闻价值（排名 + 有无热度指标）
    "content_fit": 0.10,   # 体裁适配（是否适合文章/视频）
}


@dataclass
class ScoredCandidate:
    """一条候选的评分结果。"""

    task_id: str
    title: str
    source: str
    score: float
    rank: Optional[int] = None
    hot_value: Optional[float] = None
    breakdown: Dict[str, float] = field(default_factory=dict)
    reasons: List[str] = field(default_factory=list)
    evidence: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "task_id": self.task_id,
            "title": self.title,
            "source": self.source,
            "score": round(self.score, 2),
            "rank": self.rank,
            "hot_value": self.hot_value,
            "breakdown": {k: round(v, 3) for k, v in self.breakdown.items()},
            "reasons": self.reasons,
        }


def _heat_score(ev: TopicEvidence, *, hot_max: Optional[float] = None) -> tuple[float, List[str]]:
    """Soft score from valid heat or positive integer rank; never an approval."""
    return heat_score(ev.hot_value, ev.rank, hot_max)


def _freshness_score(ev: TopicEvidence, now: datetime,
                     stale_days: int) -> tuple[float, List[str]]:
    """Soft freshness score; malformed or future timestamps earn no bonus."""
    return freshness_score(getattr(ev, "published_at", ""), ev.collected_at, now, stale_days)


def _multi_source_score(topic: Dict[str, Any]) -> tuple[float, List[str]]:
    """Reuse the topic gate's deduplicated count; this is not fact verification."""
    corr = topic.get("merged_sources") or topic.get("corroborating_sources") or []
    n, notes = independent_source_count(corr)
    reasons = [f"去重后 {n} 个补充来源条目（不等于事实核验）"]
    if notes:
        reasons.append("来源计数留痕：" + "，".join(sorted({item["reason"] for item in notes})))
    return (1.0 if n >= 2 else 0.5 if n == 1 else 0.2), reasons


def _news_value_score(ev: TopicEvidence, topic: Dict[str, Any]) -> tuple[float, List[str]]:
    """新闻价值：有热度指标即给基础分，可信来源再加成。

    V4.1.2 / F-03：可信来源改用 **adapter_key**（稳定适配器类型）判断，
    不再用 ``source_platform``（可改名的实例名）。
    权重与分档完全不变（0.7 基础 + 0.3 可信源）。这只影响排序得分，
    **不参与任何安全判定**——放不放行永远由 ``topic_gate`` 决定。
    """
    s = 0.0
    reasons: List[str] = []
    if valid_heat(ev.hot_value) is not None or valid_rank(ev.rank) is not None:
        s += 0.7
        reasons.append("有热度/排名指标")
    trust_key = normalize_adapter_key(ev.adapter_key)
    if trust_key in TRUSTED_ADAPTERS:
        s += 0.3
        reasons.append(f"可信采集源({trust_key})")
    return min(1.0, s), reasons


def _content_fit_score(topic: Dict[str, Any]) -> tuple[float, List[str]]:
    """体裁适配：标题长度 / 有无图片，粗略判断适合文章还是视频。

    这里只做轻量启发式，不调用模型，也不声称"一定能做成"。真正的
    体裁可行性由后续 topic_gate + 素材检查决定。
    """
    title = str(topic.get("title") or "").strip()
    extra = topic.get("extra") or {}
    s = 0.5
    reasons: List[str] = []
    if 8 <= len(title) <= 30:
        s += 0.25
        reasons.append("标题长度适中")
    if extra.get("image") or extra.get("word_cover"):
        s += 0.25
        reasons.append("有配图素材")
    return min(1.0, s), reasons



def _ctx_now_str(now: Optional[datetime]) -> str:
    """把已解析的判定时钟写入 ReviewContext.now（ISO 串）。

    空则保持空串（由下游按「未注入 → 系统时间」处理）。不得把无法
    还原的值写成看似合法的时钟。
    """
    if now is None:
        return ""
    if hasattr(now, "isoformat"):
        return now.isoformat()
    return str(now)


def score_candidate(topic: Dict[str, Any], *,
                    now: Optional[datetime] = None,
                    stale_days: int = 7,
                    weights: Optional[Dict[str, float]] = None,
                    hot_max: Optional[float] = None) -> ScoredCandidate:
    """对单条候选打分，返回 ``ScoredCandidate``。

    ``topic`` 需包含采集器原始字段：title / source / source_url / hot_value /
    rank / collected_at / trend_id / extra。证据抽取走 ``topic_gate.extract_evidence``，
    保证只信原始字段。``hot_max`` 是批次最大热度，用于相对归一化。
    """
    w = weights or DEFAULT_WEIGHTS
    now = now or datetime.now(dt_timezone(timedelta(hours=8)))

    # ReviewContext 需要 content_id/content_type/version/draft 四个必填字段，
    # 但 topic_gate.extract_evidence 只用 ctx.topic，其余字段对它无影响。
    # 这里构造一个最小占位，只喂 topic，保证证据抽取仍走原始采集字段。
    ctx = ReviewContext(
        content_id=str(topic.get("task_id") or topic.get("trend_id") or "unknown"),
        content_type="micro_post",
        version=0,
        draft=None,
        topic=topic,
        now=_ctx_now_str(now),
    )
    ev = extract_evidence(ctx)

    heat, r1 = _heat_score(ev, hot_max=hot_max)
    fresh, r2 = _freshness_score(ev, now, stale_days)
    multi, r3 = _multi_source_score(topic)
    value, r4 = _news_value_score(ev, topic)
    fit, r5 = _content_fit_score(topic)

    breakdown = {
        "heat": heat * w.get("heat", 0.40),
        "freshness": fresh * w.get("freshness", 0.20),
        "multi_source": multi * w.get("multi_source", 0.15),
        "news_value": value * w.get("news_value", 0.15),
        "content_fit": fit * w.get("content_fit", 0.10),
    }
    score = sum(breakdown.values())

    hot_value = valid_heat(ev.hot_value)
    rank = valid_rank(ev.rank)

    return ScoredCandidate(
        task_id=str(topic.get("task_id") or topic.get("trend_id") or ""),
        title=str(topic.get("title") or ""),
        source=str(topic.get("source") or ""),
        score=score,
        rank=rank,
        hot_value=hot_value,
        breakdown=breakdown,
        reasons=[x for x in (r1 + r2 + r3 + r4 + r5) if x],
        evidence=ev.to_dict(),
    )


def rank_candidates(topics: Sequence[Dict[str, Any]], *,
                    now: Optional[datetime] = None,
                    stale_days: int = 7,
                    weights: Optional[Dict[str, float]] = None,
                    top_n: Optional[int] = None) -> List[ScoredCandidate]:
    """对一批候选打分并按分数降序排序。

    返回排序后的 ``ScoredCandidate`` 列表；``top_n`` 非空时截取前 N 条。
    本函数**纯计算**，不修改任何任务状态、不写数据库。

    热度采用**批次相对归一化**：先算出这批候选的 hot_value 最大值，
    再对每条做相对打分，避免绝对数值差异导致区分度丧失。
    """
    # 批次最大 hot_value（只统计 >0 的有效热度）
    hot_max: Optional[float] = None
    for t in topics:
        fv = valid_heat(t.get("hot_value"))
        if fv is not None and fv > 0 and (hot_max is None or fv > hot_max):
            hot_max = fv

    scored = [score_candidate(t, now=now, stale_days=stale_days, weights=weights,
                              hot_max=hot_max) for t in topics]
    scored.sort(key=lambda c: c.score, reverse=True)
    if top_n is not None and top_n > 0:
        scored = scored[:top_n]
    return scored


#: 选题阶段由资质判定直接淘汰的类别（见 screen_topic 第 1.6 道）。
_SELECTION_BLOCKED_QUAL = frozenset({
    topic_qualification.CAT_HEALTH,
    topic_qualification.CAT_ECONOMY,
    topic_qualification.CAT_FINANCE,
})


def screen_topic(topic: Dict[str, Any], *,
                 now: Optional[datetime] = None,
                 stale_days: int = 7) -> tuple[bool, CheckResult]:
    """选题**硬审核**（V4.0 第 1 关卡：选题进入生成前）。

    三道闸，**相互独立、都必须执行**：

    1. 政策合规高风险筛查 —— ``ruleset.high_risk_hits``（政治/金融/医疗/法律/突发）。
    1.5 公共事件与人员指控核实 —— ``public_event_checker.assess_topic``
        （V4.1.2 / F-04：涉及具体人员的违法违纪指控必须有权威官方依据）。
    2. ``topic_gate.check`` —— 选题 10 项（真实存在/时间/来源/标题党/重复等）。

    关键约束：
    * 政策筛查**不得**因 topic_gate 提前返回而被跳过（V4.1.1 修复）。
    * 即使来源不可信（topic_gate 判 NEEDS_REVIEW），也必须记录内容类别与风险判断。
    * 任何一道不通过 → 淘汰（fail-closed）。返回 ``(是否放行, 审核结果)``。
    """
    now = now or datetime.now(dt_timezone(timedelta(hours=8)))
    ctx = ReviewContext(
        content_id=str(topic.get("task_id") or topic.get("trend_id") or "unknown"),
        content_type="micro_post",
        version=0,
        draft=None,
        topic=topic,
        now=_ctx_now_str(now),
    )

    # ---- 第 1 道闸：政策合规高风险筛查（独立、优先执行，不被 topic_gate 短路）----
    title = str(topic.get("title") or "")
    hr = default_ruleset().high_risk_hits(title)
    hr_findings: List[Finding] = []
    if hr:
        hr_findings = [
            Finding(
                code="TOPIC_HIGH_RISK",
                message=f"选题命中高风险领域「"
                        f"{CATEGORY_LABELS.get(h.rule.category, h.rule.category)}」："
                        f"{h.rule.title}（关键词「{h.keyword}」）",
                severity=SEVERITY_BLOCKING, location="topic.title",
                evidence=h.sentence[:120],
                suggestion="放弃该选题，禁止进入生成",
                basis=f"规则 {h.rule.rule_id}@{h.rule.version}（{h.rule.source}）；"
                      "V4.0：不确定即淘汰",
                checker="policy_screen") for h in hr
        ]

    # ---- 第 1.5 道闸：公共事件/人员指控核实（独立执行，同样不被短路）----
    pe_findings: List[Finding] = public_event_checker.assess_topic(topic)

    # ---- 第 1.6 道闸：选题资质（只看标题和采集原文，不采信模型标签）----
    # 健康/经济/财经类在选题阶段即淘汰，不等到放行闸门。
    # 时政类：选题阶段已由第 1 道（规则库 POLITICS）与第 1.5 道（公共事件须有
    # 官方依据）处理，此处只留痕；资质判定的 politics 结论仍由放行闸门失败关闭。
    # 类别无法判定（unknown）此处只留痕不淘汰：真实发布路径由放行闸门失败关闭。
    qual_findings: List[Finding] = []
    try:
        qv = topic_qualification.classify_collected(topic)
        qual_meta: Dict[str, Any] = qv.to_dict()
        if qv.category in _SELECTION_BLOCKED_QUAL:
            qual_findings.append(Finding(
                code=qv.code or topic_qualification.TOPIC_QUAL_UNPARSABLE,
                message=f"选题资质不符：{qv.reason}",
                severity=SEVERITY_BLOCKING, location="topic.title",
                evidence=(qv.text_sample or title)[:120],
                suggestion="放弃该选题，禁止进入生成",
                basis="选题资质闸门（不申请新闻许可）：仅依据标题与采集原文判定",
                checker="topic_qualification"))
    except Exception as exc:  # noqa: BLE001 - 判定不可用即淘汰（失败关闭）
        qual_meta = {"category": topic_qualification.CAT_UNKNOWN,
                     "eligible_for_real_publish": False,
                     "code": topic_qualification.TOPIC_QUAL_UNPARSABLE,
                     "reason": f"选题资质判定不可用，失败关闭：{exc}", "hits": []}
        qual_findings.append(Finding(
            code=topic_qualification.TOPIC_QUAL_UNPARSABLE,
            message=qual_meta["reason"], severity=SEVERITY_BLOCKING,
            location="topic.title", evidence=title[:120],
            suggestion="放弃该选题，禁止进入生成",
            basis="选题资质闸门不可用即失败关闭", checker="topic_qualification"))

    # ---- 第 2 道闸：topic_gate 选题 10 项硬审核 ----
    res = topic_gate.check(ctx, now=now)

    # ---- 合并：任一道命中高风险/无法核实，都必须淘汰并留痕 ----
    # 不能因为来源不可信就让政治/金融/医疗等高风险内容被"来源问题"名义掩盖；
    # 也不能因为政策没命中就放过未核实的公共事件指控。三条闸的结论必须同时记录。
    gate_findings = hr_findings + pe_findings + qual_findings
    if gate_findings:
        covered = {f.code for f in gate_findings}
        combined = gate_findings + [f for f in res.findings if f.code not in covered]
        return False, CheckResult(
            checker="policy_screen",
            status=CHECK_FAIL,
            findings=combined,
            data={
                **res.data,
                "high_risk": bool(hr),
                "high_risk_categories": sorted({h.rule.category for h in hr}),
                "public_event_blocked": bool(pe_findings),
                "public_event_codes": [f.code for f in pe_findings],
                "topic_qualification": qual_meta,
                "topic_qualification_blocked": bool(qual_findings),
                "source_status": res.status,
            },
        )

    # ---- 三条闸都不命中 → 只看 topic_gate 结果 ----
    try:
        if isinstance(res.data, dict):
            res.data["topic_qualification"] = qual_meta
            res.data["topic_qualification_blocked"] = False
    except Exception:  # noqa: BLE001 - 只是留痕，不影响判定
        pass
    return res.passed, res


def screen_and_rank(topics: Sequence[Dict[str, Any]], *,
                    now: Optional[datetime] = None,
                    stale_days: int = 7,
                    weights: Optional[Dict[str, float]] = None,
                    top_n: Optional[int] = None) -> tuple[List[ScoredCandidate],
                                                          List[Dict[str, Any]]]:
    """选题进入前关卡：**先硬审核，再软排序**。

    返回 ``(通过的排序候选, 被淘汰的候选及原因)``。被淘汰的候选带
    ``reason``（checker 状态）与 ``findings``（具体拦截项），供报告统计
    "自动淘汰原因"。
    """
    now = now or datetime.now(dt_timezone(timedelta(hours=8)))
    passed_topics: List[Dict[str, Any]] = []
    blocked: List[Dict[str, Any]] = []
    for t in topics:
        ok, res = screen_topic(t, now=now, stale_days=stale_days)
        if ok:
            passed_topics.append(t)
        else:
            blocked.append({
                "task_id": str(t.get("task_id") or t.get("trend_id") or ""),
                "title": str(t.get("title") or ""),
                "status": res.status,
                "findings": [f.code for f in res.findings],
            })
    ranked = rank_candidates(passed_topics, now=now, stale_days=stale_days,
                             weights=weights, top_n=top_n)
    return ranked, blocked


__all__ = [
    "DEFAULT_WEIGHTS",
    "ScoredCandidate",
    "score_candidate",
    "rank_candidates",
    "screen_topic",
    "screen_and_rank",
]
