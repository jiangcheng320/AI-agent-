"""D-050 第 5 项（负责人 2026-11-27 13:34）：约数词跨过去绑定完整单位，且参与比对。

* 「3 万多人」记为「万多人」，「3 万余元」记为「万余元」，「3 万多」记为「万多」；
* 来源「3 万多人」不得为「3 万人」「超 3 万元」背书；来源「3 万人」不得为「3 万多人」背书；
* 稿件与来源写法完全相同则放过。
* 同类扩展：数字与单位之间的约数词（「30 多万人」「300余名」「10 来个」）同样保留比对。

C2（fact_checker）与 C3（validator）共用同一个 ``CLAIM_UNIT_RE``。只收紧。全部离线。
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
BLOCK_CODES = {"FACT_NUMBER_UNVERIFIED", "FACT_NUMBER_ROUNDED"}
TAIL = "主办方表示运行平稳，现场秩序良好。"


def c2_ok(topic, text):
    with sr.override_registry(AP()):
        res = fc.check(make_ctx(topic, draft=make_draft(body=text)))
    statuses = {c["verification_status"] for c in res.data.get("claims", [])
                if any(ch.isdigit() for ch in c["claim_text"])}
    codes = {f.code for f in res.findings}
    return statuses <= {"VERIFIED"} and not (codes & BLOCK_CODES), statuses, codes


def c3_ok(topic, text):
    with sr.override_registry(AP()):
        res = check_fact_verifiability(ContentDraft("article", title="t", body=text), topic)
    return not any(i.code == "UNVERIFIED_SPECIFIC_CLAIM" for i in res.issues)


def both_pass(topic, text):
    ok, st, codes = c2_ok(topic, text)
    assert ok is True, (text, st, codes)
    assert c3_ok(topic, text) is True, text


def both_blocked(topic, text):
    ok, st, codes = c2_ok(topic, text)
    assert ok is False, (text, st, codes)
    assert codes & BLOCK_CODES, (text, codes)
    assert c3_ok(topic, text) is False, text


def topic(body):
    return W._topic(body=body + TAIL)


@pytest.mark.parametrize("text,unit", [
    ("3 万多人", "万多人"), ("3 万余元", "万余元"), ("3 万多", "万多"),
    ("30 多万人", "多万人"), ("300余名", "余名"), ("10 来个", "来个"),
    ("3 万来人", "万来人"), ("20 几个", "几个"),
])
def test_approx_word_kept_in_complete_unit(text, unit):
    m = fc.CLAIM_UNIT_RE.search(text)
    assert m and m.group(2) == unit


def test_lai_is_not_approx_when_not_followed_by_unit():
    m = fc.CLAIM_UNIT_RE.search("3 万来自各地")
    assert m and m.group(2) == "万"


def test_shared_object_c2_c3():
    import ttauto.validator as validator
    assert validator._UNIT_RE is fc.CLAIM_UNIT_RE


def test_approx_people_source():
    t = topic("现场观众 3 万多人，")
    both_pass(t, "现场观众 3 万多人。")
    both_blocked(t, "现场观众 3 万人。")
    both_blocked(t, "投资超 3 万元。")
    both_blocked(t, "投资 3 万多元。")
    both_blocked(t, "规模 3 万多。")


def test_exact_people_source_does_not_endorse_approx():
    t = topic("现场观众 3 万人，")
    both_pass(t, "现场观众 3 万人。")
    both_blocked(t, "现场观众 3 万多人。")
    both_blocked(t, "现场观众 3 万余人。")


def test_approx_money_source():
    t = topic("共吸引投资 3 万余元，")
    both_pass(t, "共吸引投资 3 万余元。")
    both_blocked(t, "共吸引投资 3 万元。")
    both_blocked(t, "共吸引投资 3 万多元。")
    both_blocked(t, "观众 3 万余人。")


def test_bare_approx_magnitude():
    t = topic("活动规模达 3 万多，")
    both_pass(t, "活动规模达 3 万多。")
    both_blocked(t, "观众 3 万多人。")
    both_blocked(t, "投资 3 万多元。")
    both_blocked(t, "规模达 3 万。")


def test_leading_approx_before_magnitude_or_unit():
    t = topic("吸引 30 多万人次，共有 300余名选手，")
    both_pass(t, "吸引 30 多万人次。")
    both_pass(t, "共有 300余名选手。")
    both_blocked(t, "吸引 30 万人次。")
    both_blocked(t, "共有 300 名选手。")
    both_blocked(t, "吸引 30 多万人。")


def test_d050_items_1_2_and_d049_still_hold():
    t = topic("共吸引投资 3.5 万元，累计报告 58 例，最终比分 3:1，")
    both_pass(t, "共吸引投资 3.5 万元。")
    both_blocked(t, "观众 3.5 万人。")
    both_blocked(t, "累计 58 人。")
    both_blocked(t, "共 5 万元。")
    both_pass(t, "比分 3:1。")
    both_blocked(t, "比分 1:3。")
