"""D-056 第 2 项（负责人 19:59 授权）：revise 下一段开头先去编号再判开头词；词表追加测试列的 33 个词。

词表来源：/workspace/qa-cloud-migrate/tester/qa-cloud-7a3ff52-report.md §1.4（高 8、中 25，原文顺序）。
只收紧：凡被识别的开头都保持原状。全部 mock，无网络。
"""
from __future__ import annotations

import pytest

import ttauto.writer.speculation_revise as sr

from test_p5_d055_revise_structural import S, _body, _keep, _run, _finding

#: 测试报告 qa-cloud-7a3ff52-report.md §1.4 原文
QA_HIGH8 = ("后者", "以上", "据此", "为此", "按此", "照此", "正因如此", "如此")
QA_MID25 = ("可见", "因为", "然后", "并且", "并", "也", "还", "甚至", "不仅如此", "况且", "何况",
            "届时", "当时", "随后", "相反", "反之", "否则", "自此", "从而", "进而", "继而", "故",
            "即", "亦", "彼")

NUMBERING = {
    "fw_digit_fw_dot": "１．", "digit_dot": "1.", "digit_cn_stop": "1。", "digit_dun": "1、",
    "digit_paren": "1)", "digit_fw_paren": "1）", "paren_digit": "(1)", "fw_paren_digit": "（1）",
    "multi_digit": "12.", "cn_dun": "一、", "cn_comma": "三，", "cn_multi": "十二、",
    "cn_paren": "（一）", "cn_paren_ascii": "(二)", "circled": "①", "circled_20": "⑳",
    "paren_compat": "⑴", "paren_ideograph": "㈠", "nested": "1. 2. ", "space_after": "1. ",
    "num_then_zwsp": "１．\u200b", "dash_then_num": "——1.", "fw_space_num": "\u3000（一）",
}


def test_word_lists():
    assert sr.QA_OPENERS_D056 == QA_HIGH8 + QA_MID25
    assert len(QA_HIGH8) == 8 and len(QA_MID25) == 25


@pytest.mark.parametrize("word", QA_HIGH8 + QA_MID25)
def test_new_words_keep(monkeypatch, word):
    out = _keep(monkeypatch, _body(next_para=word + "项安排得到各方认可。"), [_finding(evidence=S)])
    assert "开头" in out["reason"]


@pytest.mark.parametrize("num", list(NUMBERING.values()), ids=list(NUMBERING))
@pytest.mark.parametrize("word", ["这", "他们", "其实", "后者", "因此"])
def test_numbering_then_opener_keeps(monkeypatch, num, word):
    out = _keep(monkeypatch, _body(next_para=num + word + "项安排得到各方认可。"), [_finding(evidence=S)])
    assert "开头" in out["reason"]


@pytest.mark.parametrize("trad", ["屆時", "繼而", "進而", "況且", "不僅如此", "隨後", "據此", "為此", "後者"])
def test_traditional_new_words_keep(monkeypatch, trad):
    _keep(monkeypatch, _body(next_para=trad + "項安排得到各方認可。"), [_finding(evidence=S)])


@pytest.mark.parametrize("next_para", [
    "1. 中国青少年网球巡回赛自2023年创办以来已连续举办至第四届。",
    "（一）中国青少年网球巡回赛自2023年创办以来已连续举办至第四届。",
    "2026赛季积分规则优化。", "中国青少年网球巡回赛自2023年创办以来已连续举办至第四届。",
], ids=["num_normal", "cn_paren_normal", "year", "plain"])
def test_numbering_then_normal_still_deletes(monkeypatch, next_para):
    body = _body(next_para=next_para)
    out, q, _ = _run(monkeypatch, body, [_finding(evidence=S)])
    assert out["ok"] is True and q.updates[0][2]["content"]["body"] == body.replace(S + "。", "")


@pytest.mark.parametrize("text,expect", [
    ("１．这是", "这是"), ("（一）这", "这"), ("①这", "这"), ("十二、后者", "后者"), ("1. 2. 也", "也"),
    ("㈠这", "这"), ("2026赛季", "2026赛季"), ("中国青少年", "中国青少年"), ("⽽且", "而且"),
])
def test_normalize_opener_numbering(text, expect):
    assert sr.normalize_opener(text) == expect
