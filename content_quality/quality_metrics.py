"""§16 自动化质量监控：每日质量日报。

指令点名了 15 项指标。这里有一条比"指标齐全"更重要的原则：

**算不出来的指标必须显示"算不出来"，不能显示 0。**
    "事实核验失败率 0%" 和 "没有审核记录，无从计算" 在报表上长得完全不同，
    但一个填 0 的实现会让它们看起来一模一样。运营看到 0% 会以为质量很好，
    实际上可能是那天根本没跑审核。所以每个指标都带 ``status``：
    ``VERIFIED``（有计划依据地算出来了）/ ``NO_DATA``（分母为 0）/ ``NOT_TRACKED``。

同样，指令要求的两条口径在这里被结构性地保证：
    生成成功 ≠ 审核通过（``generated_total`` 与 ``review_pass`` 是两个独立指标）；
    审核通过 ≠ 发布成功（``review_pass`` 与 ``published_count`` 是两个独立指标）。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional

METRIC_VERIFIED = "VERIFIED"
METRIC_NO_DATA = "NO_DATA"
METRIC_NOT_TRACKED = "NOT_TRACKED"


@dataclass
class Metric:
    """一项指标。**value 为 None 时必须写明为什么算不出来。**"""

    key: str
    label: str
    value: Optional[float] = None
    unit: str = ""
    status: str = METRIC_VERIFIED
    #: 分子/分母，便于复核（"85%" 到底是 85/100 还是 17/20）
    numerator: Optional[float] = None
    denominator: Optional[float] = None
    note: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "key": self.key,
            "label": self.label,
            "value": None if self.value is None else round(self.value, 4),
            "unit": self.unit,
            "status": self.status,
            "numerator": self.numerator,
            "denominator": self.denominator,
            "note": self.note,
        }

    def render(self) -> str:
        """渲染数值。**不含 note** —— 调用方的表格另有"说明"列，重复显示会很难读。"""
        if self.value is None:
            shown = "—"
        elif self.unit == "%":
            shown = f"{self.value * 100:.1f}%"
        elif self.unit == "分":
            shown = f"{self.value:.1f}"
        elif self.unit == "ms":
            shown = f"{self.value:.0f} ms"
        elif float(self.value).is_integer():
            shown = f"{int(self.value)}"
        else:
            shown = f"{self.value:.3f}"
        extra = ""
        # 只有比率/计数才值得附上分子分母；分数附上去反而噪音
        if self.denominator and self.unit in ("%", "篇", ""):
            extra = f"（{_num(self.numerator)}/{_num(self.denominator)}）"
        if self.status != METRIC_VERIFIED:
            extra += f"［{self.status}］"
        return f"{shown}{extra}"


def _num(v: Optional[float]) -> str:
    if v is None:
        return "—"
    return f"{v:.0f}" if float(v).is_integer() else f"{v:.2f}"


def _rate(num: int, den: int, *, empty_note: str) -> tuple:
    """算比率。分母为 0 时返回 (None, NO_DATA)，**绝不返回 0.0**。"""
    if den <= 0:
        return None, METRIC_NO_DATA
    return num / den, METRIC_VERIFIED


def _rate_metric(key: str, label: str, num: int, den: int, *,
                 empty_note: str, note: str = "", unit: str = "%") -> Metric:
    """构造一个比率指标：分母为 0 时把"为什么算不出来"写进 note。"""
    if den <= 0:
        return Metric(key, label, None, unit, METRIC_NO_DATA,
                      numerator=float(num), denominator=float(den),
                      note=empty_note)
    return Metric(key, label, num / den, unit, METRIC_VERIFIED,
                  numerator=float(num), denominator=float(den), note=note)


def _checker_status(record: Dict[str, Any], name: str) -> str:
    for c in record.get("checks") or []:
        if str(c.get("checker")) == name:
            return str(c.get("status") or "")
    return ""


def _checker_codes(record: Dict[str, Any], name: str) -> List[str]:
    for c in record.get("checks") or []:
        if str(c.get("checker")) == name:
            return [str(f.get("code") or "") for f in (c.get("findings") or [])]
    return []


@dataclass
class DailyQualityReport:
    day: str
    metrics: List[Metric] = field(default_factory=list)
    notes: List[str] = field(default_factory=list)

    def get(self, key: str) -> Optional[Metric]:
        for m in self.metrics:
            if m.key == key:
                return m
        return None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "day": self.day,
            "metric_count": len(self.metrics),
            "metrics": [m.to_dict() for m in self.metrics],
            "notes": list(self.notes),
        }

    def to_markdown(self) -> str:
        lines = [f"# 内容审核质量日报 {self.day}", ""]
        lines.append("| 指标 | 数值 | 状态 | 说明 |")
        lines.append("| --- | --- | --- | --- |")
        for m in self.metrics:
            if m.value is None:
                shown = "—"
            elif m.unit == "%":
                shown = f"{m.value * 100:.1f}%"
            elif m.unit == "分":
                shown = f"{m.value:.1f}"
            elif m.unit == "ms":
                shown = f"{m.value:.0f} ms"
            else:
                shown = _num(m.value)
            lines.append(f"| {m.label} | {shown} | {m.status} | {m.note} |")
        if self.notes:
            lines.append("")
            lines.append("## 口径说明")
            for n in self.notes:
                lines.append(f"- {n}")
        return "\n".join(lines) + "\n"


def build_daily_report(
    records: Iterable[Dict[str, Any]],
    *,
    day: str,
    total_contents: Optional[int] = None,
    published_count: Optional[int] = None,
) -> DailyQualityReport:
    """把当天的审核记录汇总成 15 项指标。

    ``records`` 是 ``data/review/**/v*.json`` 读出来的字典列表。
    ``total_contents`` / ``published_count`` 由调用方从任务库与发布台账取；
    取不到就传 ``None``，报表会如实显示"未统计"。
    """
    rows = [r for r in records if isinstance(r, dict)]
    # 同一条内容的同一次审核只算一次：优先按 (content_id, version, sha) 去重
    seen = set()
    uniq: List[Dict[str, Any]] = []
    for r in rows:
        key = (r.get("content_id"), r.get("version"), r.get("content_sha256"))
        if key in seen:
            continue
        seen.add(key)
        uniq.append(r)

    n = len(uniq)
    decisions = [str(r.get("final_decision") or "") for r in uniq]
    passed = decisions.count("PASS")
    rejected = decisions.count("REJECT")
    needs_human = decisions.count("NEEDS_HUMAN")
    blocked = decisions.count("BLOCKED")
    revised = decisions.count("REVISE")

    rep = DailyQualityReport(day=day)

    # 1 内容生成总数 —— 来自任务库，不在审核记录里
    if total_contents is None:
        rep.metrics.append(Metric(
            "generated_total", "内容生成总数", None, "篇", METRIC_NOT_TRACKED,
            note="需由任务库提供；审核记录里没有生成事件"))
    else:
        rep.metrics.append(Metric(
            "generated_total", "内容生成总数", float(total_contents), "篇",
            numerator=float(total_contents)))

    # 2~4 审核去向
    for key, label, cnt in (
            ("review_pass", "审核通过数量", passed),
            ("review_reject", "审核拒绝数量", rejected),
            ("review_needs_human", "人工复核数量", needs_human + blocked)):
        if n == 0:
            rep.metrics.append(Metric(key, label, None, "篇", METRIC_NO_DATA,
                                      numerator=0.0, denominator=0.0,
                                      note="当天没有任何审核记录"))
        else:
            rep.metrics.append(Metric(key, label, float(cnt), "篇",
                                      numerator=float(cnt), denominator=float(n)))

    if revised:
        rep.notes.append(f"另有 {revised} 条记录停在 REVISE（修改中/待复审）。")
    if generated_and_passed_are_independent(rep, total_contents):
        rep.notes.append(
            "生成成功与审核通过是两个独立指标：生成数来自任务库，通过数来自审核记录，"
            "两者之差不是'失败'，而是'还没审'或'被拦'。")

    # 5 事实核验失败率
    fact_total = fact_bad = 0
    for r in uniq:
        for claim in r.get("fact_check_results") or []:
            fact_total += 1
            if str(claim.get("verification_status")) in (
                    "UNVERIFIED", "CONTRADICTED", "OUTDATED"):
                fact_bad += 1
    rep.metrics.append(_rate_metric(
        "fact_fail_rate", "事实核验失败率", fact_bad, fact_total,
        empty_note="当天没有任何断言级核验结果",
        note="分母是断言（claim）数，不是内容条数"))

    # 6 原创性风险率 —— 以 originality_checker 未通过为准
    orig_total = sum(1 for r in uniq if _checker_status(r, "originality_checker"))
    orig_bad = sum(1 for r in uniq
                   if _checker_status(r, "originality_checker") in ("FAIL", "NEEDS_REVIEW"))
    rep.metrics.append(_rate_metric(
        "originality_risk_rate", "原创性风险率", orig_bad, orig_total,
        empty_note="当天没有原创性检查结果"))

    # 7 标题不合格率
    tt = sum(1 for r in uniq if _checker_status(r, "title_checker"))
    tb = sum(1 for r in uniq if _checker_status(r, "title_checker") == "FAIL")
    rep.metrics.append(_rate_metric(
        "title_fail_rate", "标题不合格率", tb, tt,
        empty_note="当天没有标题检查结果"))

    # 8 版权阻塞率
    lt = sum(1 for r in uniq if _checker_status(r, "license_checker"))
    lb = sum(1 for r in uniq if _checker_status(r, "license_checker") == "FAIL")
    rep.metrics.append(_rate_metric(
        "copyright_block_rate", "版权阻塞率", lb, lt,
        empty_note="当天没有版权检查结果",
        note="分母是做过版权检查的内容数；NOT_APPLICABLE 不计入"))

    # 9 自动修改成功率 —— 发生过修改且最终通过
    rev_rows = [r for r in uniq if int(r.get("revision_round") or 0) > 0
                or _has_revision(r)]
    rev_ok = sum(1 for r in rev_rows if str(r.get("final_decision")) == "PASS")
    rep.metrics.append(_rate_metric(
        "auto_revision_success_rate", "自动修改成功率", rev_ok, len(rev_rows),
        empty_note="当天没有发生自动修改"))

    # 10 第二模型分歧率
    sr_total = sum(1 for r in uniq
                   if (r.get("reviewer_results") or {}).get("required"))
    sr_conflict = 0
    for r in uniq:
        codes = _checker_codes(r, "independent_reviewer")
        if "SECOND_REVIEW_CONFLICT" in codes:
            sr_conflict += 1
    if sr_total == 0:
        rep.metrics.append(Metric(
            "second_review_conflict_rate", "第二模型分歧率", None, "%", METRIC_NO_DATA,
            numerator=0.0, denominator=0.0,
            note="当天没有内容被要求独立复审（second_review_policy 未触发）"))
    else:
        rep.metrics.append(Metric(
            "second_review_conflict_rate", "第二模型分歧率",
            sr_conflict / sr_total, "%", METRIC_VERIFIED,
            numerator=float(sr_conflict), denominator=float(sr_total)))

    # 11 平均质量分
    scores = [float((r.get("quality_score") or {}).get("total") or 0.0) for r in uniq]
    if uniq:
        rep.metrics.append(Metric("avg_quality_score", "平均质量分",
                                  sum(scores) / len(scores), "分", METRIC_VERIFIED,
                                  numerator=sum(scores), denominator=float(len(scores)),
                                  note="含被硬闸门置零的内容；0 分不代表算错"))
    else:
        rep.metrics.append(Metric("avg_quality_score", "平均质量分", None, "分",
                                  METRIC_NO_DATA, note="当天没有任何审核记录"))

    # 12 每种体裁质量分
    by_genre: Dict[str, List[float]] = {}
    for r, s in zip(uniq, scores):
        by_genre.setdefault(str(r.get("content_type") or "unknown"), []).append(s)
    if by_genre:
        detail = "；".join(f"{g} {sum(v) / len(v):.1f}（{len(v)} 条）"
                          for g, v in sorted(by_genre.items()))
        rep.metrics.append(Metric("avg_score_by_genre", "分体裁质量分", None, "",
                                  METRIC_VERIFIED, note=detail))
    else:
        rep.metrics.append(Metric("avg_score_by_genre", "分体裁质量分", None, "",
                                  METRIC_NO_DATA, note="当天没有任何审核记录"))

    # 13 审核平均耗时
    elapsed = [int(r.get("elapsed_ms") or 0) for r in uniq if int(r.get("elapsed_ms") or 0) > 0]
    if elapsed:
        rep.metrics.append(Metric("avg_review_ms", "审核平均耗时",
                                  sum(elapsed) / len(elapsed), "ms", METRIC_VERIFIED,
                                  numerator=float(sum(elapsed)),
                                  denominator=float(len(elapsed)),
                                  note="只统计带耗时字段的记录；"
                                       "计时范围是检查链本身，不含读写数据库与文件"))
    else:
        rep.metrics.append(Metric(
            "avg_review_ms", "审核平均耗时", None, "ms", METRIC_NOT_TRACKED,
            note="这些记录产生于 elapsed_ms 字段引入之前，无耗时数据"))

    # 14 单条内容审核成本（模型调用次数）
    calls = [len(r.get("model_calls") or []) for r in uniq]
    real = sum(1 for r in uniq for c in (r.get("model_calls") or [])
               if not c.get("simulated"))
    if uniq:
        rep.metrics.append(Metric(
            "cost_per_content", "单条内容审核成本（模型调用次数）",
            sum(calls) / len(calls), "次", METRIC_VERIFIED,
            numerator=float(sum(calls)), denominator=float(len(uniq)),
            note=f"其中真实（非模拟）调用 {real} 次；本地规则改写计为 0 成本"))
    else:
        rep.metrics.append(Metric("cost_per_content", "单条内容审核成本（模型调用次数）",
                                  None, "次", METRIC_NO_DATA,
                                  note="当天没有任何审核记录"))

    # 15 真实发布数量
    if published_count is None:
        rep.metrics.append(Metric(
            "published_count", "真实发布数量", None, "篇", METRIC_NOT_TRACKED,
            note="需由发布台账（publish_ledger）提供；审核通过不等于发布成功"))
    else:
        rep.metrics.append(Metric("published_count", "真实发布数量",
                                  float(published_count), "篇",
                                  numerator=float(published_count),
                                  note="来自 publish_ledger，与审核结论相互独立"))

    rep.notes.append(
        "口径：所有比率的分母都是'当天有该类检查结果的记录数'，"
        "分母为 0 时显示 NO_DATA 而不是 0%。")
    return rep


def _has_revision(record: Dict[str, Any]) -> bool:
    """记录里是否有"改过"的痕迹。

    修改后的记录自身不带 revision 字段（它是新版），所以额外看版本号是否 >1。
    """
    try:
        return int(record.get("version") or 1) > 1
    except (TypeError, ValueError):
        return False


def generated_and_passed_are_independent(rep: DailyQualityReport,
                                         total_contents: Optional[int]) -> bool:
    gen = rep.get("generated_total")
    if total_contents is None or gen is None:
        return False
    pas = rep.get("review_pass")
    return bool(pas and pas.value is not None
                and int(pas.value or 0) != int(total_contents))


__all__ = [
    "Metric", "DailyQualityReport", "build_daily_report",
    "METRIC_VERIFIED", "METRIC_NO_DATA", "METRIC_NOT_TRACKED",
]
