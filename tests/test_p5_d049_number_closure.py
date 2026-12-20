"""D-049（负责人 2026-11-27 12:37）：数字核验漏放收口。

* 小数按完整串核验，不得把「3.5」拆成 3 和 5 再组合；
* 数字与量词/单位绑定：来源「3.5 万」不得为「3.5%」「3.5 个百分点」背书，
  「58 家」不得改成「58 人/天/万元」还通过；
* 比分/区间必须在证据里成对出现，正文里分别出现 3 和 1 不得放过「比分 3:1」。

C2 与 C3 同一组谓词。不放宽；与 D-045 完整日期语义、D-046 量词表/比分规则兼容。
全部离线；时间为字面量。
"""
from __future__ import annotations

import pytest

from content_quality import fact_checker as fc
from content_quality import source_registry as sr
from ttauto.validator import build_allowed_digit_set, check_fact_verifiability
from ttauto.writer import ContentDraft

import test_p5_whitelist_sources as W
from _b12_helpers import make_ctx, make_draft

AP = W.approved_registry
KN = W.known_registry

#: 含完整小数与量词的正文（3.5 万、58 家），不含比分、不含单独的 3 或 5。
BODY = "现场共吸引投资 3.5 万元，其中 58 家企业首次亮相，主办方表示活动运行平稳。"


def c2_ok(topic, text, registry):
    with sr.override_registry(registry):
        res = fc.check(make_ctx(topic, draft=make_draft(body=text)))
    statuses = {c["verification_status"] for c in res.data.get("claims", [])
                if any(ch.isdigit() for ch in c["claim_text"])}
    codes = {f.code for f in res.findings}
    ok = (statuses <= {"VERIFIED"} and "FACT_NUMBER_UNVERIFIED" not in codes
          and "FACT_NUMBER_ROUNDED" not in codes)
    return ok, statuses, codes


def c3_ok(topic, text, registry):
    with sr.override_registry(registry):
        res = check_fact_verifiability(ContentDraft("article", title="t", body=text), topic)
    return not any(i.code == "UNVERIFIED_SPECIFIC_CLAIM" for i in res.issues)


def _topic(body=BODY):
    return W._topic(body=body)


# ======================================================================
# 一、小数不得拆开后再组合
# ======================================================================
def test_complete_decimal_tokens_not_split_in_either_whitelist():
    topic = _topic()
    with sr.override_registry(AP()):
        c2 = fc.allowed_numbers(fc.build_evidence_text(topic))
        c3 = build_allowed_digit_set(topic)
    assert c2 == c3
    assert "3.5" in c2 and "58" in c2
    # 拆开后的片段不得单独进入白名单
    assert "3" not in c2 and "5" not in c2


@pytest.mark.parametrize("text", [
    "共 3 万元。", "共 5 万元。", "共 5.3 万元。", "增长 12%。", "增长 5.12%。",
    "共 3.5%。", "上升 3.5 个百分点。",
])
def test_split_or_recombined_decimals_blocked_in_both_layers(text):
    topic = _topic()
    ok2, st, codes = c2_ok(topic, text, AP())
    assert ok2 is False, (text, st, codes)
    # 单位不符时，若该数字本身在白名单里，既有取整路径可能记
    # FACT_NUMBER_ROUNDED（仍为阻断）；拆出的新数字则记 FACT_NUMBER_UNVERIFIED。
    # 两种都不得放过。
    assert codes & {"FACT_NUMBER_UNVERIFIED", "FACT_NUMBER_ROUNDED"}
    assert c3_ok(topic, text, AP()) is False, text


def test_same_decimal_with_same_unit_passes_both_layers():
    topic = _topic()
    assert c2_ok(topic, "现场共吸引投资 3.5 万元。", AP())[0] is True
    assert c3_ok(topic, "现场共吸引投资 3.5 万元。", AP()) is True


# ======================================================================
# 二、单位绑定
# ======================================================================
@pytest.mark.parametrize("text", [
    "共 58 人。", "持续 58 天。", "投入 58 万元。", "共 3.5%。", "上升 3.5 个百分点。",
])
def test_same_number_different_unit_blocked_in_both_layers(text):
    topic = _topic()
    ok2, st, codes = c2_ok(topic, text, AP())
    assert ok2 is False, (text, st, codes)
    # 单位不符时，若该数字本身在白名单里，既有取整路径可能记
    # FACT_NUMBER_ROUNDED（仍为阻断）；拆出的新数字则记 FACT_NUMBER_UNVERIFIED。
    # 两种都不得放过。
    assert codes & {"FACT_NUMBER_UNVERIFIED", "FACT_NUMBER_ROUNDED"}
    assert c3_ok(topic, text, AP()) is False, text


