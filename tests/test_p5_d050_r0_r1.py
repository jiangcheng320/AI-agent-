"""D-050 第 8 项（负责人 2026-11-27 13:47，依据测试报告 qa-cloud-1100852-report.md c4284d67…）。

R0：单位命中后定位依据句时，稿件摘录与来源正文做同一规范化（去空白）再比对；
    依据句含不确定性表述或定位不到 → C2 一律 PARTIAL（FACT_EVIDENCE_UNCERTAIN），
    不得判 VERIFIED。C3 无不确定性规则（D-048 已裁定的残留），两层数字判定仍一致。
R1：「3 千多万元」≠「3 千多万人」，「2 百余万元」≠「2 百余万人」，「1 千余万人次」≠「1 千余万元」。
顺带：「58 例」不为「58 例次」背书。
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
TAIL = "主办方表示运行平稳，现场秩序良好。"
BLOCK_CODES = {"FACT_NUMBER_UNVERIFIED", "FACT_NUMBER_ROUNDED"}


def c2(topic, text):
    with sr.override_registry(AP()):
        res = fc.check(make_ctx(topic, draft=make_draft(body=text)))
    statuses = {c["verification_status"] for c in res.data.get("claims", [])
                if any(ch.isdigit() for ch in c["claim_text"])}
    return statuses, {f.code for f in res.findings}


def c3_ok(topic, text):
    with sr.override_registry(AP()):
        res = check_fact_verifiability(ContentDraft("article", title="t", body=text), topic)
    return not any(i.code == "UNVERIFIED_SPECIFIC_CLAIM" for i in res.issues)


def topic(body):
    return W._topic(body=body + TAIL)


def assert_partial_uncertain(t, text):
    st, codes = c2(t, text)
    assert "PARTIALLY_VERIFIED" in st and "VERIFIED" not in st, (text, st, codes)
    assert "FACT_EVIDENCE_UNCERTAIN" in codes, (text, codes)
    assert not (codes & BLOCK_CODES), (text, codes)
    # C3 不核不确定性（D-048 残留）：数字本身有据，C3 仍通过
    assert c3_ok(t, text) is True, text


def assert_verified(t, text):
    st, codes = c2(t, text)
    assert st == {"VERIFIED"}, (text, st, codes)
    assert "FACT_EVIDENCE_UNCERTAIN" not in codes and not (codes & BLOCK_CODES)
    assert c3_ok(t, text) is True, text


def assert_blocked(t, text):
    st, codes = c2(t, text)
    assert "VERIFIED" not in st and codes & BLOCK_CODES, (text, st, codes)
    assert c3_ok(t, text) is False, text


# ======================================================================
# R0：测试报告的 3 例「拦→过」——空格变体仍须 PARTIAL
# ======================================================================
YUJI_300 = "预计将有300余名青年选手参赛。"
RESIDUAL = "预计将有20至30个国家和地区的300余名青年选手参赛。"


@pytest.mark.parametrize("text", [
    "有300余名选手参赛。",          # 4bbc4c4 / 1100852 均为 PARTIAL（正对照：保持）
    "有 300 余名选手参赛。",        # 报告例 1：1100852 拦→过
    "有300 余名选手参赛。",         # 报告例 2：1100852 拦→过
])
def test_report_cases_yuji_300_stay_partial(text):
    assert_partial_uncertain(topic(YUJI_300), text)


def test_report_case_d048_residual_rewrite_stays_partial():
    """报告例 3：D-048 锁定残留句改写「有 300 余名青年选手参赛。」仍为 PARTIAL。"""
    assert_partial_uncertain(topic(RESIDUAL), "有 300 余名青年选手参赛。")


@pytest.mark.parametrize("body,text", [
    ("预计投资 3.5万元。", "投资 3.5 万元。"),
    ("预计投资 3.5 万元。", "投资 3.5万元。"),
    ("预计吸引观众 3 万多人。", "吸引观众 3万多人。"),
    ("预计约有 58 家企业参展。", "有58家企业参展。"),
    ("预计最终比分 3:1。", "以 3 比 1 获胜。"),
])
def test_space_and_separator_variants_with_uncertain_source_are_partial(body, text):
    """既有的同类机制（0774516/4bbc4c4 上即 VERIFIED）一并收紧为 PARTIAL。"""
    assert_partial_uncertain(topic(body), text)


@pytest.mark.parametrize("body,text", [
    ("共有300余名选手参赛。", "有 300 余名选手参赛。"),
    ("共投资 3.5万元。", "投资 3.5 万元。"),
    ("共投资 3.5 万元。", "投资 3.5万元。"),
    ("最终比分 3:1。", "以 3 比 1 获胜。"),
    ("共有 58 家企业参展。", "有58家企业参展。"),
])
def test_space_variants_with_certain_source_still_verified(body, text):
    """正对照：来源句确定时，空格/分隔符变体仍 VERIFIED（不误拦）。"""
    assert_verified(topic(body), text)


def test_unlocated_numeric_evidence_is_uncertain_not_verified():
    """依据句定位不到时按「不确定」处理（失败即收紧），不得判 VERIFIED。"""
    res, fs = fc.verify_claim(
        "共有 300 名选手参赛。", location="body", evidence_text="",
        allowed={"300"}, source_urls=[], source_published_at="", checked_at="",
        meta_text="", body_text="", unit_pairs={("300", "名")}, score_pairs=set())
    assert res.verification_status == "PARTIALLY_VERIFIED"
    assert "FACT_EVIDENCE_UNCERTAIN" in {f.code for f in fs}


def test_located_numeric_evidence_verified_in_unit_level_call():
    res, fs = fc.verify_claim(
        "共有 300 名选手参赛。", location="body", evidence_text="",
        allowed={"300"}, source_urls=[], source_published_at="", checked_at="",
        meta_text="", body_text="共有300名选手参赛。", unit_pairs={("300", "名")},
        score_pairs=set())
    assert res.verification_status == "VERIFIED"
    assert res.evidence_source == "news_body"


# ======================================================================
# R1：量级 + 约数词 + 量级连写绑定完整单位
# ======================================================================
@pytest.mark.parametrize("text,unit", [
    ("3 千多万元", "千多万元"), ("3 千多万人", "千多万人"), ("2 百余万元", "百余万元"),
    ("2 百余万人", "百余万人"), ("1 千余万人次", "千余万人次"), ("1 千余万元", "千余万元"),
    ("3 千多万", "千多万"), ("58 例次", "例次"),
])
def test_double_magnitude_approx_unit_captured(text, unit):
    m = fc.CLAIM_UNIT_RE.search(text)
    assert m and m.group(2) == unit


@pytest.mark.parametrize("source,good,bad", [
    ("投资 3 千多万元。", "投资 3 千多万元。", "观众 3 千多万人。"),
    ("投资 2 百余万元。", "投资 2 百余万元。", "观众 2 百余万人。"),
    ("观众 1 千余万人次。", "观众 1 千余万人次。", "投资 1 千余万元。"),
])
def test_r1_complete_unit_both_layers(source, good, bad):
    t = topic(source)
    assert_verified(t, good)
    assert_blocked(t, bad)


def test_r1_bare_and_other_variants_blocked():
    t = topic("投资 3 千多万元。")
    assert_blocked(t, "规模 3 千多万。")
    assert_blocked(t, "观众 3 千多万人次。")
    assert_blocked(t, "投资 3 千万元。")


def test_cases_do_not_endorse_case_times():
    t = topic("累计报告 58 例。")
    assert_verified(t, "累计报告 58 例。")
    assert_blocked(t, "累计 58 例次。")
    t2 = topic("累计诊疗 58 例次。")
    assert_verified(t2, "累计诊疗 58 例次。")
    assert_blocked(t2, "累计报告 58 例。")


def test_shared_object_c2_c3():
    import ttauto.validator as validator
    assert validator._UNIT_RE is fc.CLAIM_UNIT_RE
