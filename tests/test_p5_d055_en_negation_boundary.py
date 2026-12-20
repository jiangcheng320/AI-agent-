"""D-055 第 2 项（负责人 19:20 授权）：1c 第 3 类英文否定词 not/non/no 补左词边界。

修掉 casino / Bruno / piano AI 这类「单词结尾恰为 no/non/not」的误拦（授权的拦→过，只此一类）；
整词否定（含 cannot）照拦。负责人已接受的 3 例误拦（AIS 系统、无论OpenAI、不少AIs）保持拦。
记录（cq_review / pipeline）与闸门两条路径都覆盖。全部离线。
"""
from __future__ import annotations

import pytest

import content_quality.algorithm_boundary as ab

from test_p5_d051_ai_label_strict import PATHS
from test_p5_d052_ai_label_negation import _assert_blocked_everywhere, _draft
from test_p5_d053_ai_word_boundary import _assert_passes_everywhere

#: 授权的拦→过：单词结尾恰为 no / non / not，后接英文目标词
NOW_PASS = {
    "casino_AI": "The casino AI system.",
    "Bruno_AI": "Bruno AI lab won.",
    "piano_AI": "A piano AI demo.",
    "casino_AIs": "Casino AIs",
    "piano_A.I.": "piano A.I.",
    "Bruno_OpenAI": "Bruno OpenAI",
    "Juno_AIGC": "Juno AIGC",
    "canon_AI": "canon AI",
    "Lebanon_AI": "Lebanon AI",
    "knot_AI": "knot AI",
}

#: 整词否定照拦（含 cannot、跨零宽、连字符、句首）
STILL_BLOCK = {
    "not_AI": "This is not AI.",
    "no_AI": "Says no AI here.",
    "non_AI": "non-AI content",
    "cannot_AI": "It cannot AI-generate.",
    "not_AIGC": "This article is not AIGC.",
    "not_A.I.": "This text is not A.I.-generated.",
    "No_OpenAI": "No OpenAI involved.",
    "non_AIs": "non-AIs only",
    "not_zwsp_AIGC": "not\u200bAIGC",
    "piano_then_not": "piano, not AI",
    "cn_paren_no": "（no AI）",
    "start_NOT": "NOT AI",
}

#: 负责人 19:20 已接受的误拦，保持拦
ACCEPTED_FALSE_BLOCKS = {
    "AIS_system": "渔船未开启AIS系统。",
    "wulun_OpenAI": "无论OpenAI如何回应，赛事照常。",
    "bushao_AIs": "不少AIs正在训练。",
}


@pytest.mark.parametrize("path", sorted(PATHS))
@pytest.mark.parametrize("key", sorted(NOW_PASS))
def test_word_ending_in_no_now_passes_record_and_gate(path, key):
    assert ab.ai_label_negation_hit(NOW_PASS[key]) == ""
    _assert_passes_everywhere(_draft(NOW_PASS[key]), path)


@pytest.mark.parametrize("path", sorted(PATHS))
@pytest.mark.parametrize("key", sorted(STILL_BLOCK))
def test_whole_word_negation_still_blocked(path, key):
    assert ab.ai_label_negation_hit(STILL_BLOCK[key]).startswith("en_negation:")
    _assert_blocked_everywhere(_draft(STILL_BLOCK[key]), path)


@pytest.mark.parametrize("path", sorted(PATHS))
@pytest.mark.parametrize("key", sorted(ACCEPTED_FALSE_BLOCKS))
def test_accepted_false_blocks_stay_blocked(path, key):
    _assert_blocked_everywhere(_draft(ACCEPTED_FALSE_BLOCKS[key]), path)


def test_en_negation_before_helper():
    for text, ok in [("casinoai", False), ("noai", True), ("xnoai", False), ("cannotai", True),
                     ("no-ai", True), ("no---ai", True), ("no----ai", False), ("nonai", True)]:
        norm, gaps = ab._normalize_with_gaps(text)
        assert bool(ab.en_negation_before(norm, gaps, norm.rfind("ai"))) is ok, text
    norm, gaps = ab._normalize_with_gaps("casi no ai")
    assert ab.en_negation_before(norm, gaps, norm.rfind("ai")) == "no"
    assert ab.EN_NEGATION_WORDS == ("cannot", "not", "non", "no")