def test_same_number_same_unit_still_passes_both_layers():
    topic = _topic()
    assert c2_ok(topic, "其中 58 家企业首次亮相。", AP())[0] is True
    assert c3_ok(topic, "其中 58 家企业首次亮相。", AP()) is True


# ======================================================================
# 三、比分不得跨片段重组
# ======================================================================
def test_score_not_assembled_from_separate_fragments():
    topic = _topic(body="共 3 家企业首次亮相，另设 1 个服务点，活动运行平稳。")
    text = "比分 3:1。"
    ok2, st, codes = c2_ok(topic, text, AP())
    assert ok2 is False and "FACT_NUMBER_UNVERIFIED" in codes, (st, codes)
    assert c3_ok(topic, text, AP()) is False
    with sr.override_registry(AP()):
        ev = fc.build_evidence_text(topic)
        assert "3" in fc.allowed_numbers(ev) and "1" in fc.allowed_numbers(ev)
        assert ("3", "1") not in fc.allowed_score_pairs(ev)


@pytest.mark.parametrize("claim", ["比分 3:1。", "比分 3：1。", "以 3 比 1 获胜。"])
def test_score_present_as_pair_in_evidence_passes_both_layers(claim):
    topic = _topic(body=BODY + "最终比分 3:1。")
    assert c2_ok(topic, claim, AP())[0] is True
    assert c3_ok(topic, claim, AP()) is True


def test_score_wrong_pair_still_blocked():
    topic = _topic(body=BODY + "最终比分 3:1。")
    assert c2_ok(topic, "比分 3:4。", AP())[0] is False
    assert c3_ok(topic, "比分 3:4。", AP()) is False




def test_decimal_fragments_from_5_12_not_recombined():
    """来源是完整小数「5.12%」时，不得把 5 和 12 拆开再写成「12%」「5 万」「5.12 万」。"""
    topic = _topic(body="利率上调至 5.12%。主办方表示活动运行平稳，现场秩序良好。")
    with sr.override_registry(AP()):
        c2 = fc.allowed_numbers(fc.build_evidence_text(topic))
        c3 = build_allowed_digit_set(topic)
    assert c2 == c3
    assert "5.12" in c2
    assert "5" not in c2 and "12" not in c2
    for text in ["增长 12%。", "共 5 万元。", "共 5.12 万元。"]:
        ok2, st, codes = c2_ok(topic, text, AP())
        assert ok2 is False, (text, st, codes)
        assert codes & {"FACT_NUMBER_UNVERIFIED", "FACT_NUMBER_ROUNDED"}
        assert c3_ok(topic, text, AP()) is False, text
    assert c2_ok(topic, "利率上调至 5.12%。", AP())[0] is True
    assert c3_ok(topic, "利率上调至 5.12%。", AP()) is True


# ======================================================================
# 四、与 D-045 / D-046 兼容，且不得回退
# ======================================================================
@pytest.mark.parametrize("text,expected", [
    ("测试于2026年11月22日举行。", True),
    ("测试于11月22日举行。", True),
    ("测试于22日举行。", False),
    ("测试于2026年举行。", False),
])
def test_publish_date_semantics_still_d045(text, expected):
    topic = W._topic(body="主办方表示活动运行平稳，现场秩序良好，观众反响热烈，组织有序。")
    assert c2_ok(topic, text, AP())[0] is expected
    assert c3_ok(topic, text, AP()) is expected


def test_d046_unit_and_score_objects_still_shared():
    import ttauto.validator as validator
    assert validator._UNIT_RE is fc.CLAIM_UNIT_RE
    assert validator._SCORE_RE is fc.SCORE_RE


@pytest.mark.parametrize("text", ["两天后公布结果。", "现场设置了一个服务点。"])
def test_chinese_numerals_still_not_forced(text):
    topic = _topic()
    ok2, st, codes = c2_ok(topic, text, KN())
    assert "FACT_NUMBER_UNVERIFIED" not in codes
    assert ok2 is True
    assert c3_ok(topic, text, KN()) is True


def test_known_source_still_excluded():
    topic = _topic()
    assert c2_ok(topic, "现场共吸引投资 3.5 万元。", KN())[0] is False
    assert c3_ok(topic, "现场共吸引投资 3.5 万元。", KN()) is False
