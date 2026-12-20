"""D-059e（负责人 12-04 12:04）：结构化封闭白名单——词表不再给放行，只追加拦截。

白名单键日期除 D-059d 合法尾巴外，同一字段里其后每一段都必须是「已知证明键=合法值」（键 NFKC 后逐字相等：
模型、生成时间、政策版本、提示词哈希，取自 ttauto/media/ai_illustration.py build_evidence）或本系统固定句
（「已施加显式「AI生成」标识」「禁止作为新闻现场实拍或真人肖像使用」），否则该日期算到期日。
本文件把 QA 报告 qa-cloud-d971c62-report_r2.md 第 2 项 N1–N3 的每一种写法都做成必须拦的反例（含放在键名里的混淆），
并断言三份真实证明在 11-28、11-29、12-04、2030-01-01 仍放行。每例 3 种情形；全部离线，素材文件在 tmp_path。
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
SHA = "434124ee5b2d7c93b8d1b2029ecf422800faf4684061dd41016da4141f9f4b7f"
MODEL = "doubao-seedream-5-0-flash-260915"
TAIL = "已施加显式「AI生成」标识；禁止作为新闻现场实拍或真人肖像使用。"


def _proof(gen):
    return ("本系统原创 AI 配图（自有来源，非转载）。"
            f"模型={MODEL}；生成时间={gen}；政策版本=2026-11-13.1；提示词哈希={SHA}。" + TAIL)


# 三份真实证明（d055p 只读副本 036fcfa0… 中 0d16f063 网球、3637798b 滑雪旧图、c3a8a542 滑雪现图，逐字）
REAL = {
    "0d16f063": _proof("2026-11-27T17:10:56+08:00"),
    "3637798b": _proof("2026-11-27T16:51:40+08:00").replace(SHA, "2b49bb9b793313663b62f7c7571e83181e009aff64f0eb1185243a9da15c8279"),
    "c3a8a542": _proof("2026-11-28T01:01:33+08:00").replace(SHA, "2b49bb9b793313663b62f7c7571e83181e009aff64f0eb1185243a9da15c8279"),
}

# N1：QA 列出的全部词
N1_WORDS = ["逾期", "超期", "失効", "満了", "无效", "失去效力", "不再有效", "撤销", "吊销", "收回授权", "取消授权",
            "下架", "禁用", "勿用", "不可使用", "不能使用", "不可再用", "为止", "到此为止", "过时", "限期",
            "过后不可用", "届时下线", "void", "revoke", "revoked", "cease", "EOL", "retire", "stop using",
            "do not use after", "no longer", "obsolete"]
# N2：混淆写法（小型大写、组合附加符、插标点、列表外不可见字符、未映射形近字）
N2_WORDS = ["ᴇxᴘɪʀᴇs", "ex\u0301pires", "e\u0300nd", "到·期", "到_期", "到-期", "到/期", "到*期", "过~期",
            "到\u180b期", "到\u034f期", "到\u2061期", "到\U000e0020期", "ex\u180bpires", "ex\u2061pires",
            "ехрігеѕ", "ԑnd", "ꞓxpires"]
# N3：只靠键名
N3_KEYS = ["到·期", "过_期", "ᴇxᴘ", "逾期日", "失効日", "到\u034f期"]
# 放在已知键名里的混淆（不可见/组合/同形/标点/大小写/空白内插）
OBF_KNOWN_KEYS = ["模\u034f型", "模\u200b型", "模\u2061型", "模\U000e0020型", "生成\u200b时间", "生成\u00ad时间",
                  "生成\u180b时间", "政策\u034f版本", "提示词\u2061哈希", "提示词哈\u0301希", "提示词·哈希", "提示词_哈希",
                  "模 型", "ᴍodel", "model", "MODEL", "提示词哈希值", "提示词", "说明", "备注"]
BASES = ["生成时间=2026-11-01", "政策版本=2026-11-13.1", "generated_at=2026-11-01T08:00:00+08:00",
         "本系统原创 AI 配图（自有来源，非转载）。模型=gpt-4；生成时间=2026-11-01"]


@pytest.fixture
def img(tmp_path):
    p = tmp_path / "a.png"
    p.write_bytes(b"\x89PNG\r\n\x1a\n" + b"d59e" * 64)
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


def _passes(v):
    return v.expired is False and v.releases is True


def _forms(x):
    """一个词/写法放进白名单日期之后的各种位置。"""
    return [
        f"；备注={x}", f"；备注=2026-12-01后{x}", f"；提示词哈希=abc；{x}", f"；提示词哈希={SHA}；{x}", f"；{x}",
        f"；政策版本=2026-11-13.1；{x}", f"；模型={x}", f"；提示词哈希={x}", f"；说明={x}", f"；提示词={x}",
        f"。{TAIL}{x}", f"；{x}=1",
    ]


N1_CASES = [(b, f) for w in N1_WORDS for b in BASES[:2] for f in _forms(w)]
N2_CASES = [(b, f) for w in N2_WORDS for b in BASES[:2] for f in _forms(w)]
N3_CASES = [(b, f"；{k}={v}") for k in N3_KEYS for b in BASES for v in ("x", "2026-12-01", "2099-01-01", "")]
OBF_CASES = [(b, f"；{k}={v}") for k in OBF_KNOWN_KEYS for b in BASES
             for v in ("gpt-4", SHA, "2026-11-27T17:10:56+08:00", "2026-11-13.1", "")]


@pytest.mark.parametrize("state", STATES)
@pytest.mark.parametrize("base,form", N1_CASES)
def test_d059e_n1_word_list_gap_blocks(img, base, form, state):
    assert _blocks(_audit(_asset(img, base + form, state)))


@pytest.mark.parametrize("state", STATES)
@pytest.mark.parametrize("base,form", N2_CASES)
def test_d059e_n2_obfuscated_words_block(img, base, form, state):
    assert _blocks(_audit(_asset(img, base + form, state)))


@pytest.mark.parametrize("state", STATES)
@pytest.mark.parametrize("base,form", N3_CASES)
def test_d059e_n3_key_name_only_blocks(img, base, form, state):
    assert _blocks(_audit(_asset(img, base + form, state)))


@pytest.mark.parametrize("state", STATES)
@pytest.mark.parametrize("base,form", OBF_CASES)
def test_d059e_obfuscated_or_unknown_key_name_blocks(img, base, form, state):
    assert _blocks(_audit(_asset(img, base + form, state)))


@pytest.mark.parametrize("state", STATES)
@pytest.mark.parametrize("key", N3_KEYS + ["生成\u200b时间", "生成\u00ad时间", "生成\u034f时间", "generated\u200b_at",
                                         "政策\u2061版本", "生成\U000e0020时间", "生成時間"])
def test_d059e_hidden_or_obfuscated_whitelisted_date_key_blocks(img, key, state):
    assert _blocks(_audit(_asset(img, f"{key}=2026-11-01", state)))


@pytest.mark.parametrize("state", STATES)
@pytest.mark.parametrize("ev", [
    "生成时间=2026-11-01；复核日期=2099-01-01；生成时间当日即到期",
    "生成时间=2026-11-01；备注=参考2099.1.1；该日到期",
    "生成时间=2026-11-01；模型=doubao-end-v2",            # 偏严误拦：负责人接受（模型仍过词表）
    "生成时间=2026-11-01；模型=valid-until",
    "生成时间=2026-11-01；模型=e-x-p-i-r-e-s",
    "生成时间=2026-11-01；模型=gpt 4",
    "生成时间=2026-11-01；模型=模型甲",
    "生成时间=2026-11-01；模型=gpt-2026-12-01",
    "生成时间=2026-11-01；提示词哈希=ABC",
    "生成时间=2026-11-01；提示词哈希=abcg",
    "生成时间=2026-11-01；提示词哈希=" + "a" * 129,
    "生成时间=2026-11-01；提示词哈希=" + SHA.upper(),
    "生成时间=2026-11-01；生成时间=永久",
    "生成时间=2026-11-01；生成时间=2099-01-01到期后作废",
    "生成时间=2026-11-01；政策版本=2026-11-13.1.2",
    "生成时间=2026-11-01；生成时间：2026-11-02",
    "生成时间=2026-11-01；生成时间 =2026-11-02",
    "生成时间=2026-11-01；模型=gpt-4=x",
    "生成时间=2026-11-01。已施加显式「AI生成」标识。",
    "生成时间=2026-11-01。已施加显式AI生成标识",
    "生成时间=2026-11-01；禁止作为新闻现场实拍或真人肖像使用，到期",
    "生成时间=2026-11-01；本系统原创 AI 配图（自有来源，非转载）",
    _proof("2026-11-27T17:10:56+08:00") + "备注=x",
    _proof("2026-11-27T17:10:56+08:00") + "到期",
])
def test_d059e_structural_counterexamples_block(img, ev, state):
    assert _blocks(_audit(_asset(img, ev, state)))


@pytest.mark.parametrize("state", STATES)
@pytest.mark.parametrize("today", [date(2026, 11, 28), date(2026, 11, 29), date(2026, 12, 4), date(2030, 1, 1)])
@pytest.mark.parametrize("aid", sorted(REAL))
def test_d059e_three_real_proofs_still_pass(img, aid, today, state):
    assert lc._evidence_expiry_dates(REAL[aid]) == []
    v = _audit(_asset(img, REAL[aid], state), today=today)
    if state == "future" and today > date(2027, 12, 31):
        # 夹具台账写的 2027-12-31 到期（真实资产台账为 perpetual），2030 年按台账拦，与证明无关
        assert v.expired is True and v.expires_at == "2027-12-31"
        return
    assert _passes(v), (aid, today, v.reasons)


@pytest.mark.parametrize("state", STATES)
@pytest.mark.parametrize("ev", [
    "生成时间=2026-11-01",
    "生成时间=2026-11-01；政策版本=2026-11-13.1",
    f"生成时间=2026-11-01；政策版本=2026-11-13.1；提示词哈希={SHA}。{TAIL}",
    "生成时间=2026-11-01；提示词哈希=",
    "生成时间=2026-11-01；提示词哈希=abc",
    "生成时间=2026-11-01；模型=（未记录）",
    # D-059f（D-045）：原参数「生成时间=2026-11-01；模型=gpt-4」移到 test_d059e_model_gpt4_blocks_d059f（N5 封闭值白名单）
    # D-064（D-045）：原参数「生成时间=2026-11-01；生成时间=2026-11-02T08:00:00+08:00」「生成时间=2026-11-01；生成时间=」
    # 移到 test_d059e_dup_generation_time_blocks_d064（重复日期键失败关闭）
    _proof(""),
    _proof("2026-11-01"),
])
def test_d059e_known_evidence_segments_pass(img, ev, state):
    assert _passes(_audit(_asset(img, ev, state)))


# D-045 反转（D-064 第 4 项）：原属 test_d059e_known_evidence_segments_pass 的两个参数，原断言 _passes(...)。
# 新口径：同一证明里「生成时间」键出现两次 → 按到期失败关闭。
@pytest.mark.parametrize("state", STATES)
@pytest.mark.parametrize("ev", ["生成时间=2026-11-01；生成时间=2026-11-02T08:00:00+08:00", "生成时间=2026-11-01；生成时间="])
def test_d059e_dup_generation_time_blocks_d064(img, ev, state):
    v = _audit(_asset(img, ev, state))
    assert v.expired is True and v.releases is False


# D-045 反转（D-059f N5）：原属 test_d059e_known_evidence_segments_pass（参数「生成时间=2026-11-01；模型=gpt-4」），
# 原断言 _passes(...)。新口径：gpt-4 不在模型封闭值白名单 → 拦。
@pytest.mark.parametrize("state", STATES)
def test_d059e_model_gpt4_blocks_d059f(img, state):
    assert _blocks(_audit(_asset(img, "生成时间=2026-11-01；模型=gpt-4", state)))


def test_d059e_closed_key_set_matches_build_evidence_placeholder_model_blocks_d059f():
    """D-045 反转（D-059f N5）：原名 test_d059e_closed_key_set_matches_build_evidence，原末行断言
    ``lc._evidence_expiry_dates(ev) == []``。占位模型 "m" 不在封闭值白名单 → 两个日期都按到期处理；键与固定句断言不变。"""
    from ttauto.media import ai_illustration as ai
    ev = ai.build_evidence({"model": "m", "generated_at": "2026-11-01T00:00:00+08:00", "prompt_sha256": SHA})
    import re
    keys = set(re.findall(r"([^；。=]+)=", ev.split("。", 1)[1]))
    assert keys == set(lc.EVIDENCE_KEYS)
    tail = ev.rsplit(f"{SHA}。", 1)[1]
    sentences = {s for s in re.split(r"[；。]", tail) if s}
    assert sentences == set(lc.EVIDENCE_FIXED_SENTENCES)
    assert lc._evidence_expiry_dates(ev) == ["2026-11-01", "2026-11-13"]


def test_d059e_closed_key_set_matches_build_evidence_d059f():
    """封闭集只取自 build_evidence：用白名单模型生成证明，键与固定句必须与 license_checker 的集合完全一致。"""
    from ttauto.media import ai_illustration as ai
    ev = ai.build_evidence({"model": "doubao-seedream-5-0-flash-260915",
                            "generated_at": "2026-11-01T00:00:00+08:00", "prompt_sha256": SHA})
    import re
    keys = set(re.findall(r"([^；。=]+)=", ev.split("。", 1)[1]))
    assert keys == set(lc.EVIDENCE_KEYS)
    tail = ev.rsplit(f"{SHA}。", 1)[1]
    sentences = {s for s in re.split(r"[；。]", tail) if s}
    assert sentences == set(lc.EVIDENCE_FIXED_SENTENCES)
    assert lc._evidence_expiry_dates(ev) == []
