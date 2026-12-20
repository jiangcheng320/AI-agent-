"""D-046（负责人 2026-11-22 05:56）：数字核验收口。

* R5 / 缺口 8：一到两位阿拉伯数字 + 量词必须核验；C2、C3 共用**同一张**量词表；
  比分（3:1）两层都核；「一个」「两天」等中文数字不强制；与 D-045 完整日期语义兼容。
* R1–R3：同一输入 C2、C3 终判一致；已批准且可用的合并正文两层都认（已授权）。
  测试报告 qa-cloud-557e016 的 11 处分歧逐条回归。
* R4：提示词 A 段只保留可引用事实；热度、排名、热点 ID、采集时间、不可引用的
  原文发布时间移到 B 段背景区，且不写具体数字。

全部离线；所有时间为字面量，不依赖运行时钟。
"""
from __future__ import annotations

import pytest

from content_quality import fact_checker as fc
from content_quality import source_registry as sr
import ttauto.validator as validator
from ttauto.validator import check_fact_verifiability
from ttauto.writer import ContentDraft
from ttauto.writer.service import build_material_sections, build_user_prompt

import test_p5_whitelist_sources as W
from _b12_helpers import hotspot_topic, make_ctx, make_draft, news_block, sha256_text

AP = W.approved_registry
KN = W.known_registry

#: 负责人点名的最低量词集合
REQUIRED_UNITS = ("家", "个", "名", "位", "人", "次", "起", "项", "场", "届", "种", "条", "件",
                  "户", "所", "座", "支", "枚", "台", "辆", "架", "艘", "吨", "元", "万", "亿",
                  "%", "年", "岁", "天", "小时", "分钟", "公里", "米")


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


def merged_topic():
    t = W._topic(body=W.BODY)
    mbody = "另据报道，现场还设置了 64 个服务点，志愿者轮班值守，秩序井然有序。"
    t["merged_sources"] = [dict(
        news_block(content=mbody, original_url="https://news.cctv.com/2026/11/22/ARTImerged0001.shtml",
                   source_host="news.cctv.com", published_at=W.PUBLISHED),
        source_key="chinanews_scroll", content_sha256=sha256_text(mbody))]
    return t


def _topics():
    return {
        "approved": (W._topic(body=W.BODY), AP()),
        "known": (W._topic(body=W.BODY), KN()),
        "hotspot": (hotspot_topic(title="某队 2188 分夺冠", hot_value=13884467, rank=3), AP()),
        "approved+merged": (merged_topic(), AP()),
    }


# ======================================================================
# 一、共用量词表
# ======================================================================
def test_claim_unit_table_covers_required_units():
    missing = [u for u in REQUIRED_UNITS if u not in fc.CLAIM_UNITS]
    assert missing == []


def test_c2_and_c3_share_the_same_unit_and_score_objects():
    assert validator._UNIT_RE is fc.CLAIM_UNIT_RE
    assert validator._SCORE_RE is fc.SCORE_RE


@pytest.mark.parametrize("unit", REQUIRED_UNITS)
def test_small_number_with_unit_not_in_evidence_blocked_in_both_layers(unit):
    topic = W._topic(body=W.BODY)
    text = f"共 17 {unit}。"
    ok2, st, codes = c2_ok(topic, text, AP())
    assert ok2 is False, (unit, st, codes)
    assert "FACT_NUMBER_UNVERIFIED" in codes
    assert c3_ok(topic, text, AP()) is False, unit


@pytest.mark.parametrize("unit", REQUIRED_UNITS)
def test_small_number_with_unit_in_approved_body_passes_in_both_layers(unit):
    topic = W._topic(body=W.BODY + f"另有 17 {unit}登记在案。")
    text = f"另有 17 {unit}登记在案。"
    ok2, st, codes = c2_ok(topic, text, AP())
    assert ok2 is True and st == {"VERIFIED"}, (unit, st, codes)
    assert c3_ok(topic, text, AP()) is True, unit


@pytest.mark.parametrize("text", ["共 11 家企业。", "共 11 个服务点。", "第 5 届。", "共 9 起事故。"])
def test_known_source_small_numbers_blocked_in_both_layers(text):
    """KNOWN 来源正文不作证据：一两位数 + 量词同样拦（缺口 8 的原始案例）。"""
    topic = W._topic(body=W.BODY + "共 11 家企业、11 个服务点，第 5 届，共 9 起事故。")
    assert c2_ok(topic, text, KN())[0] is False
    assert c3_ok(topic, text, KN()) is False


