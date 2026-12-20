"""D-059f（负责人 12-04 13:19）：许可证明 N4（整条证明每段封闭）与 N5（「模型」封闭值白名单）。

用例取自 QA 报告 qa-cloud-4901966-report.md（sha 9e98df33…）的 N4 六例、N5 各例与 N6 词表外英文词例。断网。
"""
from __future__ import annotations

import pytest

from content_quality import license_checker as lc
from ttauto.media import ai_illustration as ai
from ttauto.media.ark_image_generator import DEFAULT_MODEL

G = "生成时间=2026-11-01"
HEAD = "本系统原创 AI 配图（自有来源，非转载）。"
TAIL = "；政策版本=2026-11-13.1；提示词哈希=ab12。已施加显式「AI生成」标识；禁止作为新闻现场实拍或真人肖像使用。"
GOOD_MODEL = "doubao-seedream-5-0-flash-260915"


def _real(model, head=HEAD, gen="2026-11-01T08:00:00+08:00"):
    return f"{head}模型={model}；生成时间={gen}{TAIL}"


def _blocked(ev):
    return lc._evidence_expiry_dates(ev) != []


N4_CASES = [
    "到期日见下方生成时间；",
    "备注=该图于生成时间到期；",
    "授权于生成时间当日失效；",
    "到·期=见下；",
    "ᴇxᴘɪʀᴇs: see below；",
    "license expires at generated time；",
]
N5_MODELS = [
    "授权于生成时间到期",
    "license-expired-at-generation-time",
    "valid-until-generation-time",
    "doubao-end-v2",
]
N5_HEADS = ["本系统原创 AI 配图，授权于下列生成时间当日到期。", "到期日=见生成时间。"]
N6_WORDS = (
    "deprecated cutoff license-cutoff-above use-before-above-date donotuse do-not-use withdrawn recalled "
    "banned disabled unlicensed forbidden prohibited outdated stale killdate dueby bestbefore phaseout "
    "sundown eos stop after-this-no-use vence caduca scade ablauf hasta kadaluarsa 3xp1r3s 3nd"
).split()


# ---------- N4：日期之前的段同样受检 ----------

@pytest.mark.parametrize("pre", N4_CASES)
def test_n4_qa_cases_before_date_block(pre):
    assert _blocked(pre + G)


@pytest.mark.parametrize("pre", N4_CASES)
def test_n4_qa_cases_before_date_block_in_real_shape(pre):
    assert _blocked(pre + _real(GOOD_MODEL))


@pytest.mark.parametrize("free", ["备注=无", "自有 AI 配图", "AI", "授权说明见附件", "有效期：永久"])
def test_n4_any_free_text_segment_before_date_blocks(free):
    assert _blocked(f"{free}；{G}")
    assert _blocked(f"{G}；{free}")


@pytest.mark.parametrize("head", N5_HEADS + ["本系统原创 AI 配图。", "本系统原创 AI 配图（自有来源，非转载）附注。",
                                           "前言。本系统原创 AI 配图（自有来源，非转载）。"])
def test_n4_header_only_known_verbatim_at_start(head):
    assert _blocked(_real(GOOD_MODEL, head=head))


def test_n4_word_list_still_applies_to_whole_line():
    # 首句之后插入一个已知键段也不够：任何非日期自身段含到期词即拦
    assert _blocked(HEAD + "提示词哈希=ab；" + G + "；模型=（未记录）；到期")
    assert _blocked("到期；" + G)


def test_n4_no_date_no_expiry():
    # 只有出现日期才判；无日期的证明不产生到期日（是否缺证明由其他规则判）
    assert lc._evidence_expiry_dates("模型=deprecated；备注=到期") == []


def test_n4_own_segment_still_uses_non_expiry_key_whitelist():
    assert not _blocked("签署日期=2026-11-01")
    assert _blocked("签署日期=2026-11-01；签署日期=2026-11-02")      # 第二段键不在封闭证明键内
    assert not _blocked(HEAD + "valid_from=2026-11-01")


# ---------- N5：「模型」值封闭白名单，不管位置 ----------

@pytest.mark.parametrize("model", N5_MODELS)
def test_n5_qa_models_block_in_real_order(model):
    assert _blocked(_real(model))


@pytest.mark.parametrize("model", N5_MODELS)
def test_n5_qa_models_block_after_date(model):
    assert _blocked(f"{G}；模型={model}")


@pytest.mark.parametrize("head", N5_HEADS)
def test_n5_qa_rewritten_header_blocks(head):
    assert _blocked(_real(GOOD_MODEL, head=head))


@pytest.mark.parametrize("word", N6_WORDS)
def test_n6_words_after_date_block(word):
    assert _blocked(f"{G}；模型={word}")


@pytest.mark.parametrize("word", N6_WORDS)
def test_n6_words_in_real_order_block(word):
    assert _blocked(_real(word))


@pytest.mark.parametrize("model", ["doubao-seedream-5-0-flash", "doubao-seedream-5-0-flash-260915 ",
                                   "DOUBAO-SEEDREAM-5-0-FLASH-260915", "doubao-seedream-5-0-flash-2609150",
                                   "doubao-seedream-5-0-flash-260915x", "gpt-4", "m", "test-fake-v1",
                                   "（未記録）", "(未记录)x", ""])
def test_n5_only_exact_whitelist_values(model):
    assert _blocked(_real(model)) or model.strip() == GOOD_MODEL
    # 注：首尾空格在分段时被剥去（与 D-059e 段处理一致），故 "…260915 " 等同白名单值


@pytest.mark.parametrize("model", ["(未记录)", GOOD_MODEL])     # 与 lc.EVIDENCE_MODEL_ALLOWED 相等（见下一例）
def test_n5_whitelist_values_pass_in_real_order(model):
    assert not _blocked(_real(model))


def test_n5_whitelist_is_exactly_code_constants():
    assert lc.EVIDENCE_MODEL_ALLOWED == frozenset({"(未记录)", DEFAULT_MODEL})
    assert DEFAULT_MODEL == GOOD_MODEL


def test_n5_whitelist_matches_build_evidence_output():
    """名单与 build_evidence 实际输出一致：有模型（DEFAULT_MODEL）与无模型（（未记录））两种都放行。"""
    for prov in ({"model": DEFAULT_MODEL, "generated_at": "2026-11-01T08:00:00+08:00", "prompt_sha256": "ab" * 32},
                 {"generated_at": "2026-11-01T08:00:00+08:00", "prompt_sha256": "ab" * 32},
                 {"model": None, "generated_at": "2026-11-27T16:51:40+08:00", "prompt_sha256": ""}):
        ev = ai.build_evidence(prov)
        assert lc._evidence_expiry_dates(ev) == [], ev
    ev_other = ai.build_evidence({"model": "doubao-seedream-6-0", "generated_at": "2026-11-01T08:00:00+08:00"})
    assert lc._evidence_expiry_dates(ev_other) != []


def test_n5_model_value_function_is_closed():
    assert lc._evidence_model_value_ok(GOOD_MODEL)
    assert lc._evidence_model_value_ok("(未记录)")
    for bad in N5_MODELS + N6_WORDS + ["void", "revoke", "gpt-4"]:
        assert not lc._evidence_model_value_ok(bad), bad


def test_no_config_or_env_read_for_whitelist():
    import inspect
    src = inspect.getsource(lc)
    seg = src[src.index("EVIDENCE_MODEL_ALLOWED = "):src.index("def _evidence_model_value_ok(")]
    for bad in ("os.environ", "getenv", "load_config", "config.yaml", "open(", "import "):
        assert bad not in seg, bad
