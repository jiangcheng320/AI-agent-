"""D-059d（负责人 03:18）：license_checker 只收紧，覆盖 QA 报告 qa-cloud-617bf5d-report.md 列出的全部写法。

* P1 时区至多一个：Z+08:00、Z UTC、UTC+08:00 GMT 等叠加一律拦；Z 只能紧跟冒号时刻、其后不得再有时区。
* P2 时刻取值：时 0–23、分秒 0–59（只有小时也按 0–23）；上午/下午/晚上 1–12；24:00、24时、日24时、99:99 拦。
* P3 只认 ASCII 数字：日期/时刻/尾巴；全角仅在原规范化允许处先转 ASCII；阿拉伯-印度、天城文、数学字体等一律拦；
  「政策版本」.序号 只认 ASCII（.１ .０1 .１２３ .١ .٣٣ .१ .𝟏 拦）。
* P4 后一段为无日期「键=值」：键与值规范化（去零宽/软连字符、同形字统一、大小写统一、去空白）后查完整到期词表，
  命中即拦；第三段起的自由文本同样查到期词。
每例 3 种情形（perpetual / 2027-12-31 / 无台账）；全部离线，素材文件在 tmp_path。
"""
from __future__ import annotations

import hashlib
from datetime import date
from types import SimpleNamespace

import pytest

from content_quality import license_checker as lc
from content_quality.config import ReviewConfig

TODAY = date(2026, 11, 28)
RESTRICT = "必须保留「配图由AI生成」标识；不得作为新闻现场实拍或真人肖像使用"
STATES = ["perpetual", "future", "no_ledger"]
KEYS = ["生成时间", "generated_at", "valid_from", "政策版本", "发布日期"]
SEPS = ["；", ";", "，", ",", "。", "、", "|", "\n"]
PRE = "本系统原创 AI 配图（自有来源，非转载）；"


@pytest.fixture
def img(tmp_path):
    p = tmp_path / "a.png"
    p.write_bytes(b"\x89PNG\r\n\x1a\n" + b"d59d" * 64)
    return p


def _asset(img, evidence, state):
    d = dict(
        asset_id="0d16f063dfee4dd5b3726995d4e330b3", trend_id="a13c441ba5524db9aafc1f0279b0725e",
        source_url="ai-illustration://local/x", local_path=str(img), media_type="image",
        sha256=hashlib.sha256(img.read_bytes()).hexdigest(), content_type="image/png",
        download_status="DOWNLOADED", rights_status="owned", license_evidence=evidence,
        usage_restrictions=RESTRICT, verification_status="VERIFIED", payload_json="{}",
    )
    if state != "no_ledger":
        d.update(rights_holder="本系统原创AI配图", license_type="non_exclusive", license_source="platform_terms",
                 license_document_path=None, license_document_sha256=None, license_valid_from="2026-11-27",
                 license_valid_until="perpetual" if state == "perpetual" else "2027-12-31",
                 license_territory="cn", allowed_uses='["editorial", "publish", "commercial", "adapt"]',
                 attribution_required=1, attribution_text="配图由AI生成", portrait_rights_status="none_applicable")
    return SimpleNamespace(**d)


def _audit(a, today=TODAY):
    return lc.audit_asset(a, ReviewConfig(), today=today)


def _blocks(v):
    return v.expired is True and v.releases is False


def _passes(v, state):
    ok = v.expired is False and v.structured_codes == []
    if state != "no_ledger":
        ok = ok and v.releases is True
    return ok


