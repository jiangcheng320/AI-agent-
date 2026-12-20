"""D-050（负责人 2026-11-27 13:28）：数字绑定完整单位；常见量词纳入共用单位表。

* 「3.5 万元」不得为「3.5 万人」或只写量级的「3.5 万」背书，反之亦然；
* 「例」「人次」「球」「局」等量词进入 ``CLAIM_UNITS``：「58 例」不得为「58 人」背书，
  来源没有对应时也不得放过。

C2（fact_checker）与 C3（validator）共用 ``CLAIM_UNIT_RE`` 与同一组谓词。只收紧。
全部离线。
"""
from __future__ import annotations

import pytest

from content_quality import fact_checker as fc
from content_quality import source_registry as sr
from ttauto.validator import check_fact_verifiability
from ttauto.writer import ContentDraft

import test_p5_whitelist_sources as W
from _b12_helpers import make_ctx, make_draft

AP = W.approved_registry
KN = W.known_registry

BLOCK_CODES = {"FACT_NUMBER_UNVERIFIED", "FACT_NUMBER_ROUNDED"}


def c2_ok(topic, text, registry):
    with sr.override_registry(registry):
        res = fc.check(make_ctx(topic, draft=make_draft(body=text)))
    statuses = {c["verification_status"] for c in res.data.get("claims", [])
                if any(ch.isdigit() for ch in c["claim_text"])}
    codes = {f.code for f in res.findings}
    ok = statuses <= {"VERIFIED"} and not (codes & BLOCK_CODES)
    return ok, statuses, codes


def c3_ok(topic, text, registry):
    with sr.override_registry(registry):
        res = check_fact_verifiability(ContentDraft("article", title="t", body=text), topic)
    return not any(i.code == "UNVERIFIED_SPECIFIC_CLAIM" for i in res.issues)


def both_blocked(topic, text):
    ok2, st, codes = c2_ok(topic, text, AP())
    assert ok2 is False, (text, st, codes)
    assert codes & BLOCK_CODES, (text, codes)
    assert c3_ok(topic, text, AP()) is False, text


def both_pass(topic, text):
    ok2, st, codes = c2_ok(topic, text, AP())
    assert ok2 is True, (text, st, codes)
    assert c3_ok(topic, text, AP()) is True, text


MONEY = "本次活动共吸引投资 3.5 万元，主办方表示运行平稳，现场秩序良好。"
PEOPLE = "本次活动共吸引观众 3.5 万人，主办方表示运行平稳，现场秩序良好。"
BARE = "本次活动规模达到 3.5 万，主办方表示运行平稳，现场秩序良好。"
CASES = "当地累计报告 58 例，主办方表示运行平稳，现场秩序良好。"
SPORTS = "主队全场打进 3 球，比赛共进行 5 局，赛事吸引 2.1 万人次观赛，场面热烈。"


# ======================================================================
# 一、完整单位：量级不是单位
# ======================================================================
@pytest.mark.parametrize("text,unit", [
    ("3.5 万元", "万元"), ("3.5 万人", "万人"), ("投资 3.5 万", "万"),
    ("10 亿美元", "亿美元"), ("2 千万人次", "千万人次"), ("3 万亿元", "万亿元"),
    ("3 万人民币", "万人民币"), ("3 千米", "千米"), ("58 例", "例"),
])
def test_claim_unit_re_captures_complete_unit(text, unit):
    m = fc.CLAIM_UNIT_RE.search(text)
    assert m and m.group(2) == unit


def test_money_source_does_not_endorse_people_or_bare_magnitude():
    topic = W._topic(body=MONEY)
    both_pass(topic, "共吸引投资 3.5 万元。")
    both_blocked(topic, "共吸引观众 3.5 万人。")
    both_blocked(topic, "投资 3.5 万。")


def test_people_source_does_not_endorse_money_or_bare_magnitude():
    topic = W._topic(body=PEOPLE)
    both_pass(topic, "共吸引观众 3.5 万人。")
    both_blocked(topic, "共吸引投资 3.5 万元。")
    both_blocked(topic, "规模 3.5 万。")


