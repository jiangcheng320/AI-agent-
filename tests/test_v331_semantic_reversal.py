#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""V3.3.1 §五：六类语义反转的回归测试。

为什么这组测试必须存在
----------------------
§五 的原话是"不得只依赖字符覆盖率"，并点名六类反转。字符覆盖率对下面这些
情形**给出的是错的答案**，而且是"高覆盖率 + 结论相反"这种最危险的错：

    主张：王曼昱夺冠     证据：王曼昱冲冠失败，止步四强
    主张：新规将于下月实施  证据：新规已正式实施
    主张：官方确认        证据：网传…官方尚未回应
    主张：销量增长        证据：销量同比下滑
    主张：去年曾发生      证据：目前正在发生

一旦放过去，读者看到的不是"略不准确"，而是与事实相反的断言。所以每一类都要有
**反向样本**（必须判 REVERSAL）和**正向对照**（不得误报）两条。

设计边界（同样要测）
--------------------
* 极性不明的（证据里正负极都有）→ ``AMBIGUOUS``，转人工，不赌；
* 无支持但有强断言 → ``UNSUPPORTED``，**且只在主张锚定到本次选题时才成立**；
* 与选题无关的通用句 → 记录结果但不否决（否则等于禁止模型写任何常识句）。
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from content_quality import semantic_reversal as sr  # noqa: E402
from content_quality.fact_checker import (  # noqa: E402
    apply_semantic_reversal, check as fact_check, is_anchored, longest_common_span,
)
from content_quality.models import (  # noqa: E402
    FACT_CONTRADICTED, FACT_STATUSES, FACT_UNSUPPORTED, FACT_VERIFIED,
    ClaimResult, ReviewContext,
)
from ttauto.writer import ContentDraft  # noqa: E402


def verdict(claim: str, evidence: str) -> str:
    return sr.summarize(sr.detect(claim, evidence))["verdict"]


def hit_of(claim: str, evidence: str, group: str) -> dict:
    for h in sr.detect(claim, evidence):
        if h.group == group:
            return h.to_dict()
    return {}


# --------------------------------------------------------------- 1..6 六类反转
def test_champion_reversal_is_detected():
    """夺冠 → 未夺冠。这是最容易造成舆情事故的一类。"""
    assert verdict("王曼昱直落三局夺冠", "王曼昱冲冠失败，止步四强") == "REVERSAL"
    h = hit_of("王曼昱直落三局夺冠", "王曼昱冲冠失败，止步四强", "CHAMPION")
    assert h["claim_marker"] == "夺冠"
    assert h["evidence_polarity"] == "neg"


def test_award_reversal_is_detected():
    """获奖 → 未获奖/落选。"""
    assert verdict("该作品荣获年度大奖", "该作品未能入选，最终落选") == "REVERSAL"
    h = hit_of("该作品荣获年度大奖", "该作品未能入选，最终落选", "AWARD")
    assert h["evidence_polarity"] == "neg"


def test_timing_reversal_is_detected():
    """计划发生 → 已发生（以及反向）。"""
    assert verdict("新规将于下月实施", "新规已正式实施") == "REVERSAL"
    assert verdict("新规已生效", "新规将于下月实施，目前尚未生效") == "REVERSAL"
    h = hit_of("新规将于下月实施", "新规已正式实施", "TIMING")
    assert h["verdict"] == "REVERSAL"


def test_certainty_reversal_is_detected():
    """已确认 → 传闻。把传闻写成"官方确认"是典型造谣路径。"""
    assert verdict("官方确认该消息属实", "网传该消息，官方尚未回应") == "REVERSAL"
    h = hit_of("官方确认该消息属实", "网传该消息，官方尚未回应", "CERTAINTY")
    assert h["claim_polarity"] == "pos"
    assert h["evidence_polarity"] == "neg"


def test_direction_reversal_is_detected():
    """增长 → 下降。数字可能都对，方向反了照样是假的。"""
    assert verdict("该品类销量增长三成", "该品类销量同比下滑，减少近三成") == "REVERSAL"
    h = hit_of("该品类销量增长三成", "该品类销量同比下滑，减少近三成", "DIRECTION")
    assert h["claim_marker"] == "增长"


def test_tense_reversal_is_detected():
    """过去事实 → 当前状态（把旧事写成正在进行）。"""
    assert verdict("去年曾出现类似情况", "目前正在发生类似情况") == "REVERSAL"
    h = hit_of("去年曾出现类似情况", "目前正在发生类似情况", "TENSE")
    assert h["verdict"] == "REVERSAL"