# ======================= P1 时区至多一个 =======================
# QA 第 88 行原文两例 + 负责人点名三例 + 同类叠加
P1_STACKED = ["T23:59:59Z+08:00", "T08:00Z UTC", " UTC+08:00 GMT", "Z+08:00", " Z UTC", "T08:00:00Z+0800",
              "T08:00:00Z GMT+8", "T08:00:00Z CST", " 08:00 UTC GMT", " CST UTC", " UTC UTC", " +08:00 +08:00",
              " +08:00 UTC", " GMT+8 CST", "T08:00:00+08:00Z", "T08:00:00+08:00 UTC", " 08:00 GMT+8 GMT-5",
              " 下午11点 CST UTC", "（北京时间） UTC", " UTC（北京时间）UTC", "Z", " Z", "T08:00Z（北京时间）Z",
              " 0点 UTC+8 GMT"]


@pytest.mark.parametrize("state", STATES)
@pytest.mark.parametrize("tail", P1_STACKED)
@pytest.mark.parametrize("key", KEYS)
def test_p1_stacked_or_bare_zone_blocks(img, key, tail, state):
    v = _audit(_asset(img, f"{PRE}{key}=2026-11-01{tail}", state))
    assert _blocks(v) and v.expires_at == "2026-11-01", tail


@pytest.mark.parametrize("state", STATES)
@pytest.mark.parametrize("tail", ["T23:59:59Z", "T08:00Z", " 08:00 UTC", " UTC+08:00", " GMT+8", " CST+08:00",
                                  " +08:00", "+0800", " 08:00+08:00（北京时间）", " 23:59 GMT+8", " 晚上11点 UTC",
                                  "T08:00:00+08:00（北京时间）", " UTC+14:00", " GMT-12"])
@pytest.mark.parametrize("key", ["生成时间", "generated_at", "valid_from", "发布日期"])
def test_p1_single_zone_still_passes(img, key, tail, state):
    assert _passes(_audit(_asset(img, f"{PRE}{key}=2026-11-01{tail}", state)), state), tail


@pytest.mark.parametrize("state", STATES)
@pytest.mark.parametrize("tail", [" +15:00", " +08:60", " GMT+15", " UTC-15", " +2400", " UTC+08:99"])
def test_p1_out_of_range_offset_blocks(img, tail, state):
    assert _blocks(_audit(_asset(img, f"{PRE}生成时间=2026-11-01{tail}", state))), tail


# ======================= P2 时刻取值 =======================
# QA 第 89 行原文两例 + 负责人点名（24时、日24时）+ 同类越界
P2_INVALID = [" 24:00", " 99:99", " 24时", "日24时", " 24时（北京时间）", "日24时（北京时间）", " 24点", " 25时",
              " 99点", "T24:00:00Z", "T24:00:00+08:00", " 24:00 UTC", " 24:00:00", " 10:60", " 10:00:60",
              " 23:59:99", " 23:60:00", " 10时60分", " 10时5分60秒", " 24时0分", " 下午13点", " 上午13点",
              " 晚上13点", " 上午0点", " 下午0点", " 晚上0点", " 上午00点", " 下午24点", "T99:99:99Z",
              " 99:99 GMT+8"]


@pytest.mark.parametrize("state", STATES)
@pytest.mark.parametrize("tail", P2_INVALID)
@pytest.mark.parametrize("key", KEYS)
def test_p2_invalid_time_value_blocks(img, key, tail, state):
    v = _audit(_asset(img, f"{PRE}{key}=2026-11-01{tail}", state))
    assert _blocks(v) and v.expires_at == "2026-11-01", tail


@pytest.mark.parametrize("state", STATES)
@pytest.mark.parametrize("sep", SEPS)
@pytest.mark.parametrize("tail", [" 24:00", " 99:99", " 24时", "日24时"])
def test_p2_invalid_time_value_blocks_before_next_kv(img, tail, sep, state):
    assert _blocks(_audit(_asset(img, f"{PRE}生成时间=2026-11-01{tail}{sep}提示词哈希=abc", state))), (tail, sep)