@pytest.mark.parametrize("text", ["两天后公布结果。", "现场设置了一个服务点。", "三家企业首次亮相。",
                                  "十几名志愿者到场。"])
def test_chinese_numerals_not_forced(text):
    topic = W._topic(body=W.BODY)
    ok2, st, codes = c2_ok(topic, text, KN())
    assert "FACT_NUMBER_UNVERIFIED" not in codes, (text, st, codes)
    assert ok2 is True
    assert c3_ok(topic, text, KN()) is True


@pytest.mark.parametrize("text,expected", [
    ("测试于2026年11月22日举行。", True),
    ("测试于11月22日举行。", True),
    ("测试于22日举行。", False),
    ("测试于2026年举行。", False),
    ("测试于11月21日举行。", False),
])
def test_publish_date_semantics_still_d045(text, expected):
    """D-045 完整日期语义不变：发布日期以完整形式可证，孤立「22日」「2026年」不可。"""
    topic = W._topic(body="主办方表示活动运行平稳，现场秩序良好，观众反响热烈，组织有序。")
    assert c2_ok(topic, text, AP())[0] is expected
    assert c3_ok(topic, text, AP()) is expected


# ======================================================================
# 二、比分两层都核
# ======================================================================
def test_score_in_approved_body_passes_both_layers():
    topic = W._topic(body=W.BODY + "最终比分 3:1。")
    assert c2_ok(topic, "比分 3:1。", AP())[0] is True
    assert c3_ok(topic, "比分 3:1。", AP()) is True


@pytest.mark.parametrize("text", ["比分 3:1。", "比分 3：1。", "以 3 比 1 获胜。"])
def test_score_not_in_evidence_blocked_both_layers(text):
    topic = W._topic(body=W.BODY)
    ok2, st, codes = c2_ok(topic, text, AP())
    assert ok2 is False and "FACT_NUMBER_UNVERIFIED" in codes, (st, codes)
    assert c3_ok(topic, text, AP()) is False


def test_score_with_one_side_missing_blocked_both_layers():
    topic = W._topic(body=W.BODY + "最终比分 3:1。")
    assert c2_ok(topic, "比分 3:4。", AP())[0] is False
    assert c3_ok(topic, "比分 3:4。", AP()) is False


# ======================================================================
# 三、合并正文两层都认（已授权）；不可用的合并正文两层都不认
# ======================================================================
@pytest.mark.parametrize("text", ["共 64 个服务点。"])
def test_usable_merged_body_accepted_in_both_layers(text):
    topic = merged_topic()
    assert c2_ok(topic, text, AP())[0] is True
    assert c3_ok(topic, text, AP()) is True
    with sr.override_registry(AP()):
        assert "64" in validator.build_allowed_digit_set(topic)


def test_usable_merged_body_does_not_rebind_unit_d049():
    """D-049（反转，原为 ``test_usable_merged_body_accepted_in_both_layers`` 的参数
    「现场共有 64 人。」）。合并正文写的是「64 个服务点」，旧断言两层都放过「64 人」
    是单位未绑定的漏放。D-049 起数字与量词必须按对出现，两层都拦；「64」仍在完整
    数字白名单里（并未从白名单拿掉该数字，只是不得改单位）。
    """
    topic = merged_topic()
    text = "现场共有 64 人。"
    assert c2_ok(topic, text, AP())[0] is False
    assert c3_ok(topic, text, AP()) is False
    with sr.override_registry(AP()):
        assert "64" in validator.build_allowed_digit_set(topic)


@pytest.mark.parametrize("text", ["现场共有 64 人。", "共 64 个服务点。"])
def test_unusable_merged_body_rejected_in_both_layers(text):
    topic = merged_topic()
    topic["merged_sources"][0]["content_sha256"] = "0" * 64      # 指纹不符 → 不可用
    assert c2_ok(topic, text, AP())[0] is False
    assert c3_ok(topic, text, AP()) is False
    with sr.override_registry(AP()):
        assert "64" not in validator.build_allowed_digit_set(topic)


def test_merged_body_under_known_registry_rejected_in_both_layers():
    topic = merged_topic()
    assert c2_ok(topic, "现场共有 64 人。", KN())[0] is False
    assert c3_ok(topic, "现场共有 64 人。", KN()) is False


