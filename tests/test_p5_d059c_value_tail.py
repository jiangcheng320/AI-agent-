"""D-059c（负责人 02:33 授权）：白名单键的正向值口径（最严）。

* 白名单键（授权 25 个 + 「政策版本」）只有在值规范化后是「日期本体 + 可选的已知非到期尾巴」且整段在此结束、
  后一段（若有）是新的「键=值」时，才不算到期日。已知尾巴只有：「日」；时刻（含只有小时，如 0点、24时、0时，
  以及上午/下午/晚上加点钟）；时区（UTC、GMT±n、CST 等缩写，+08:00 偏移）；括注（北京时间）（全/半角）。
* 日期之后有任何其他内容、或以分段符（，；。,; 换行 等）接续的非「键=值」内容，一律算到期日。
* QA 报告 qa-cloud-6fce2ba-report.md 列出的 24 种写法 × 5 个键 × 3 种情形全部拦。
全部离线：素材文件在 tmp_path。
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

# QA 报告第 44–45 行，24 种写法，原文照录（含前导空格）
QA_SUFFIXES = ["之前", "以前", "之后失效", "后失效", "起失效", "后不得使用", "后禁止使用", "起不得使用", "后作废",
               "后停用", " until", "（即到期日）", " 亦为到期日", " 当日到期", " 当天失效",
               " 0点前", " 24时前", "日0时前", "日24时止", " UTC到期", " CST前", " 00:00 GMT+8 前",
               "（北京时间）到期", " 下午11点到期"]
QA_KEYS = ["生成时间", "generated_at", "valid_from", "政策版本", "发布日期"]

SEGMENT_TAILS = ["，到期", "；该日到期", "|到期", "，当日到期", "。到期", ",到期", ";到期", "\n到期", "、到期",
                 "；之前有效", "，until 2027", "；已施加AI标识", "；提示词哈希",
                 "；备注=当日到期", "；说明=until end"]

# D-059d（负责人 03:18，D-045 调整）：小时取值改为 0–23，原合法尾巴「 24时」「 24时（北京时间）」移出本表，
# 改由下方 test_d059d_inverted_24h_legal_tail_now_blocks 断言为拦（原断言：expired 为 False、无结构化码、可放行）。
LEGAL_TAILS = ["", "日", "T08:00:00+08:00", "T17:10:56+08:00", " 08:00", " 08:00:00", "T08:00:00Z", " 0点", " 0时",
               " 10时5分", " 10时5分30秒", " 上午10点", " 下午11点", " 晚上8点", " UTC", " GMT+8",
               " GMT-5", " CST", " +08:00", "+0800", "（北京时间）", "(北京时间)", " 00:00 GMT+8",
               " 08:00:00 +08:00 (北京时间)", "T08:00:00+08:00（北京时间）", " 下午11点 CST"]
D059D_INVERTED_LEGAL_TAILS = [" 24时", " 24时（北京时间）"]


@pytest.fixture
def img(tmp_path):
    p = tmp_path / "a.png"
    p.write_bytes(b"\x89PNG\r\n\x1a\n" + b"d59c" * 64)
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


def _audit(a):
    return lc.audit_asset(a, ReviewConfig(), today=TODAY)


def _blocks(v):
    return v.expired is True and v.releases is False


def test_qa_suffix_list_is_24_verbatim():
    assert len(QA_SUFFIXES) == 24 and len(set(QA_SUFFIXES)) == 24


# ---------------- 反例：QA 24 种写法 × 5 键 × 3 情形 ----------------
@pytest.mark.parametrize("state", STATES)
@pytest.mark.parametrize("suffix", QA_SUFFIXES)
@pytest.mark.parametrize("key", QA_KEYS)
def test_qa_whitelisted_key_with_expiry_suffix_blocks(img, key, suffix, state):
    v = _audit(_asset(img, f"本系统原创 AI 配图；{key}=2026-11-01{suffix}", state))
    assert _blocks(v) and v.expires_at == "2026-11-01"


@pytest.mark.parametrize("state", STATES)
def test_qa_typical_repro_blocks(img, state):
    for ev in ("生成时间=2026-11-01后失效", "valid_from=2026-11-01 24时前"):
        assert _blocks(_audit(_asset(img, ev, state)))


# ---------------- 反例：分段接续（负责人已拍板按拦） ----------------
@pytest.mark.parametrize("state", STATES)
@pytest.mark.parametrize("seg", SEGMENT_TAILS)
@pytest.mark.parametrize("key", QA_KEYS)
def test_segment_continuation_after_whitelisted_date_blocks(img, key, seg, state):
    v = _audit(_asset(img, f"{key}=2026-11-01{seg}", state))
    assert _blocks(v)


@pytest.mark.parametrize("state", STATES)
@pytest.mark.parametrize("other", ["其他内容", "后", "号", " 中午12点", " 凌晨1点", " PST", " utc", "（东京时间）",
                                   "(UTC+8)", " 23:59前", ".1", " v2", "T08:00:00+08:00 止", "日日", "至2027-12-31",
                                   " 08:00 到期", "+08:00前", "（北京时间）（北京时间）x"])
@pytest.mark.parametrize("key", ["生成时间", "generated_at", "valid_from", "发布日期"])
def test_any_other_tail_blocks(img, key, other, state):
    assert _blocks(_audit(_asset(img, f"{key}=2026-11-01{other}", state)))


# ---------------- 正例：合法尾巴（可组合），整段结束或后接新「键=值」 ----------------
# D-045 反转（D-059f N4/N5，负责人 12-04 13:19）：原名 test_whitelisted_key_legal_tail_passes，
# 原断言：v.expired is False and v.structured_codes == []（有台账时 v.releases is True）。
# 新口径：日期之前的「本系统原创 AI 配图」不是系统首句原文（自由文本段），且「模型=x」不在模型封闭值白名单 → 按到期处理。
@pytest.mark.parametrize("state", STATES)
@pytest.mark.parametrize("after", ["", "；提示词哈希=abc", "；政策版本=2026-11-13.1", "，模型=x"])
@pytest.mark.parametrize("tail", LEGAL_TAILS)
@pytest.mark.parametrize("key", QA_KEYS)
def test_whitelisted_key_legal_tail_free_text_preamble_blocks_d059f(img, key, tail, after, state):
    v = _audit(_asset(img, f"本系统原创 AI 配图；{key}=2026-11-01{tail}{after}", state))
    assert _blocks(v)


# D-059f：上例的正向对照——前面换成系统首句原文、模型换成白名单值，合法尾巴仍放行。
# 不含「；政策版本=…」：其自身日期之前的「{key}=…」段只有 key 为封闭证明键时才算已知段（N4），见下一例。
@pytest.mark.parametrize("state", STATES)
@pytest.mark.parametrize("after", ["", "；提示词哈希=abc", "，模型=doubao-seedream-5-0-flash-260915"])
@pytest.mark.parametrize("tail", LEGAL_TAILS)
@pytest.mark.parametrize("key", QA_KEYS)
def test_whitelisted_key_legal_tail_system_header_passes_d059f(img, key, tail, after, state):
    v = _audit(_asset(img, f"本系统原创 AI 配图（自有来源，非转载）。{key}=2026-11-01{tail}{after}", state))
    assert v.expired is False and v.structured_codes == []
    if state != "no_ledger":
        assert v.releases is True


# D-059f N4：第二个日期（政策版本）之前的段也受检——前段键是封闭证明键（生成时间/政策版本）才放行，其他白名单键则拦。
@pytest.mark.parametrize("state", STATES)
@pytest.mark.parametrize("tail", LEGAL_TAILS)
@pytest.mark.parametrize("key", QA_KEYS)
def test_policy_version_after_non_evidence_key_blocks_d059f_dup_policy_version_blocks_d064(img, key, tail, state):
    # D-045 反转（D-064 第 4 项，重复日期键失败关闭）：原名 test_policy_version_after_non_evidence_key_blocks_d059f，
    # 原断言：key in lc.EVIDENCE_KEYS_DATE（生成时间 / 政策版本）时 v.expired is False and v.structured_codes == []，
    # 其余 key 拦。新口径：key=政策版本 时同一证明里「政策版本」出现两次 → 按到期失败关闭；生成时间仍放行。
    v = _audit(_asset(img, f"本系统原创 AI 配图（自有来源，非转载）。{key}=2026-11-01{tail}；政策版本=2026-11-13.1", state))
    if key == "生成时间":                  # 封闭证明键、不重复：前段为已知段
        assert v.expired is False and v.structured_codes == []
    else:
        assert _blocks(v)


# D-059d（负责人 03:18，D-045 调整）：原属 test_whitelisted_key_legal_tail_passes 的「 24时」两种尾巴，
# 小时只认 0–23 后改名并反转断言。原断言：v.expired is False and v.structured_codes == []（有台账时 releases 为 True）。
@pytest.mark.parametrize("state", STATES)
@pytest.mark.parametrize("after", ["", "；提示词哈希=abc", "；政策版本=2026-11-13.1", "，模型=x"])
@pytest.mark.parametrize("tail", D059D_INVERTED_LEGAL_TAILS)
@pytest.mark.parametrize("key", QA_KEYS)
def test_d059d_inverted_24h_legal_tail_now_blocks(img, key, tail, after, state):
    v = _audit(_asset(img, f"本系统原创 AI 配图；{key}=2026-11-01{tail}{after}", state))
    assert _blocks(v) and v.expires_at == "2026-11-01"


# D-059d（负责人 03:18，D-045 调整）：「2026年11月1日24时」移出正例，见 test_d059d_inverted_cn_24h_date_form_now_blocks
@pytest.mark.parametrize("state", STATES)
@pytest.mark.parametrize("date_text", ["2026年11月1日", "2026年11月1日下午11点",
                                       "2026年11月1日0时（北京时间）", "２０２６－１１－０１ ０８：００"])
def test_chinese_and_fullwidth_date_forms_pass(img, date_text, state):
    v = _audit(_asset(img, f"生成时间={date_text}", state))
    assert v.expired is False and v.structured_codes == []


# D-059d（负责人 03:18，D-045 调整）：原属 test_chinese_and_fullwidth_date_forms_pass 的「2026年11月1日24时」，
# 小时只认 0–23（「日24时」不再是合法尾巴）后改名并反转断言。原断言：v.expired is False and v.structured_codes == []。
@pytest.mark.parametrize("state", STATES)
def test_d059d_inverted_cn_24h_date_form_now_blocks(img, state):
    v = _audit(_asset(img, "生成时间=2026年11月1日24时", state))
    assert _blocks(v) and v.expires_at == "2026-11-01"


# 分段符后没有任何内容（证明以「。」等收尾）不是「接在后面的内容」，按值结束处理
@pytest.mark.parametrize("state", STATES)
@pytest.mark.parametrize("end", ["。", "；", "，", ";", "\n", "。\n"])
def test_terminal_separator_with_nothing_after_passes(img, end, state):
    v = _audit(_asset(img, f"生成时间=2026-11-01{end}", state))
    assert v.expired is False and v.structured_codes == []


# ---------------- 「政策版本」：只多认 .序号，且须整段结束 ----------------
@pytest.mark.parametrize("state", STATES)
def test_policy_version_dot_serial_passes_only_for_policy_key(img, state):
    assert _audit(_asset(img, "政策版本=2026-11-13.1", state)).expired is False
    assert _audit(_asset(img, "政策版本=2026-11-13.12；提示词哈希=abc", state)).expired is False
    for ev in ("生成时间=2026-11-13.1", "generated_at=2026-11-13.1", "政策版本=2026-11-13.1后失效",
               "政策版本=2026-11-13.1；到期", "政策版本=2026-11-13.1.2", "政策版本=2026-11-13.1234"):
        assert _blocks(_audit(_asset(img, ev, state))), ev


# ---------------- 后一段是「键=值」但没有日期、却含到期字样 ----------------
@pytest.mark.parametrize("state", STATES)
@pytest.mark.parametrize("nxt", ["；备注=当日到期", "；说明=until end", "；条款=过期作废", "，有效期=永久"])
def test_next_kv_without_date_but_expiry_words_blocks(img, nxt, state):
    assert _blocks(_audit(_asset(img, f"生成时间=2026-11-01{nxt}", state)))


@pytest.mark.parametrize("state", ["no_ledger"])
# D-045 反转（D-059e，负责人 12-04 12:04 结构化封闭白名单）：原名 ``test_next_kv_with_own_date_is_judged_itself``，第一组原断言
# ``v.expired is False and v.expires_at == "2027-12-31"``。「有效期至」不是已知证明键，前面的 2020-01-01 也算到期日
# → 反转为拦、expires_at 2020-01-01；第二组（2026-11-01）原断言 expired True / expires_at 2026-11-01 改为最早的 2020-01-01。
def test_d059e_inverted_next_kv_with_own_date_also_expires_preceding(img, state):
    v = _audit(_asset(img, "生成时间=2020-01-01；有效期至=2027-12-31", state))
    assert v.expired is True and v.expires_at == "2020-01-01"
    v = _audit(_asset(img, "生成时间=2020-01-01；有效期至=2026-11-01", state))
    assert v.expired is True and v.expires_at == "2020-01-01"


# ---------------- 到期键：合法尾巴不改变「算到期日」 ----------------
@pytest.mark.parametrize("state", STATES)
@pytest.mark.parametrize("tail", ["", " 24时", "（北京时间）", " UTC", " 下午11点"])
@pytest.mark.parametrize("key", ["到期", "有效期至", "expires", "授权结束", "end"])
def test_expiry_keys_with_legal_tail_still_block(img, key, tail, state):
    v = _audit(_asset(img, f"{key}=2026-11-01{tail}", state))
    assert _blocks(v) and v.expires_at == "2026-11-01"


# ---------------- 真实证明（d055p 只读副本逐字） ----------------
REAL = [
    ("0d16f063", "2026-11-27T17:10:56+08:00", "434124ee5b2d7c93b8d1b2029ecf422800faf4684061dd41016da4141f9f4b7f"),
    ("3637798b", "2026-11-27T16:51:40+08:00", "2b49bb9b793313663b62f7c7571e83181e009aff64f0eb1185243a9da15c8279"),
    ("c3a8a542", "2026-11-28T01:01:33+08:00", "2b49bb9b793313663b62f7c7571e83181e009aff64f0eb1185243a9da15c8279"),
]


@pytest.mark.parametrize("today", [date(2026, 11, 28), date(2026, 11, 29), date(2030, 1, 1)])
@pytest.mark.parametrize("aid,gen,ph", REAL)
def test_real_evidence_still_passes(img, aid, gen, ph, today):
    ev = (f"本系统原创 AI 配图（自有来源，非转载）。模型=doubao-seedream-5-0-flash-260915；生成时间={gen}；"
          f"政策版本=2026-11-13.1；提示词哈希={ph}。已施加显式「AI生成」标识；禁止作为新闻现场实拍或真人肖像使用。")
    v = lc.audit_asset(_asset(img, ev, "perpetual"), ReviewConfig(), today=today)
    assert v.expired is False and v.structured_codes == [] and v.releases is True and v.expires_at == ""


# ======== 负责人 02:55 裁定①：分段后是新「键=值」时按独立字段走全套口径 ========
@pytest.mark.parametrize("state", ["no_ledger"])
@pytest.mark.parametrize("other_key", ["拍摄时间", "授权日期", "下载时间", "备注", "date", "生成時間", "сreated_at",
                                       "生成时间（北京时间）", "Published"])
# D-045 反转（D-059e，负责人 12-04 12:04 结构化封闭白名单）：原名 ``test_ruling1_next_kv_other_key_with_date_counts_as_expiry``，
# 原断言 ``v.expires_at == "2026-11-02" and _blocks(v)``。后一段键不在封闭的已知证明键集合内，前面的白名单日期
# 2026-11-01 也算到期日，最早到期日变为 2026-11-01 → 反转 expires_at（仍拦）。
def test_d059e_inverted_next_kv_other_key_with_date_both_dates_count(img, other_key, state):
    v = _audit(_asset(img, f"生成时间=2026-11-01；{other_key}=2026-11-02", state))
    assert v.expires_at == "2026-11-01" and _blocks(v)


@pytest.mark.parametrize("state", ["no_ledger"])
@pytest.mark.parametrize("exp_key", ["到期", "有效期至", "expires", "valid_until", "授权结束"])
# D-045 反转（D-059e，负责人 12-04 12:04 结构化封闭白名单）：原名 ``test_ruling1_next_kv_expiry_key_counts_as_expiry``，
# 原断言 ``v.expires_at == "2026-11-02" and _blocks(v)``；同上，前面的 2026-11-01 也算到期日 → 反转 expires_at（仍拦）。
def test_d059e_inverted_next_kv_expiry_key_both_dates_count(img, exp_key, state):
    v = _audit(_asset(img, f"生成时间=2026-11-01；{exp_key}=2026-11-02", state))
    assert v.expires_at == "2026-11-01" and _blocks(v)


@pytest.mark.parametrize("state", ["no_ledger"])
@pytest.mark.parametrize("tail", ["后失效", "前", " 当日到期", "号", ".1"])
# D-045 反转（D-059e，负责人 12-04 12:04 结构化封闭白名单）：原名 ``test_ruling1_next_kv_whitelisted_key_judged_by_tail_rule``，
# 原断言 ``v.expires_at == "2026-11-02" and _blocks(v)``；「发布日期」不是本系统证明键 → 前面的 2026-11-01 也算（仍拦）。
def test_d059e_inverted_next_kv_whitelisted_key_not_evidence_key_both_dates_count(img, tail, state):
    v = _audit(_asset(img, f"生成时间=2026-11-01；发布日期=2026-11-02{tail}", state))
    assert v.expires_at == "2026-11-01" and _blocks(v)


@pytest.mark.parametrize("state", STATES)
@pytest.mark.parametrize("tail", ["", " UTC", "T08:00:00+08:00", "（北京时间）"])
# D-045 反转（D-059e，负责人 12-04 12:04 结构化封闭白名单）：原名 ``test_ruling1_next_kv_whitelisted_key_legal_tail_passes``，
# 原断言 ``v.expired is False and v.structured_codes == []``。「发布日期」虽是白名单日期键，但不在本系统证明
# （build_evidence）的封闭键集合里，作为后续段使前面的 2026-11-01 算到期日 → 反转为拦。
def test_d059e_inverted_next_kv_non_evidence_whitelisted_key_blocks(img, tail, state):
    v = _audit(_asset(img, f"生成时间=2026-11-01；发布日期=2026-11-02{tail}；政策版本=2026-11-13.1", state))
    assert _blocks(v) and v.expires_at == "2026-11-01"


@pytest.mark.parametrize("state", STATES)
@pytest.mark.parametrize("tail", ["", " UTC", "T08:00:00+08:00", "（北京时间）"])
def test_d059e_next_kv_evidence_date_key_dup_blocks_d064(img, tail, state):
    """D-045 反转（D-064 第 4 项）：原名 test_d059e_next_kv_evidence_date_key_legal_tail_passes，原断言
    ``v.expired is False and v.structured_codes == []``（后续段换成封闭集合里的日期键「生成时间」，合法尾巴放行）。
    新口径：同一证明里「生成时间」键出现两次 → 按到期失败关闭。"""
    v = _audit(_asset(img, f"生成时间=2026-11-01；生成时间=2026-11-02{tail}；政策版本=2026-11-13.1", state))
    assert v.expired is True and v.releases is False


@pytest.mark.parametrize("state", STATES)
def test_ruling1_other_content_after_kv_chain_blocks(img, state):
    assert _blocks(_audit(_asset(img, "生成时间=2026-11-01；发布日期=2026-11-02，到期", state)))


# ======== 负责人 02:55 裁定②：「政策版本」窄例外的反例 ========
@pytest.mark.parametrize("state", STATES)
@pytest.mark.parametrize("key", [k for k in lc.NON_EXPIRY_KEYS if k != "政策版本"])
def test_ruling2_other_whitelisted_keys_with_dot_serial_block(img, key, state):
    assert _blocks(_audit(_asset(img, f"{key}=2026-11-01.1", state)))


@pytest.mark.parametrize("state", STATES)
@pytest.mark.parametrize("ev", ["政策版本=2026-11-01.1 08:00", "政策版本=2026-11-01.1T08:00:00", "政策版本=2026-11-01.1 0点",
                                "政策版本=2026-11-01.1 下午11点", "政策版本=2026-11-01.1 UTC", "政策版本=2026-11-01.1+08:00",
                                "政策版本=2026-11-01.1 GMT+8", "政策版本=2026-11-01.1（北京时间）", "政策版本=2026-11-01.1(北京时间)",
                                "政策版本=2026-11-01.1日", "政策版本=2026-11-01.1 abc", "政策版本=2026-11-01.1后失效",
                                "政策版本=2026-11-01.1 ", "政策版本=2026-11-01.1Z", "政策版本=2026-11-01.1.2",
                                "政策版本=2026-11-01.1，到期", "政策版本=2026-11-01.1；已施加AI标识"])
def test_ruling2_policy_version_dot_serial_then_anything_blocks(img, ev, state):
    assert _blocks(_audit(_asset(img, ev, state))), ev


@pytest.mark.parametrize("state", STATES)
@pytest.mark.parametrize("ev", ["政策版本=2026-11-01 08:00.1", "政策版本=2026-11-01T08:00:00.1",
                                "政策版本=2026-11-01T08:00:00.123+08:00", "政策版本=2026-11-01 0点.1", "政策版本=2026-11-01 UTC.1",
                                "政策版本=2026-11-01+08:00.1", "政策版本=2026-11-01（北京时间）.1", "政策版本=2026-11-01日.1",
                                "政策版本=2026-11-01 .1"])
def test_ruling2_policy_version_other_tail_then_dot_serial_blocks(img, ev, state):
    assert _blocks(_audit(_asset(img, ev, state))), ev


@pytest.mark.parametrize("state", STATES)
@pytest.mark.parametrize("digits", ["1234", "12345", "000000"])
def test_ruling2_policy_version_four_or_more_digits_block(img, digits, state):
    assert _blocks(_audit(_asset(img, f"政策版本=2026-11-01.{digits}", state)))


@pytest.mark.parametrize("state", STATES)
@pytest.mark.parametrize("ev", ["政策版本=2026-11-01.1", "政策版本=2026-11-01.12", "政策版本=2026-11-01.123",
                                "政策版本=2026-11-01.1；提示词哈希=abc", "政策 版本=2026-11-01.1"])
# D-059e：原参数「政策\u200b版本=2026-11-01.1」移到下面的反转用例（键名含不可见字符一律不匹配）。
def test_ruling2_policy_version_exact_form_passes(img, ev, state):
    v = _audit(_asset(img, ev, state))
    assert v.expired is False and v.structured_codes == []


@pytest.mark.parametrize("state", STATES)
@pytest.mark.parametrize("ev", ["政策\u200b版本=2026-11-01.1"])
# D-045 反转（D-059e，负责人 12-04 12:04 结构化封闭白名单）：该参数原属 ``test_ruling2_policy_version_exact_form_passes``，原断言
# ``v.expired is False and v.structured_codes == []``。键名含零宽字符不再先剥掉再比 → 反转为拦。
def test_d059e_inverted_policy_version_key_with_hidden_char_blocks(img, ev, state):
    assert _blocks(_audit(_asset(img, ev, state)))


@pytest.mark.parametrize("state", STATES)
@pytest.mark.parametrize("key", ["政策版本号", "政策版", "policy_version", "政策版本v", "政策 版本 号"])
def test_ruling2_near_policy_keys_with_dot_serial_block(img, key, state):
    assert _blocks(_audit(_asset(img, f"{key}=2026-11-01.1", state)))