@pytest.mark.parametrize("state", STATES)
@pytest.mark.parametrize("tail", [" 00:00", " 23:59", " 23:59:59", " 0:00", " 9:05", "T00:00:00Z", "T23:59:59+08:00",
                                  " 0时", " 0点", " 23时", " 23点", " 09点", " 10时59分", " 10时59分59秒",
                                  " 上午1点", " 上午12点", " 下午1点", " 下午12点", " 晚上1点", " 晚上12点", " 下午11点",
                                  " 23:59:59.999999"])
@pytest.mark.parametrize("key", ["生成时间", "generated_at", "valid_from", "发布日期"])
def test_p2_valid_time_value_boundaries_pass(img, key, tail, state):
    assert _passes(_audit(_asset(img, f"{PRE}{key}=2026-11-01{tail}", state)), state), tail


@pytest.mark.parametrize("state", STATES)
@pytest.mark.parametrize("key", ["到期", "有效期至", "expires", "授权结束"])
def test_p2_expiry_keys_with_24h_still_block(img, key, state):
    for tail in (" 24时", " 24:00", "日24时"):
        assert _blocks(_audit(_asset(img, f"{key}=2026-11-01{tail}", state)))


# ======================= P3 只认 ASCII 数字 =======================
# QA 第 90 行原文 7 例（政策版本 .序号）
P3_POLICY = [".１", ".０1", ".１２３", ".١", ".٣٣", ".१", ".𝟏"]
P3_POLICY_MORE = [".1１", ".۱", ".৩", ".๑", ".𝟙", ".𝟣", ".①", ".¹", ".₁", ".１；提示词哈希=abc", ".١，模型=x"]


def test_p3_qa_policy_list_is_verbatim():
    assert P3_POLICY == [".\uff11", ".\uff101", ".\uff11\uff12\uff13", ".\u0661", ".\u0663\u0663", ".\u0967",
                         ".\U0001d7cf"]


@pytest.mark.parametrize("state", STATES)
@pytest.mark.parametrize("serial", P3_POLICY + P3_POLICY_MORE)
def test_p3_policy_version_non_ascii_serial_blocks(img, serial, state):
    v = _audit(_asset(img, f"{PRE}政策版本=2026-11-01{serial}", state))
    assert _blocks(v) and v.expires_at == "2026-11-01", serial


# 时刻 / 尾巴里的非 ASCII 数字（全角除外）
P3_TIME = [" ٠٨:٠٠", " ०८:००", " 𝟎𝟖:𝟎𝟎", " ٨点", " ८时", " 𝟖点", "T٠٨:٠٠:٠٠Z", "T08:00:00+٠٨:٠٠", " GMT+٨",
           " UTC+𝟖", " 10时٥分", " 10:0٥", " 下午١١点", " 08:00:0𝟎", " 𝟬𝟴:𝟬𝟬", " ０8:٠0"]


@pytest.mark.parametrize("state", STATES)
@pytest.mark.parametrize("tail", P3_TIME)
@pytest.mark.parametrize("key", KEYS)
def test_p3_non_ascii_digits_in_time_or_zone_block(img, key, tail, state):
    v = _audit(_asset(img, f"{PRE}{key}=2026-11-01{tail}", state))
    assert _blocks(v), tail


# 日期本体用非 ASCII 数字：不享受白名单例外（仍按到期日判）
P3_DATE = ["٢٠٢٦-١١-٠١", "२०२६-११-०१", "𝟐𝟎𝟐𝟔-𝟏𝟏-𝟎𝟏", "2026-١١-01", "2026-11-٠١", "۲۰۲۶-۱۱-۰۱"]


@pytest.mark.parametrize("state", STATES)
@pytest.mark.parametrize("d", P3_DATE)
@pytest.mark.parametrize("key", KEYS)
def test_p3_non_ascii_digit_date_gets_no_exception(img, key, d, state):
    v = _audit(_asset(img, f"{PRE}{key}={d}", state))
    assert v.releases is False and v.expired is True, d