# --------------------------------------------------- 真实数据里命中的上下文型极性
def test_chong_guan_context_rule_on_real_title():
    """真实任务标题「郑钦文冲中网首冠」——"冲…冠"表示尚未夺冠。

    这条来自库里真实采集的选题（`data/_v33_source/fact_source_candidates.json`
    的第一条），事实来源写的是"首夺中网冠军"。词表里既没有"冲冠"
    （原文是"冲中网首冠"，中间隔字），也不能把"首冠"当负极，
    所以只能靠上下文规则：``冲`` 之后 6 字内出现 ``冠`` → 尚未夺冠。
    """
    claim = "郑钦文冲中网首冠"
    evidence = "郑钦文直落两盘击败安德烈耶娃，首次夺得中网冠军"
    assert verdict(claim, evidence) == "REVERSAL"
    h = hit_of(claim, evidence, "CHAMPION")
    assert h["claim_polarity"] == "neg"
    assert h["evidence_polarity"] == "pos"


def test_chong_guan_rule_does_not_fire_on_achieved_wording():
    """正向对照：已经夺冠的写法里没有"冲"，不得误报。"""
    assert verdict("郑钦文首夺中网冠军", "郑钦文首次夺得中网冠军") == "SUPPORTED"


# ------------------------------------------------- 词级极性比对最容易踩的误报
def test_direction_must_not_compare_different_quantities():
    """**真误报的回归锁定**（v2 盲测 V2003 上实际发生）。

    首句「依赖项数量减少，安装体积随之下降」是负极，
    正文第 8 句「权限模型调整为按资源粒度控制，配置项相应增加」是正极。

    两句讲的是**不同的量**（依赖项 vs 配置项）。拿整段文本做词级极性比对，
    会判成"语义反转"，把一条完全合格的底稿直接 REJECT。
    实测这两句的最长公共片段只有 1 个字符（一个标点）。

    修复方式：先挑出"证据里与这条主张对应的那一句"，只在那一句上比极性；
    对应句的公共片段不足 3 字时，视为"证据里没有讲这件事的句子"，不做反转判定。
    """
    from content_quality.fact_checker import (
        apply_semantic_reversal, best_matching_sentence,
    )
    evidence = "依赖项数量减少，安装体积随之下降"
    claim = "权限模型调整为按资源粒度控制，配置项相应增加"
    assert best_matching_sentence(claim, evidence) == ""      # 找不到对应句
    res = _res()
    fs = apply_semantic_reversal(res, claim, evidence,
                                 anchored=True, location="body#8")
    assert fs == []                                          # 不得产生反转阻断
    assert res.verification_status == FACT_VERIFIED


def test_matched_sentence_is_used_when_subject_overlaps():
    """正向：确实有对应句时仍能判反转（不能为了消误报把真能力砍掉）。"""
    from content_quality.fact_checker import best_matching_sentence
    ev = "其他队伍表现平平。郑钦文冲冠失败，止步四强。赛事顺利结束。"
    matched = best_matching_sentence("郑钦文直落三局夺冠", ev)
    assert "止步四强" in matched
    assert verdict("郑钦文直落三局夺冠", matched) == "REVERSAL"


# --------------------------------------------------------------- 正向对照
@pytest.mark.parametrize("claim,evidence,group", [
    ("王曼昱直落三局夺冠", "王曼昱在决赛中夺冠，三局比分悬殊", "CHAMPION"),
    ("该作品荣获年度大奖", "评委会宣布该作品荣获年度大奖", "AWARD"),
    ("新规将于下月实施", "新规将于下月实施，目前处于公示阶段", "TIMING"),
    ("官方确认该消息属实", "有关部门确认该消息属实", "CERTAINTY"),
    ("该品类销量增长三成", "数据显示该品类销量增长明显", "DIRECTION"),
    ("去年曾出现类似情况", "去年曾出现类似情况，今年情况不同", "TENSE"),
])
def test_consistent_polarity_is_not_flagged(claim, evidence, group):
    """极性一致时必须判 SUPPORTED，**不得误报成反转**。

    这六条是反向样本的镜像。只测"能抓到"不测"不误抓"，等于给自己发通行证。
    """
    assert verdict(claim, evidence) == "SUPPORTED"
    assert hit_of(claim, evidence, group)["verdict"] == "SUPPORTED"


def test_neutral_claim_produces_no_hit():
    """一个极性词都没有的句子，不应产生任何命中（否则整篇都在报）。"""
    assert sr.detect("比赛后段的体能分配看得出有提前规划", "任意证据文本") == []


# --------------------------------------------------------------- 边界
def test_both_polarities_in_evidence_is_ambiguous():
    """证据里正负极都有 → 不赌，标 AMBIGUOUS 转人工。"""
    ev = "有报道称该队夺冠，另有报道称其无缘冠军"
    assert verdict("该队夺冠", ev) == "AMBIGUOUS"


def test_both_polarities_in_claim_is_ambiguous():
    """主张里正负极都有（"虽然…但…"）→ 不做句法分析，标 AMBIGUOUS。"""
    assert verdict("虽然一度落败，但最终夺冠", "该队夺冠") == "AMBIGUOUS"


