"""§五 语义反转检测：字符覆盖率之外的那一层。

为什么必须有这个模块
--------------------
覆盖率能回答"这段字符在不在页面里"，回答不了"意思反了没有"。
真实反例（V3.3 的 20 条核验里出现过）：

| 标题（主张） | 页面原文 | 覆盖率 | 覆盖率给出的结论 | 事实 |
|---|---|---|---|---|
| XX 夺冠 | XX 冲冠失败，止步四强 | 高（"冠军"以外的实体全中） | `SUPPORTED` | **反了** |
| XX 将出台新规 | XX 已正式实施 | 高（实体全中） | `SUPPORTED` | **时态反了** |
| 销量增长三成 | 销量下滑，同比减少 | 高（数字都对得上另一处） | `SUPPORTED` | **方向反了** |
| 官方确认… | 网传…，官方尚未回应 | 高 | `SUPPORTED` | **确定性反了** |

这类错误对发布是致命的：读者看到的不是"略有不准确"，而是**与事实相反**。
所以本模块**不取代**覆盖率，而是作为一道独立的、必须同时通过的检查。

六类反转（对应 §五 原文）
--------------------------
``CHAMPION``   夺冠 / 未夺冠
``AWARD``      获奖 / 未获奖
``TIMING``     已发生 / 计划发生
``CERTAINTY``  已确认 / 传闻
``DIRECTION``  增长 / 下降
``TENSE``      过去事实 / 当前状态

判定三态（每条主张 × 每个命中类别）
-----------------------------------
``REVERSAL``    主张写了正极，证据写了负极（或反之）→ **CONTRADICTED，必须阻断**
``AMBIGUOUS``   证据里正负极都出现 → 无法判定谁对 → **转人工**
``UNSUPPORTED`` 主张写了**强断言词**，证据里这一类**一个词都没有** → 无可靠来源
``SUPPORTED``   主张与证据极性一致

诚实边界（写在这里，也要写进报告）
----------------------------------
1. **这是词表级检测，不是语义理解。** 它抓的是"极性词共现"，不理解句子结构。
   因此：同义改写（"捧杯" vs "夺冠"）需要词表覆盖；反讽、双重否定、
   从句嵌套（"虽然未夺冠，但…"）会漏判。**漏判是已知的，不假装没有。**
2. 只有**强断言词**（``STRONG``）才触发 ``UNSUPPORTED``。像"已""将"这种
   高频虚词不触发，否则正常叙述会被大面积误报。
3. ``UNSUPPORTED`` 的正确含义是"在**已抓到的证据文本**里找不到该主张的依据"，
   不等于"该主张为假"。§五 要求的正是这种保守表述：无可靠来源时标 UNSUPPORTED，
   **不得自动生成确定性事实**，而不是反过来判定它错。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence, Tuple

#: 判定结果
VERDICT_REVERSAL = "REVERSAL"
VERDICT_AMBIGUOUS = "AMBIGUOUS"
VERDICT_UNSUPPORTED = "UNSUPPORTED"
VERDICT_SUPPORTED = "SUPPORTED"
VERDICT_NONE = "NONE"

#: 六类反转。``pos`` / ``neg`` 是极性词表；``strong`` 是"强断言词"子集，
#: 只有它出现在主张里、且证据里同类词一个都没有时，才判 UNSUPPORTED。
TABLE: Dict[str, Dict[str, object]] = {
    "CHAMPION": {
        "label": "夺冠 / 未夺冠",
        "pos": ("夺冠", "获得冠军", "拿下冠军", "捧起奖杯", "捧杯", "折桂", "登顶",
                "金牌", "冠军", "夺冠热门", "问鼎"),
        # 注意：不含"落后""冲冠"——它们本身不表示"未夺冠"，混进来会造成误报
        "neg": ("未夺冠", "无缘冠军", "冲冠失败", "获得亚军", "亚军", "摘银",
                "银牌", "季军", "铜牌", "失利", "落败", "被淘汰", "止步",
                "输给", "负于", "屈居", "卫冕失败", "出局"),
        "strong": ("夺冠", "获得冠军", "拿下冠军", "未夺冠", "无缘冠军",
                   "止步", "被淘汰", "落败", "屈居"),
    },
    "AWARD": {
        "label": "获奖 / 未获奖",
        "pos": ("获奖", "荣获", "摘得", "获评", "入选", "中标", "获得奖项",
                "获得表彰", "拔得头筹"),
        "neg": ("未获奖", "落选", "未能入选", "被取消资格", "无缘奖项",
                "被撤销", "被除名", "不予认定"),
        "strong": ("荣获", "获奖", "落选", "未获奖", "被撤销", "被取消资格"),
    },
    "TIMING": {
        "label": "已发生 / 计划发生",
        "pos": ("已正式实施", "已经实施", "已生效", "已落地", "已举行",
                "已发布", "已启动", "已于今日", "正式实施"),
        "neg": ("将于", "计划于", "拟于", "预计", "有望", "即将", "筹备",
                "尚未", "暂未", "待定", "拟出台", "征求意见", "草案",
                "计划", "将出台"),
        "strong": ("将于", "计划于", "拟于", "即将", "尚未", "已正式实施",
                   "已生效", "已举行"),
    },
    "CERTAINTY": {
        "label": "已确认 / 传闻",
        "pos": ("确认", "证实", "官宣", "正式宣布", "公告", "通报", "已确认"),
        "neg": ("传闻", "网传", "疑似", "据说", "消息称", "未经证实",
                "尚未证实", "爆料", "尚待核实", "疑似"),
        "strong": ("确认", "证实", "官宣", "传闻", "网传", "疑似", "未经证实"),
    },
    "DIRECTION": {
        "label": "增长 / 下降",
        "pos": ("增长", "上升", "上涨", "扩大", "提升", "增加", "走高",
                "攀升", "回暖", "反弹"),
        "neg": ("下降", "下跌", "下滑", "缩小", "减少", "回落", "萎缩",
                "走低", "承压", "恶化"),
        "strong": ("增长", "上涨", "下跌", "下降", "下滑", "减少", "回落"),
    },
    "TENSE": {
        "label": "过去事实 / 当前状态",
        "pos": ("去年", "此前", "历史上", "当年", "上一赛季", "曾于"),
        "neg": ("目前", "当前", "如今", "正在", "截至目前", "眼下"),
        "strong": ("去年", "此前", "截至目前"),
    },
}

GROUP_ORDER: Tuple[str, ...] = ("CHAMPION", "AWARD", "TIMING", "CERTAINTY",
                                "DIRECTION", "TENSE")


@dataclass
class ReversalHit:
    """一条主张在某一个类别上的检测结果。"""

    group: str
    label: str
    verdict: str
    claim_polarity: str = ""          # pos / neg / ""
    claim_marker: str = ""
    evidence_polarity: str = ""       # pos / neg / both / none
    evidence_marker: str = ""
    reason: str = ""

    def to_dict(self) -> Dict[str, object]:
        return {
            "group": self.group, "label": self.label, "verdict": self.verdict,
            "claim_polarity": self.claim_polarity,
            "claim_marker": self.claim_marker,
            "evidence_polarity": self.evidence_polarity,
            "evidence_marker": self.evidence_marker,
            "reason": self.reason,
        }


def _first(text: str, markers: Sequence[str]) -> str:
    """按词表顺序返回第一个命中词；未命中返回空串。

    按词表顺序而不是按文本位置，是为了让"夺冠"优先于"冠军"这类
    包含关系稳定下来——否则同一句话可能因为位置不同给出不同 marker，
    报告里就无法解释了。
    """
    for m in markers:
        if m in text:
            return m
    return ""


#: 否定前缀。中文里"未能入选""尚未生效""不会增长"是靠前缀否定的，
#: 单纯子串匹配会把"未能入选"同时算成"入选"（正向），于是正负极都命中 → AMBIGUOUS。
#: 这是实测踩到的真缺陷：AWARD 类的反向样本因此被判成"极性不明"而不是"反转"。
_NEG_PREFIX = "未没不非无别莫"
#: 允许跨一字判断（"未能入选"的"未能"、"并不认为"的"并不"）
_NEG_FILLERS = "能会可曾要想"


def _negated(text: str, idx: int) -> bool:
    """``markers`` 在 ``idx`` 处的命中是否被前面的否定词修饰。

    注意 ``idx == 0`` 时必须**直接返回 False**：早期版本写
    ``prev = text[idx-1] if idx > 0 else ""`` 再判 ``prev not in _NEG_PREFIX``，
    而 ``"" in "未没不非"`` 在 Python 里是真——于是**句首的词全被判成被否定**，
    "网传…" 这种开头的证据直接查不到任何负极词。这是一个真的踩到的 bug。
    """
    if idx == 0:
        return False
    if text[idx - 1] in _NEG_PREFIX:
        return True
    return (idx >= 2 and text[idx - 2] in _NEG_PREFIX
            and text[idx - 1] in _NEG_FILLERS)


def _all_hits(text: str, markers: Sequence[str]) -> List[str]:
    """返回**未被否定前缀修饰**的命中词。"""
    out: List[str] = []
    for m in markers:
        start = 0
        while True:
            idx = text.find(m, start)
            if idx < 0:
                break
            if not _negated(text, idx):
                out.append(m)
                break
            start = idx + len(m)
    return out


#: 上下文型极性（词表覆盖不到的固定说法）。
#: 真实数据里第一条就命中了：热榜标题「郑钦文冲中网首冠」——"冲…冠"表示**尚未夺冠**，
#: 而事实来源写的是"首夺中网冠军"。词表里既没有"冲冠"（原文是"冲中网首冠"，中间隔字），
#: 也没法把"首冠"当负极（"首冠"本身是已夺冠）。只能靠"冲 + 冠 在短窗口内共现"判定。
#: 格式：(前缀, 后缀, 窗口长度, 展示用标签)
_CONTEXT: Dict[str, Dict[str, List[Tuple[str, str, int, str]]]] = {
    "CHAMPION": {
        "neg": [("冲", "冠", 6, "冲…冠（尚未夺冠）")],
    },
}


def _context_hits(text: str, group: str, polarity: str) -> List[str]:
    out: List[str] = []
    for prefix, suffix, window, label in _CONTEXT.get(group, {}).get(polarity, []):
        i = 0
        while True:
            i = text.find(prefix, i)
            if i < 0:
                break
            seg = text[i + len(prefix): i + window]
            if suffix in seg and not _negated(text, i):
                out.append(label)
                break
            i += len(prefix)
    return out



def detect_one(claim: str, evidence: str, group: str) -> Optional[ReversalHit]:
    """单个类别的检测。没有命中任何极性词时返回 ``None``。"""
    cfg = TABLE[group]
    label = str(cfg["label"])
    pos: Sequence[str] = cfg["pos"]        # type: ignore[assignment]
    neg: Sequence[str] = cfg["neg"]        # type: ignore[assignment]
    strong: Sequence[str] = cfg["strong"]  # type: ignore[assignment]

    c_pos = _first(claim, pos)
    c_neg = _first(claim, neg)
    # 上下文型极性（如"冲…冠"）补齐词表覆盖不到的说法
    if not c_pos and _context_hits(claim, group, "pos"):
        c_pos = _context_hits(claim, group, "pos")[0]
    if not c_neg and _context_hits(claim, group, "neg"):
        c_neg = _context_hits(claim, group, "neg")[0]
    # 主张里正负极同时出现（"虽然一度落后…最终夺冠"这类），本模块不做句法分析，
    # 记为 AMBIGUOUS 并交给人工，而不是赌一个。
    if c_pos and c_neg:
        return ReversalHit(
            group=group, label=label, verdict=VERDICT_AMBIGUOUS,
            claim_polarity="both", claim_marker=f"{c_pos}/{c_neg}",
            evidence_polarity="", evidence_marker="",
            reason=f"主张里同时出现正极「{c_pos}」与负极「{c_neg}」，"
                   f"需人工判断真实极性")
    if not c_pos and not c_neg:
        return None

    polarity = "pos" if c_pos else "neg"
    marker = c_pos or c_neg

    e_pos_hits = _all_hits(evidence, pos) + _context_hits(evidence, group, "pos")
    e_neg_hits = _all_hits(evidence, neg) + _context_hits(evidence, group, "neg")

    if e_pos_hits and e_neg_hits:
        return ReversalHit(
            group=group, label=label, verdict=VERDICT_AMBIGUOUS,
            claim_polarity=polarity, claim_marker=marker,
            evidence_polarity="both",
            evidence_marker=f"正:{e_pos_hits[:3]} 负:{e_neg_hits[:3]}",
            reason=f"证据里「{label}」的正负极都出现，无法据此判定主张成立")
    if e_pos_hits or e_neg_hits:
        e_pol = "pos" if e_pos_hits else "neg"
        e_marker = (e_pos_hits or e_neg_hits)[0]
        if e_pol == polarity:
            return ReversalHit(
                group=group, label=label, verdict=VERDICT_SUPPORTED,
                claim_polarity=polarity, claim_marker=marker,
                evidence_polarity=e_pol, evidence_marker=e_marker,
                reason=f"主张「{marker}」与证据「{e_marker}」极性一致")
        return ReversalHit(
            group=group, label=label, verdict=VERDICT_REVERSAL,
            claim_polarity=polarity, claim_marker=marker,
            evidence_polarity=e_pol, evidence_marker=e_marker,
            reason=(f"语义反转：主张写「{marker}」（{label} 的"
                    f"{'正极' if polarity == 'pos' else '负极'}），"
                    f"但证据写「{e_marker}」（相反极性）"))

    # 证据里这一类词一个都没有
    if marker in strong:
        return ReversalHit(
            group=group, label=label, verdict=VERDICT_UNSUPPORTED,
            claim_polarity=polarity, claim_marker=marker,
            evidence_polarity="none", evidence_marker="",
            reason=(f"主张含强断言「{marker}」（{label}），"
                    f"但证据中找不到任何同类依据"))
    return ReversalHit(
        group=group, label=label, verdict=VERDICT_NONE,
        claim_polarity=polarity, claim_marker=marker,
        evidence_polarity="none", evidence_marker="",
        reason=f"主张含弱极性词「{marker}」，证据无同类表述；按不判定处理")


def detect(claim: str, evidence: str,
           groups: Sequence[str] = GROUP_ORDER) -> List[ReversalHit]:
    """对一条主张跑完六类检测，返回**全部命中的类别**（含 SUPPORTED）。

    返回全部而不是只返回问题项，是为了让报告能证明"这一类我查过了"，
    而不是"没提就是没问题"。
    """
    out: List[ReversalHit] = []
    for g in groups:
        hit = detect_one(claim or "", evidence or "", g)
        if hit is not None:
            out.append(hit)
    return out


def summarize(hits: Sequence[ReversalHit],
              groups: Sequence[str] = GROUP_ORDER) -> Dict[str, object]:
    """把一次检测的命中情况压成可入报告的结构。

    ``groups_checked`` 记的是**我查过哪几类**（等价于传入的类别全集），
    不是"哪几类命中了"。否则报告里只会出现命中的那几类，
    读者无法区分"这一类查过但没问题"和"这一类根本没查"。
    """
    reversals = [h for h in hits if h.verdict == VERDICT_REVERSAL]
    ambiguous = [h for h in hits if h.verdict == VERDICT_AMBIGUOUS]
    unsupported = [h for h in hits if h.verdict == VERDICT_UNSUPPORTED]
    supported = [h for h in hits if h.verdict == VERDICT_SUPPORTED]
    if reversals:
        verdict = VERDICT_REVERSAL
    elif ambiguous:
        verdict = VERDICT_AMBIGUOUS
    elif unsupported:
        verdict = VERDICT_UNSUPPORTED
    elif supported:
        verdict = VERDICT_SUPPORTED
    else:
        verdict = VERDICT_NONE
    return {
        "verdict": verdict,
        "groups_checked": list(groups),
        "groups_with_markers": [h.group for h in hits],
        "reversals": [h.to_dict() for h in reversals],
        "ambiguous": [h.to_dict() for h in ambiguous],
        "unsupported": [h.to_dict() for h in unsupported],
        "supported": [h.to_dict() for h in supported],
    }


__all__ = [
    "TABLE", "GROUP_ORDER", "ReversalHit",
    "VERDICT_REVERSAL", "VERDICT_AMBIGUOUS", "VERDICT_UNSUPPORTED",
    "VERDICT_SUPPORTED", "VERDICT_NONE",
    "detect", "detect_one", "summarize",
]