@pytest.mark.parametrize("state", STATES)
@pytest.mark.parametrize("d", ["２０２６－１１－０１", "２０２６－１１－０１ ０８：００", "２０２６-１１-０１T０８:００:００+０８:００",
                               "２０２６年１１月１日", "2026-11-01 ０８:００ UTC"])
def test_p3_fullwidth_still_normalized_and_passes(img, d, state):
    assert _passes(_audit(_asset(img, f"{PRE}生成时间={d}", state)), state), d


@pytest.mark.parametrize("state", STATES)
@pytest.mark.parametrize("d", ["２０２６－１１－０１ ２４：００", "２０２６－１１－０１ ９９：９９", "２０２６-１１-０１T２３:５９:５９Z+０８:００"])
def test_p3_fullwidth_normalized_then_value_and_zone_rules_apply(img, d, state):
    assert _blocks(_audit(_asset(img, f"{PRE}生成时间={d}", state))), d


# ======================= P4 后一段无日期「键=值」/ 自由文本 =======================
# QA 第 92 行原文 6 例（各分隔符 × 3 情形）
P4_QA = ["到\u200b期=", "授权结束=", "备注=授权结束", "备注=lapse", "备注=e\u200bxpires", "备注=过 期"]
P4_MORE = ["到\u200b期=x", "到\u00ad期=", "到\ufeff期=", "到\u2060期=", "授权\u200d结束=", "授权终止=", "备注=终止",
           "备注=終止", "備註=結束", "备注=结束使用", "备注=失\u00ad效", "备注=失 效", "备注=过\u3000期", "备注=作 废",
           "备注=LAPSE", "备注=Lapsed", "备注=EXPIRES", "备注=Ex\u200bpired", "备注=е\u200bxpires", "备注=ехpire",
           "备注=еxpіres", "备注=ＥＸＰＩＲＥＳ", "Note=Lapse", "note=valid", "备注=deadline", "备注=terminated",
           "备注=sunset", "备注=not after", "备注=until", "备注=end", "备注=END", "备注=有效期", "备注=期限",
           "备注=停用", "备注=截止", "备注=届满", "lapse=1", "EXPIRES=", "Ｅｘｐｉｒｙ=x"]


@pytest.mark.parametrize("state", STATES)
@pytest.mark.parametrize("sep", SEPS)
@pytest.mark.parametrize("nxt", P4_QA)
def test_p4_qa_next_kv_expiry_words_block(img, nxt, sep, state):
    assert _blocks(_audit(_asset(img, f"{PRE}生成时间=2026-11-01{sep}{nxt}", state))), (nxt, sep)


@pytest.mark.parametrize("state", STATES)
@pytest.mark.parametrize("nxt", P4_MORE)
@pytest.mark.parametrize("key", KEYS)
def test_p4_next_kv_normalized_expiry_words_block(img, key, nxt, state):
    assert _blocks(_audit(_asset(img, f"{PRE}{key}=2026-11-01；{nxt}", state))), nxt


@pytest.mark.parametrize("state", STATES)
@pytest.mark.parametrize("sep", SEPS)
@pytest.mark.parametrize("nxt", P4_QA)
def test_p4_qa_next_kv_after_policy_version_blocks(img, nxt, sep, state):
    assert _blocks(_audit(_asset(img, f"{PRE}政策版本=2026-11-13.1{sep}{nxt}", state))), (nxt, sep)


# QA 第 93 行：无日期键=值后面的第三段自由文本
P4_THIRD = ["；提示词哈希=abc；到期", "；提示词哈希=abc。到期", "；提示词哈希=abc，到期", "；提示词哈希=abc\n到期",
            "；提示词哈希=abc；当日到期", "；提示词哈希=abc。授权结束", "；提示词哈希=abc。已失效",
            "；提示词哈希=abc。lapse", "；提示词哈希=abc。E\u200bxpired", "；提示词哈希=abc。过 期作废",
            "；模型=x；until 2027", "；模型=x；终止", "；模型=x；提示词哈希=abc；到期", "；提示词哈希=abc。已施加标识；到期",
            "；提示词哈希=abc。еxpired"]


