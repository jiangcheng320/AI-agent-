"""D-059 第 1 项（负责人 00:58 授权）：license_checker 到期判定。

* 到期只看结构化 license_valid_until，或 license_evidence 里明确是到期/有效期类键的日期；
  生成时间、采集时间、发布时间等其他日期不得当作到期日（d055p 网球篇 0d16f063 误报 LICENSE_EXPIRED）。
* 不放宽：结构化已过、证明里到期键已过、结构化与证明矛盾、结构化缺失/无法解析，仍失败关闭；
  中英文、全角、大小写键变体都认；裸日期（没有任何键）按更严一侧仍算到期日。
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
TENNIS_EVIDENCE = ("本系统原创 AI 配图（自有来源，非转载）。模型=doubao-seedream-5-0-flash-260915；"
                   "生成时间=2026-11-27T17:10:56+08:00；政策版本=2026-11-13.1；提示词哈希=434124ee5b2d7c93b8d1b2029ecf4228"
                   "00faf4684061dd41016da4141f9f4b7f。已施加显式「AI生成」标识；禁止作为新闻现场实拍或真人肖像使用。")
RESTRICT = "必须保留「配图由AI生成」标识；不得作为新闻现场实拍或真人肖像使用"


@pytest.fixture
def img(tmp_path):
    p = tmp_path / "a.png"
    p.write_bytes(b"\x89PNG\r\n\x1a\n" + b"d059" * 64)
    return p


def _asset(img, *, evidence=TENNIS_EVIDENCE, valid_until="perpetual", restrictions=RESTRICT,
           structured=True):
    d = dict(
        asset_id="0d16f063dfee4dd5b3726995d4e330b3", trend_id="a13c441ba5524db9aafc1f0279b0725e",
        source_url="ai-illustration://local/x", local_path=str(img), media_type="image",
        sha256=hashlib.sha256(img.read_bytes()).hexdigest(), content_type="image/png",
        download_status="DOWNLOADED", rights_status="owned", license_evidence=evidence,
        usage_restrictions=restrictions, verification_status="VERIFIED", payload_json="{}",
    )
    if structured:
        d.update(rights_holder="本系统原创AI配图", license_type="non_exclusive", license_source="platform_terms",
                 license_document_path=None, license_document_sha256=None, license_valid_from="2026-11-27",
                 license_valid_until=valid_until, license_territory="cn",
                 allowed_uses='["editorial", "publish", "commercial", "adapt"]', attribution_required=1,
                 attribution_text="配图由AI生成", portrait_rights_status="none_applicable")
    return SimpleNamespace(**d)


def _audit(a, today=TODAY):
    return lc.audit_asset(a, ReviewConfig(), today=today)


# ---------------- 复现样例：网球篇 0d16f063 ----------------
@pytest.mark.parametrize("today", [date(2026, 11, 28), date(2026, 11, 29), date(2030, 1, 1)])
def test_tennis_asset_perpetual_generation_time_not_expiry(img, today):
    v = _audit(_asset(img), today)
    assert v.expired is False and v.structured_codes == [] and v.releases is True
    assert v.expires_at == ""


# ---------------- 正例：非到期类日期不当到期日 ----------------
# D-059b（负责人 01:53）：口径反转为「带键日期默认当到期日，仅规范化后完全等于明确非到期键才排除」。
# 下列键仍在非到期白名单内（授权 25 个 + 系统自产「政策版本」），原断言不变：
NON_EXPIRY_KEYS = ["生成时间", "采集时间", "发布时间", "签署日期",
                   "政策版本", "created_at", "generated_at", "CAPTURED_AT",
                   "ｇｅｎｅｒａｔｅｄ＿ａｔ"]
# D-045 反转（D-059b）：以下 7 个键原在 D-059 的 NON_EXPIRY_KEYS 中、断言「不当到期日」；
# 它们不在负责人授权的非到期键清单内（或规范化后不完全相等：Published≠published_at、
# 「生成时间（北京时间）」带后缀），新口径下按到期日处理，断言反转为「拦」，见 test_d059b_inverted_former_non_expiry_keyed_past_date_blocks。
D059B_INVERTED_FORMER_NON_EXPIRY_KEYS = ["拍摄时间", "授权日期", "下载时间", "入库时间", "更新时间", "Published",
                                         "生成时间（北京时间）"]


# D-045 反转（D-059c，负责人 02:33）：原名 ``test_non_expiry_keyed_past_date_not_expiry``，原断言
# ``expired is False``（有台账时 ``structured_codes == [] and releases is True``）。该证明在白名单键日期之后以
# 「；已加 AI 标识」接续——不是新的「键=值」；D-059c 起分段接续内容一律按到期日处理，断言反转为拦。
# 白名单键值到此结束（或后接新「键=值」）的放行断言见 test_d059c_non_expiry_keyed_past_date_value_ends_passes。
@pytest.mark.parametrize("sep", ["=", "：", ":", " "])
@pytest.mark.parametrize("key", NON_EXPIRY_KEYS)
@pytest.mark.parametrize("structured", [True, False])
def test_d059c_inverted_non_expiry_keyed_date_then_free_text_segment_blocks(img, key, sep, structured):
    ev = f"自有 AI 配图；{key}{sep}2020-01-01T08:00:00+08:00；已加 AI 标识"
    v = _audit(_asset(img, evidence=ev, structured=structured))
    assert v.expired is True and v.releases is False


@pytest.mark.parametrize("tail", ["", "；提示词哈希=abc"])
@pytest.mark.parametrize("sep", ["=", "：", ":", " "])
@pytest.mark.parametrize("key", NON_EXPIRY_KEYS)
@pytest.mark.parametrize("structured", [True, False])
def test_d059c_non_expiry_keyed_past_date_free_text_preamble_blocks_d059f(img, key, sep, structured, tail):
    # D-045 反转（D-059f N4）：原名 test_d059c_non_expiry_keyed_past_date_value_ends_passes，
    # 原断言：v.expired is False（structured 时 structured_codes == [] 且 releases is True）。
    # 新口径：日期之前的「自有 AI 配图」是自由文本段（日期前也查）→ 该日期按到期处理，2020-01-01 已过 → 拦。
    ev = f"自有 AI 配图；{key}{sep}2020-01-01T08:00:00+08:00{tail}"
    v = _audit(_asset(img, evidence=ev, structured=structured))
    assert v.expired is True and v.releases is False


@pytest.mark.parametrize("tail", ["", "；提示词哈希=abc"])
@pytest.mark.parametrize("sep", ["=", "：", ":", " "])
@pytest.mark.parametrize("key", NON_EXPIRY_KEYS)
@pytest.mark.parametrize("structured", [True, False])
def test_d059c_non_expiry_keyed_past_date_system_header_passes_d059f(img, key, sep, structured, tail):
    # D-059f：上例的正向对照——前面换成系统首句原文仍放行。
    ev = f"本系统原创 AI 配图（自有来源，非转载）。{key}{sep}2020-01-01T08:00:00+08:00{tail}"
    v = _audit(_asset(img, evidence=ev, structured=structured))
    assert v.expired is False
    if structured:
        assert v.structured_codes == [] and v.releases is True


# D-045 反转（D-059b）：原 test_non_expiry_keyed_past_date_not_expiry 对上列 7 个键断言 expired is False / releases is True；
# 新口径（反向白名单）下这些键的日期当到期日，2020-01-01 已过 → 拦。用例数不变（7 键 × 4 分隔 × 2）。
@pytest.mark.parametrize("sep", ["=", "：", ":", " "])
@pytest.mark.parametrize("key", D059B_INVERTED_FORMER_NON_EXPIRY_KEYS)
@pytest.mark.parametrize("structured", [True, False])
def test_d059b_inverted_former_non_expiry_keyed_past_date_blocks(img, key, sep, structured):
    ev = f"自有 AI 配图；{key}{sep}2020-01-01T08:00:00+08:00；已加 AI 标识"
    v = _audit(_asset(img, evidence=ev, structured=structured))
    assert v.expired is True and v.releases is False


@pytest.mark.parametrize("ev", [
    "有效期：永久；生成时间=2020-01-01", "valid_until=perpetual；generated_at=2020-01-01",
    "授权书，有效期至 2027-12-31；生成时间=2020-01-01",
])
def test_perpetual_word_or_future_expiry_free_text_blocks_d059f(img, ev):
    # D-045 反转（D-059f N4）：原名 test_perpetual_word_or_matching_future_expiry_passes，
    # 原断言：v.expired is False and v.structured_codes == [] and v.releases is True。
    # 新口径：「有效期：永久」「valid_until=perpetual」「授权书，有效期至…」都不是封闭已知段（日期之前也查）→
    # 生成时间 2020-01-01 按到期处理 → 拦。
    vu = "2027-12-31" if "2027" in ev else "perpetual"
    v = _audit(_asset(img, evidence=ev, valid_until=vu))
    assert v.expired is True and v.releases is False


def test_future_structured_expiry_passes(img):
    v = _audit(_asset(img, valid_until="2027-12-31"))
    assert v.expired is False and v.releases is True and v.expires_at == "2027-12-31"


def test_unstructured_future_expiry_key_with_past_generation_time_blocks_d059f(img):
    # D-045 反转（D-059f N4）：原名 test_unstructured_future_expiry_key_with_past_generation_time，
    # 原断言：v.expired is False and v.expires_at == "2027-12-31"。
    # 新口径：生成时间之前的「有效期至 2027-12-31」段不是已知证明段 → 生成时间 2020-01-01 也按到期处理 → 拦。
    v = _audit(_asset(img, evidence="有效期至 2027-12-31；生成时间=2020-01-01", structured=False))
    assert v.expired is True


# ---------------- 反例：仍失败关闭 ----------------
def test_structured_past_expiry_blocks(img):
    v = _audit(_asset(img, valid_until="2026-11-27"))
    assert v.expired is True and v.releases is False
    assert "IMG_LICENSE_EXPIRED" in v.structured_codes


@pytest.mark.parametrize("vu", ["", "待定", "2026-13-40", "next year"])
def test_structured_missing_or_unparseable_blocks(img, vu):
    v = _audit(_asset(img, valid_until=vu))
    assert v.releases is False and "IMG_LICENSE_TERM_UNKNOWN" in v.structured_codes


EXPIRY_KEYS = ["到期", "到期日", "到期日期", "到期时间", "有效期", "有效期至", "有效至", "有效期限", "截止日期", "期限至",
               "授权至", "失效日期", "届满日", "valid_until", "Valid Until", "VALID_UNTIL", "validUntil", "valid-until",
               "expires", "Expires", "EXPIRES_AT", "expiry_date", "Expiration Date", "ｖａｌｉｄ＿ｕｎｔｉｌ",
               "ＥＸＰＩＲＥＳ", "到期日（全角）", "license_valid_until", "end_date"]


@pytest.mark.parametrize("sep", ["=", "：", ":", " ", ""])
@pytest.mark.parametrize("key", EXPIRY_KEYS)
def test_evidence_expiry_key_past_blocks_unstructured(img, key, sep):
    ev = f"自有 AI 配图；生成时间=2027-12-31；{key}{sep}2026-11-27"
    v = _audit(_asset(img, evidence=ev, structured=False))
    assert v.expired is True and v.releases is False and v.expires_at == "2026-11-27"


@pytest.mark.parametrize("key", EXPIRY_KEYS)
def test_evidence_expiry_key_past_blocks_even_if_perpetual(img, key):
    v = _audit(_asset(img, evidence=TENNIS_EVIDENCE + f"{key}=2026-11-27。"))
    assert v.expired is True and v.releases is False
    assert "IMG_LICENSE_TERM_UNKNOWN" in v.structured_codes      # perpetual 与证明到期日矛盾


@pytest.mark.parametrize("date_text", ["2026/11/27", "2026年11月27日", "2026.11.27", "２０２６－１１－２７",
                                       "2026-11-27T23:59:59+08:00"])
def test_evidence_expiry_date_formats_block(img, date_text):
    v = _audit(_asset(img, evidence=f"有效期至：{date_text}", structured=False))
    assert v.expired is True


@pytest.mark.parametrize("ev", ["2026-11-27前有效", "2026-11-27到期", "授权使用至2026-11-27为止",
                                "有效期：2025-01-01至2026-11-27", "2026-11-27"])
def test_suffix_range_and_bare_dates_still_block(img, ev):
    v = _audit(_asset(img, evidence=ev, structured=False))
    assert v.expired is True and v.releases is False


@pytest.mark.parametrize("ev", ["有效期至 2027-12-31", "expires: 2026-11-28"])
def test_perpetual_contradicted_by_future_evidence_expiry_blocks(img, ev):
    v = _audit(_asset(img, evidence=ev))
    assert v.expired is False and v.releases is False
    assert "IMG_LICENSE_TERM_UNKNOWN" in v.structured_codes


def test_structured_and_evidence_expiry_mismatch_blocks(img):
    v = _audit(_asset(img, evidence="有效期至 2028-06-30", valid_until="2027-12-31"))
    assert v.releases is False and "IMG_LICENSE_TERM_UNKNOWN" in v.structured_codes


def test_structured_future_does_not_erase_past_evidence_expiry(img):
    v = _audit(_asset(img, evidence="合同编号 A-001，期限至 2020-01-01", valid_until="2027-12-31"))
    assert v.expired is True and v.releases is False


def test_structured_future_does_not_erase_past_restriction_date(img):
    v = _audit(_asset(img, restrictions="期限至 2020-01-01", valid_until="2027-12-31"))
    assert v.expired is True and v.releases is False


def test_restrictions_any_date_still_counts(img):
    v = _audit(_asset(img, restrictions="生成时间 2020-01-01", structured=False))
    assert v.expired is True      # usage_restrictions 口径未改：仍取第一个日期


# ---------------- check()：复审落地的 finding ----------------
def _check_codes(asset):
    from test_content_quality import article_draft, make_ctx   # 复用既有夹具构造真实 ReviewContext
    res = lc.check(make_ctx(article_draft(), assets=[asset], media_required=True), today=TODAY)
    return {f.code for f in res.findings}


def test_check_no_license_expired_for_tennis(img):
    assert "LICENSE_EXPIRED" not in _check_codes(_asset(img))


def test_check_license_expired_for_evidence_expiry_key(img):
    assert "LICENSE_EXPIRED" in _check_codes(_asset(img, evidence="自有；到期=2026-11-27", structured=False))