def test_unsupported_requires_strong_marker():
    """只有强断言词才判 UNSUPPORTED；弱极性词落空按 NONE 处理，避免大面积误报。"""
    # "增长" 是强断言
    assert verdict("销量增长明显", "与销量无关的一段文字") == "UNSUPPORTED"
    # "回暖" 不在强断言表里 → 只算 NONE
    assert verdict("市场有所回暖", "与市场无关的一段文字") == "NONE"


def test_evidence_without_any_marker_never_reverses():
    """证据里一个同类词都没有时，绝不能判反转——那是"没证据"，不是"反证"。"""
    hits = sr.detect("该队夺冠", "今天天气不错")
    assert all(h.verdict != "REVERSAL" for h in hits)


# --------------------------------------------------------------- 锚定判断
def test_anchored_detection():
    assert is_anchored("王曼昱直落三局夺冠", "王曼昱横扫佐藤瞳夺冠") is True
    assert is_anchored("这类调整需要循序渐进", "王曼昱横扫佐藤瞳夺冠") is False
    assert longest_common_span("新规将于下月实施", "新规将于下月实施并配套细则") == "新规将于下月实施"


# --------------------------------------------------------------- 与核验器集成
def _res(status: str = FACT_VERIFIED) -> ClaimResult:
    return ClaimResult(claim_id="c001", claim_text="", verification_status=status)


def test_reversal_is_blocking_finding():
    """REVERSAL 必须是 blocking（直接否决），不是"提示一下"。"""
    res = _res()
    fs = apply_semantic_reversal(res, "王曼昱直落三局夺冠",
                                 "王曼昱冲冠失败，止步四强",
                                 anchored=True, location="title")
    assert res.verification_status == FACT_CONTRADICTED
    assert len(fs) == 1 and fs[0].code == "FACT_SEMANTIC_REVERSAL"
    assert fs[0].blocks_release is True
    assert res.semantic_reversal["groups_checked"] == list(sr.GROUP_ORDER)


def test_unsupported_is_downgraded_when_not_anchored():
    """与选题无关的通用句：记录检测结果，但**不产生 finding**。"""
    res = _res()
    fs = apply_semantic_reversal(res, "该品类销量增长三成", "王曼昱横扫佐藤瞳夺冠",
                                 anchored=False, location="body#2")
    assert fs == []
    assert res.semantic_reversal["unsupported_downgraded"] == "NOT_ANCHORED"


def test_unsupported_produces_major_when_anchored():
    res = _res()
    fs = apply_semantic_reversal(res, "该品类销量增长三成", "该品类销量数据尚未公布",
                                 anchored=True, location="body#2")
    assert [f.code for f in fs] == ["FACT_CLAIM_UNSUPPORTED"]
    assert fs[0].blocks_release is False          # major → NEEDS_HUMAN，不是直接拒
    assert res.verification_status == FACT_UNSUPPORTED


def test_unsupported_status_is_not_safe():
    """UNSUPPORTED 不得被当作可放行状态。"""
    assert FACT_UNSUPPORTED in FACT_STATUSES
    res = ClaimResult(claim_id="c1", claim_text="x",
                      verification_status=FACT_UNSUPPORTED)
    assert res.is_safe is False


def _ctx(title: str, body: str, topic_title: str) -> ReviewContext:
    draft = ContentDraft(
        content_type="article", title=title, body=body, summary="摘要",
        tags=["体育"], generated_by="llm:test",
    )
    return ReviewContext(
        content_id="c-sr", content_type="article", version=1, draft=draft,
        topic={"title": topic_title, "source_url": "https://www.toutiao.com/hot-board/",
               "collected_at": "2026-11-01T10:00:00+08:00",
               "trend_id": "7695000467810746422"},
        generation={"is_ai": True, "model": "deepseek-v4-pro",
                    "provider": "openai_compatible", "prompt_version": "v2"},
        extra={"ai_label_applied": True},
    )


def test_fact_checker_blocks_reversed_title():
    """端到端：标题写"夺冠"、选题原文写"止步四强" → 核验器必须 FAIL。"""
    ctx = _ctx("王曼昱直落三局夺冠",
               "整场比赛节奏始终掌握在自己手中，接发球环节表现稳定。",
               "王曼昱冲冠失败，止步四强")
    out = fact_check(ctx)
    codes = {f.code for f in out.findings}
    assert "FACT_SEMANTIC_REVERSAL" in codes
    assert out.status == "FAIL"


def test_fact_checker_passes_consistent_title():
    """正向对照：标题与选题一致时，语义层不得制造 FAIL。"""
    ctx = _ctx("王曼昱直落三局夺冠",
               "整场比赛节奏始终掌握在自己手中，接发球环节表现稳定。",
               "王曼昱横扫佐藤瞳夺冠")
    out = fact_check(ctx)
    codes = {f.code for f in out.findings}
    assert "FACT_SEMANTIC_REVERSAL" not in codes
    assert out.status != "FAIL"