@pytest.mark.parametrize("state", STATES)
@pytest.mark.parametrize("rest", P4_THIRD)
@pytest.mark.parametrize("key", KEYS)
def test_p4_third_segment_free_text_expiry_words_block(img, key, rest, state):
    d = "2026-11-13.1" if key == "政策版本" else "2026-11-01"
    assert _blocks(_audit(_asset(img, f"{PRE}{key}={d}{rest}", state))), rest


# D-059f（D-045）：原参数中「；模型=doubao-seedream；提示词哈希=abc。」「，模型=x」两项移到下面的反转用例
# （模型值不在 N5 封闭值白名单）。
@pytest.mark.parametrize("state", STATES)
@pytest.mark.parametrize("rest", ["；提示词哈希=abc", "；提示词哈希=abc。已施加显式「AI生成」标识；禁止作为新闻现场实拍或真人肖像使用。"])
def test_p4_benign_next_kv_and_free_text_still_pass(img, rest, state):
    assert _passes(_audit(_asset(img, f"{PRE}生成时间=2026-11-01{rest}", state)), state), rest


# D-045 反转（D-059f N5）：原属 test_p4_benign_next_kv_and_free_text_still_pass，原断言 _passes(...)。
# 新口径：「模型」值只认封闭白名单（（未记录）/ doubao-seedream-5-0-flash-260915），doubao-seedream、x 一律拦。
@pytest.mark.parametrize("state", STATES)
@pytest.mark.parametrize("rest", ["；模型=doubao-seedream；提示词哈希=abc。", "，模型=x"])
def test_p4_next_kv_model_not_in_whitelist_blocks_d059f(img, rest, state):
    assert _blocks(_audit(_asset(img, f"{PRE}生成时间=2026-11-01{rest}", state))), rest


# ======================= 真实证明（d055p 只读副本逐字），三个日期 =======================
REAL = [
    ("0d16f063", "2026-11-27T17:10:56+08:00", "434124ee5b2d7c93b8d1b2029ecf422800faf4684061dd41016da4141f9f4b7f"),
    ("3637798b", "2026-11-27T16:51:40+08:00", "2b49bb9b793313663b62f7c7571e83181e009aff64f0eb1185243a9da15c8279"),
    ("c3a8a542", "2026-11-28T01:01:33+08:00", "2b49bb9b793313663b62f7c7571e83181e009aff64f0eb1185243a9da15c8279"),
]


@pytest.mark.parametrize("today", [date(2026, 11, 28), date(2026, 11, 29), date(2030, 1, 1)])
@pytest.mark.parametrize("aid,gen,ph", REAL)
def test_d059d_real_evidence_still_passes(img, aid, gen, ph, today):
    ev = (f"本系统原创 AI 配图（自有来源，非转载）。模型=doubao-seedream-5-0-flash-260915；生成时间={gen}；"
          f"政策版本=2026-11-13.1；提示词哈希={ph}。已施加显式「AI生成」标识；禁止作为新闻现场实拍或真人肖像使用。")
    v = _audit(_asset(img, ev, "perpetual"), today=today)
    assert v.expired is False and v.structured_codes == [] and v.releases is True and v.expires_at == ""


# ======================= 规范化辅助函数 =======================
@pytest.mark.parametrize("text", ["到\u200b期", "授权结束", "lapse", "e\u200bxpires", "过 期", "еxpires", "ＥＸＰ",
                                  "失\u00ad效", "終止"])
def test_p4_has_expiry_words_helper(text):
    assert lc._has_expiry_words(text) is True


@pytest.mark.parametrize("text", ["提示词哈希", "abc", "doubao-seedream", "已施加显式「AI生成」标识", "模型"])
def test_p4_has_expiry_words_helper_negative(text):
    assert lc._has_expiry_words(text) is False
