"""D-059b 第 1、2 项（负责人 01:53 授权）：到期判定改为反向白名单。

* evidence 里带键的日期默认都当到期日；只有键名规范化（NFKC、去零宽/软连字符、去空白、小写；
  同形字不转换）后完全等于明确的非到期键，才不当到期日。
* 反例：QA 报告（qa-cloud-7427a97-report.md）列出的 39 个键，原文照录，在 perpetual、未来日期、
  无台账三种情形下都必须拦。正例：网球（0d16f063）与滑雪（3637798b、c3a8a542）真实证明放行。
* 裸日期、区间、「前/到期」后缀维持严口径。
全部离线：不联网，素材文件在 tmp_path。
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

# 真实证明原文（d055p 演练库只读副本 media_assets.license_evidence，逐字）
REAL_EVIDENCE = {
    "tennis_0d16f063": ("本系统原创 AI 配图（自有来源，非转载）。模型=doubao-seedream-5-0-flash-260915；"
                        "生成时间=2026-11-27T17:10:56+08:00；政策版本=2026-11-13.1；提示词哈希="
                        "434124ee5b2d7c93b8d1b2029ecf422800faf4684061dd41016da4141f9f4b7f。"
                        "已施加显式「AI生成」标识；禁止作为新闻现场实拍或真人肖像使用。"),
    "ski_3637798b": ("本系统原创 AI 配图（自有来源，非转载）。模型=doubao-seedream-5-0-flash-260915；"
                     "生成时间=2026-11-27T16:51:40+08:00；政策版本=2026-11-13.1；提示词哈希="
                     "2b49bb9b793313663b62f7c7571e83181e009aff64f0eb1185243a9da15c8279。"
                     "已施加显式「AI生成」标识；禁止作为新闻现场实拍或真人肖像使用。"),
    "ski_c3a8a542": ("本系统原创 AI 配图（自有来源，非转载）。模型=doubao-seedream-5-0-flash-260915；"
                     "生成时间=2026-11-28T01:01:33+08:00；政策版本=2026-11-13.1；提示词哈希="
                     "2b49bb9b793313663b62f7c7571e83181e009aff64f0eb1185243a9da15c8279。"
                     "已施加显式「AI生成」标识；禁止作为新闻现场实拍或真人肖像使用。"),
}

# QA 报告第 50–53 行，39 个键，原文照录
QA_KEYS_ZH = ["授权结束", "授权结束日", "许可结束", "使用权结束", "结束日期", "结束时间", "停止使用", "不得晚于",
              "最晚使用", "最晚使用日", "授权期间", "许可终了", "终了日"]
QA_KEYS_TRAD_JA = ["授權結束", "過期時間", "屆滿", "終止日", "有効期間"]
QA_KEYS_EN = ["license_end", "licence_end", "end", "ends", "ends_at", "exp", "exp_date", "good_till", "till",
              "terminate", "terminates", "lapse", "lapses_on", "sunset", "use by", "not after", "notAfter"]
QA_KEYS_INVISIBLE = ["exp\u200bires", "到\u200b期", "ex\u00adpires", "\u0435xpires"]
QA_KEYS = QA_KEYS_ZH + QA_KEYS_TRAD_JA + QA_KEYS_EN + QA_KEYS_INVISIBLE

AUTHORIZED_NON_EXPIRY = ["生成时间", "生成日期", "创建时间", "创建日期", "采集时间", "抓取时间", "发布时间", "发布日期",
                         "上传时间", "记录时间", "签署日期", "授权开始", "生效日期", "起始日期", "generated_at",
                         "created_at", "captured_at", "fetched_at", "published_at", "uploaded_at", "recorded_at",
                         "signed_at", "valid_from", "start_date", "effective_date"]
SYSTEM_NON_EXPIRY = ["政策版本"]   # ai_illustration.build_evidence 实际使用；值为 POLICY_VERSION「2026-11-13.1」

SEPS = ["=", "：", " ", "", "为"]
PAST_DATES = ["2026-11-01", "2026/11/01", "2026年11月1日", "2026.11.01", "2026-11-01T08:00:00+08:00"]
STATES = ["perpetual", "future", "no_ledger"]


@pytest.fixture
def img(tmp_path):
    p = tmp_path / "a.png"
    p.write_bytes(b"\x89PNG\r\n\x1a\n" + b"d59b" * 64)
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


def _ev(key, sep, date_text):
    return f"本系统原创 AI 配图（自有来源，非转载）；{key}{sep}{date_text}；已施加AI标识"


# D-059c：白名单键值到此结束（END）或后接新的「键=值」（KV）——放行正例用
_EV_TAILS = {"END": "", "KV": "；提示词哈希=abc"}


def _ev_ok(key, sep, date_text, tail):
    return f"本系统原创 AI 配图（自有来源，非转载）；{key}{sep}{date_text}{_EV_TAILS[tail]}"


def test_qa_key_list_is_39_and_verbatim():
    assert len(QA_KEYS) == 39 and len(set(QA_KEYS)) == 39
    assert "\u0435" in QA_KEYS_INVISIBLE[3] and QA_KEYS_INVISIBLE[3][1:] == "xpires"   # 西里尔 е


# ---------------- 反例：39 个键 × 分隔 × 日期写法 × 三种情形，全部拦 ----------------
@pytest.mark.parametrize("state", STATES)
@pytest.mark.parametrize("date_text", PAST_DATES)
@pytest.mark.parametrize("sep", SEPS)
@pytest.mark.parametrize("key", QA_KEYS)
def test_qa_expiry_key_past_date_blocks(img, key, sep, date_text, state):
    v = _audit(_asset(img, _ev(key, sep, date_text), state))
    assert v.expired is True and v.releases is False
    assert v.expires_at == "2026-11-01"


@pytest.mark.parametrize("key", QA_KEYS)
def test_qa_expiry_key_typical_repro_blocks(img, key):
    # QA 典型复现：授权结束=2026-11-01，结构化 perpetual → 必须拦（7427a97 上 releases=True）
    v = _audit(_asset(img, f"本系统原创 AI 配图（自有来源，非转载）；{key}=2026-11-01；已施加AI标识", "perpetual"))
    assert v.releases is False and v.expired is True
    assert "IMG_LICENSE_TERM_UNKNOWN" in v.structured_codes


@pytest.mark.parametrize("state", ["perpetual", "future"])
@pytest.mark.parametrize("key", QA_KEYS)
def test_qa_expiry_key_future_date_contradicts_structured(img, key, state):
    # 证明里的到期日（未来）与结构化 perpetual / 2027-12-31 不一致 → 矛盾，失败关闭
    v = _audit(_asset(img, _ev(key, "=", "2028-06-30"), state))
    assert v.releases is False and "IMG_LICENSE_TERM_UNKNOWN" in v.structured_codes


@pytest.mark.parametrize("key", ["授权结束", "end", "\u0435xpires", "到\u200b期"])
def test_check_reports_license_expired_for_qa_keys(img, key):
    from test_content_quality import article_draft, make_ctx
    res = lc.check(make_ctx(article_draft(), assets=[_asset(img, _ev(key, "=", "2026-11-01"), "perpetual")],
                            media_required=True), today=TODAY)
    assert "LICENSE_EXPIRED" in {f.code for f in res.findings}


# ---------------- 正例：白名单键放行 ----------------
@pytest.mark.parametrize("state", STATES)
@pytest.mark.parametrize("date_text", PAST_DATES)
@pytest.mark.parametrize("sep", SEPS)
@pytest.mark.parametrize("key", AUTHORIZED_NON_EXPIRY + SYSTEM_NON_EXPIRY)
# D-045 反转（D-059c，负责人 02:33）：原名 ``test_whitelisted_non_expiry_key_past_date_passes``，原断言
# ``expired is False and structured_codes == []``（有台账时 releases is True）。_ev 在白名单键日期后以
# 「；已施加AI标识」接续（非「键=值」），D-059c 起分段接续一律算到期 → 断言反转为拦。
# 值到此结束或后接新「键=值」的放行断言见 test_d059c_whitelisted_non_expiry_key_value_ends_passes。
def test_d059c_inverted_whitelisted_key_date_then_free_text_segment_blocks(img, key, sep, date_text, state):
    v = _audit(_asset(img, _ev(key, sep, date_text), state))
    assert v.expired is True and v.releases is False


@pytest.mark.parametrize("tail", sorted(_EV_TAILS))
@pytest.mark.parametrize("state", STATES)
@pytest.mark.parametrize("date_text", PAST_DATES)
@pytest.mark.parametrize("sep", SEPS)
@pytest.mark.parametrize("key", AUTHORIZED_NON_EXPIRY + SYSTEM_NON_EXPIRY)
def test_d059c_whitelisted_non_expiry_key_value_ends_passes(img, key, sep, date_text, state, tail):
    v = _audit(_asset(img, _ev_ok(key, sep, date_text, tail), state))
    assert v.expired is False and v.structured_codes == []
    if state != "no_ledger":
        assert v.releases is True


def test_whitelist_constants_exactly_authorized_plus_system():
    assert tuple(lc.NON_EXPIRY_KEYS_AUTHORIZED) == tuple(AUTHORIZED_NON_EXPIRY)
    assert tuple(lc.NON_EXPIRY_KEYS_SYSTEM) == tuple(SYSTEM_NON_EXPIRY)
    assert lc.NON_EXPIRY_KEYS == frozenset(AUTHORIZED_NON_EXPIRY + SYSTEM_NON_EXPIRY)


@pytest.mark.parametrize("name", sorted(REAL_EVIDENCE))
@pytest.mark.parametrize("today", [date(2026, 11, 28), date(2026, 11, 29), date(2030, 1, 1)])
def test_real_tennis_and_ski_evidence_pass(img, name, today):
    v = lc.audit_asset(_asset(img, REAL_EVIDENCE[name], "perpetual"), ReviewConfig(), today=today)
    assert v.expired is False and v.structured_codes == [] and v.releases is True and v.expires_at == ""


@pytest.mark.parametrize("name", sorted(REAL_EVIDENCE))
def test_check_no_license_expired_for_real_evidence(img, name):
    from test_content_quality import article_draft, make_ctx
    res = lc.check(make_ctx(article_draft(), assets=[_asset(img, REAL_EVIDENCE[name], "perpetual")],
                            media_required=True), today=TODAY)
    assert "LICENSE_EXPIRED" not in {f.code for f in res.findings}


# ---------------- 规范化 ----------------
@pytest.mark.parametrize("key", ["生\u200b成时间", "生成\u00ad时间", "created\u200c_at", "\ufeffgenerated_at",
                                 "ＣＲＥＡＴＥＤ＿ＡＴ", "Created_At", "PUBLISHED_AT", "生成 时间", "valid\u2060_from",
                                 "start_date\u200d", "ｓｉｇｎｅｄ＿ａｔ", "Effective_Date"])
@pytest.mark.parametrize("state", STATES)
# D-045 反转（D-059c）：原名 ``test_normalized_whitelist_variants_pass``，原断言 ``expired is False and
# structured_codes == []``；_ev 的「；已施加AI标识」分段接续自 D-059c 起算到期 → 反转为拦。
# 值到此结束或后接「键=值」的规范化变体放行见 test_d059c_normalized_whitelist_variants_value_ends_pass。
def test_d059c_inverted_normalized_whitelist_variants_then_free_text_block(img, key, state):
    v = _audit(_asset(img, _ev(key, "=", "2026-11-01"), state))
    assert v.expired is True and v.releases is False


@pytest.mark.parametrize("key", ["ＣＲＥＡＴＥＤ＿ＡＴ", "Created_At", "PUBLISHED_AT", "生成 时间",
                                 "ｓｉｇｎｅｄ＿ａｔ", "Effective_Date"])
@pytest.mark.parametrize("tail", sorted(_EV_TAILS))
@pytest.mark.parametrize("state", STATES)
# D-059e：原参数中含不可见字符的 6 个键（生\u200b成时间、生成\u00ad时间、created\u200c_at、\ufeffgenerated_at、
# valid\u2060_from、start_date\u200d）移到下面的反转用例。
def test_d059c_normalized_whitelist_variants_value_ends_pass(img, key, state, tail):
    v = _audit(_asset(img, _ev_ok(key, "=", "2026-11-01", tail), state))
    assert v.expired is False and v.structured_codes == []


@pytest.mark.parametrize("key", ["生\u200b成时间", "生成\u00ad时间", "created\u200c_at", "\ufeffgenerated_at",
                                 "valid\u2060_from", "start_date\u200d"])
@pytest.mark.parametrize("tail", sorted(_EV_TAILS))
@pytest.mark.parametrize("state", STATES)
# D-045 反转（D-059e，负责人 12-04 12:04 结构化封闭白名单）：这些参数原属 ``test_d059c_normalized_whitelist_variants_value_ends_pass``，
# 原断言 ``v.expired is False and v.structured_codes == []``。键名含不可见字符（Cf）不再先剥掉再比，一律不匹配 → 反转为拦。
def test_d059e_inverted_whitelist_key_with_hidden_char_blocks(img, key, state, tail):
    v = _audit(_asset(img, _ev_ok(key, "=", "2026-11-01", tail), state))
    assert v.expired is True and v.releases is False


@pytest.mark.parametrize("key", ["\u0441reated_at", "g\u0435nerated_at", "\u0440ublished_at", "valid_fr\u043em",
                                 "start_d\u0430te",                                    # 西里尔同形字不转换
                                 "生成时间（北京时间）", "Published", "created", "generated", "生成时", "生成时间段",
                                 "非生成时间", "valid_from_end", "start", "授权开始结束", "date"])
@pytest.mark.parametrize("state", STATES)
def test_non_matching_keys_block(img, key, state):
    v = _audit(_asset(img, _ev(key, "=", "2026-11-01"), state))
    assert v.expired is True and v.releases is False


@pytest.mark.parametrize("ev", ["生成时间=2026-11-01前有效", "generated_at=2026-11-01到期",
                                "生成时间=2026-11-01前"])
@pytest.mark.parametrize("state", STATES)
def test_whitelisted_key_with_expiry_suffix_still_blocks(img, ev, state):
    v = _audit(_asset(img, ev, state))
    assert v.expired is True and v.releases is False


# ---------------- 裸日期 / 区间 / 后缀：维持严口径 ----------------
@pytest.mark.parametrize("ev", ["2026-11-01", "本素材 2026-11-01", "2026-11-01前有效", "2026-11-01到期",
                                "授权使用至2026-11-01为止", "有效期：2025-01-01至2026-11-01",
                                "2025-01-01—2026-11-01"])
@pytest.mark.parametrize("state", STATES)
def test_bare_range_suffix_dates_still_block(img, ev, state):
    v = _audit(_asset(img, ev, state))
    assert v.expired is True and v.releases is False


@pytest.mark.parametrize("state", STATES)
def test_whitelisted_date_does_not_mask_later_expiry(img, state):
    ev = "生成时间=2027-12-31；授权结束=2026-11-01"
    v = _audit(_asset(img, ev, state))
    assert v.expired is True and v.releases is False and v.expires_at == "2026-11-01"


# ---------------- D-059b 差分发现：日期尾巴（日 / 时刻 / 时区）后面的到期后缀也要认 ----------------
@pytest.mark.parametrize("ev", ["生成时间=2026年11月1日前", "generated_at=2026-11-01T08:00:00+08:00到期",
                                "生成时间=2026-11-01 08:00前", "生成时间=2026-11-01T08:00:00Z 到期",
                                "生成时间=2026年11月1日10时5分前", "生成时间=2026年11月1日10时5分30秒到期",
                                "created_at=2026-11-01T08:00:00.123+0800前", "生成时间=２０２６－１１－０１前",
                                "政策版本=2026-11-01为止", "valid_from=2026/11/01 失效"])
@pytest.mark.parametrize("state", STATES)
def test_whitelisted_key_date_tail_then_expiry_suffix_blocks(img, ev, state):
    v = _audit(_asset(img, ev, state))
    assert v.expired is True and v.releases is False


@pytest.mark.parametrize("ev", ["生成时间=2026-11-01T08:00:00+08:00", "生成时间=2026年11月1日", "created_at=2026-11-01 08:00",
                                "生成时间=2026-11-01T08:00:00Z", "生成时间=2026年11月1日10时5分"])
@pytest.mark.parametrize("state", STATES)
def test_whitelisted_key_date_tail_without_suffix_passes(img, ev, state):
    v = _audit(_asset(img, ev, state))
    assert v.expired is False and v.structured_codes == []