def test_bare_magnitude_source_does_not_endorse_full_units():
    topic = W._topic(body=BARE)
    both_pass(topic, "规模达到 3.5 万。")
    both_blocked(topic, "共 3.5 万元。")
    both_blocked(topic, "共 3.5 万人。")


def test_allowed_unit_pairs_keep_complete_units():
    with sr.override_registry(AP()):
        pairs = fc.allowed_unit_pairs(fc.build_evidence_text(W._topic(body=MONEY)))
    assert ("3.5", "万元") in pairs
    assert ("3.5", "万") not in pairs and ("3.5", "万人") not in pairs


# ======================================================================
# 二、新增量词
# ======================================================================
def test_new_measure_words_are_in_shared_table():
    for u in ("例", "人次", "球", "局", "盘", "轮", "圈", "杆", "块", "首", "篇",
              "份", "张", "间", "层", "头", "只", "双", "杯", "斤", "克", "千克",
              "厘米", "毫米", "平方米", "平方公里", "亩", "度", "摄氏度", "℃", "人民币"):
        assert u in fc.CLAIM_UNITS, u
    import ttauto.validator as validator
    assert validator._UNIT_RE is fc.CLAIM_UNIT_RE


def test_cases_do_not_endorse_people_and_vice_versa():
    topic = W._topic(body=CASES)
    both_pass(topic, "累计报告 58 例。")
    both_blocked(topic, "累计 58 人。")
    topic2 = W._topic(body="现场共有 58 人参加，主办方表示运行平稳，现场秩序良好。")
    both_pass(topic2, "现场共有 58 人。")
    both_blocked(topic2, "累计报告 58 例。")


@pytest.mark.parametrize("text", ["累计报告 12 例。", "打进 7 球。", "共进行 9 局。", "共 4 轮。"])
def test_small_numbers_with_new_measure_words_need_evidence(text):
    """一两位数加新量词：来源没有对应时两层都拦（此前不被抽出、会漏放）。"""
    topic = W._topic(body=CASES)
    both_blocked(topic, text)


def test_sports_measure_words_bind_and_pass_when_present():
    topic = W._topic(body=SPORTS)
    both_pass(topic, "主队打进 3 球。")
    both_pass(topic, "比赛共进行 5 局。")
    both_pass(topic, "吸引 2.1 万人次观赛。")
    both_blocked(topic, "比赛共进行 3 局。")
    both_blocked(topic, "吸引 2.1 万人观赛。")


# ======================================================================
# 三、兼容：D-045 / D-046 / D-049 不回退
# ======================================================================
def test_d049_decimal_and_score_rules_still_hold():
    topic = W._topic(body=MONEY + "最终比分 3:1。")
    both_blocked(topic, "共 3 万元。")
    both_blocked(topic, "共 5 万元。")
    both_blocked(topic, "增长 3.5%。")
    both_pass(topic, "比分 3:1。")
    both_blocked(topic, "比分 1:3。")


@pytest.mark.parametrize("text,expected", [
    ("测试于2026年11月22日举行。", True),
    ("测试于22日举行。", False),
])
def test_publish_date_semantics_still_d045(text, expected):
    topic = W._topic(body="主办方表示活动运行平稳，现场秩序良好，观众反响热烈，组织有序。")
    assert c2_ok(topic, text, AP())[0] is expected
    assert c3_ok(topic, text, AP()) is expected


def test_known_source_still_excluded():
    topic = W._topic(body=MONEY)
    assert c2_ok(topic, "共吸引投资 3.5 万元。", KN())[0] is False
    assert c3_ok(topic, "共吸引投资 3.5 万元。", KN()) is False


@pytest.mark.parametrize("text", ["现场设置了一个服务点。", "两天后公布结果。"])
def test_chinese_numerals_still_not_forced(text):
    topic = W._topic(body=MONEY)
    assert c2_ok(topic, text, KN())[0] is True
    assert c3_ok(topic, text, KN()) is True