# ======================================================================
# 四、qa-cloud-557e016 的 11 处分歧逐条回归：现在 C2 == C3，且全部拦下
# ======================================================================
DIVERGENCES = [
    ("approved", "比分 3:1。"), ("known", "比分 3:1。"), ("hotspot", "比分 3:1。"),
    ("approved+merged", "比分 3:1。"),
    ("approved", "共 22 人。"), ("known", "共 22 人。"), ("hotspot", "共 22 人。"),
    ("approved+merged", "共 22 人。"),
    ("approved", "现场共有 64 人。"), ("known", "现场共有 64 人。"), ("hotspot", "现场共有 64 人。"),
]


@pytest.mark.parametrize("topic_name,text", DIVERGENCES)
def test_eleven_divergences_now_aligned_and_blocked(topic_name, text):
    topic, reg = _topics()[topic_name]
    assert c2_ok(topic, text, reg)[0] is False
    assert c3_ok(topic, text, reg) is False


BATTERY = ["共有 3721 人参加。", "共 58 家企业。", "58 家企业首次亮相。", "共 11 家企业。", "增长 3.5%。",
           "共 5 万人。", "比分 3:1。", "共 2188 人。", "热度 13884467。", "测试于11月22日举行。",
           "测试于2026年11月22日举行。", "共 22 人。", "共 64 个服务点。", "现场共有 64 人。"]


@pytest.mark.parametrize("topic_name", ["approved", "known", "hotspot", "approved+merged"])
def test_full_battery_c2_equals_c3(topic_name):
    topic, reg = _topics()[topic_name]
    diffs = []
    for text in BATTERY:
        ok2, st, _ = c2_ok(topic, text, reg)
        verdict2 = ok2 if st else True           # 无数字断言视为「未抽到/通过」
        if verdict2 != c3_ok(topic, text, reg):
            diffs.append(text)
    assert diffs == []


# ======================================================================
# 五、R4：提示词 A 段只保留可引用事实
# ======================================================================
HOT = 16958527                   # 不用 13884467：它是提示词里固定的照抄示例
TREND = "tr-d046-7695000467810746422"
COLLECTED = "2026-11-22T04:50:07+08:00"


def _sections(topic, registry):
    with sr.override_registry(registry):
        mat = build_material_sections(topic)
        prompt = build_user_prompt(topic, "article")
    return "\n".join(mat.section_a), "\n".join(mat.section_b), prompt


def test_hotspot_metrics_not_in_section_a_and_qualitative_in_b():
    topic = hotspot_topic(title="某队以三分优势取胜", hot_value=HOT, rank=7)
    topic["trend_id"] = TREND
    topic["collected_at"] = COLLECTED
    a, b, prompt = _sections(topic, {})
    for needle in (str(HOT), TREND, COLLECTED, "榜单热度值：", "榜单排名：", "平台热点 ID：", "采集时间："):
        assert needle not in a, needle
    assert "当前在热榜上" in b
    assert "平台热点 ID：已记录" in b
    assert "本系统采集时间：已记录" in b
    for needle in (str(HOT), TREND, COLLECTED, "排名：7", "第 7"):
        assert needle not in b, needle
        assert needle not in prompt, needle


def test_known_source_publish_time_moves_to_b_without_date():
    topic = W._topic(body=W.BODY, published_at="2026-11-21T06:02:07+08:00")
    a, b, prompt = _sections(topic, KN())
    assert "原文发布时间" not in a
    assert "原文给出了发布时间" in b and "不得引用" in b
    for needle in ("2026-11-21", "06:02:07", "11月21日"):
        assert needle not in a and needle not in b and needle not in prompt, needle


def test_approved_usable_publish_time_stays_in_a():
    topic = W._topic(body=W.BODY, published_at="2026-11-21T06:02:07+08:00")
    a, b, _ = _sections(topic, AP())
    assert "- 原文发布时间：2026-11-21T06:02:07+08:00" in a
    assert "原文给出了发布时间" not in b
    assert "3721" in a                         # 已批准正文仍在 A 段


def test_section_a_title_matches_rule():
    a, _, _ = _sections(W._topic(body=W.BODY), AP())
    header = a.splitlines()[0]
    assert "只有已批准来源的正文与标题数字可引用" in header
    assert "只有已批准来源的正文和标题里的数字可以引用" in a
