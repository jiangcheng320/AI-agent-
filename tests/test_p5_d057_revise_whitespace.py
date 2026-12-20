"""D-057 第 4 项（负责人 20:33 授权）：删句时两侧空白口径扩为全部 Unicode Zs、Tab 与零宽字符
（U+200B–200D、U+2060、U+FEFF）；换行与 CRLF 不动。只改「已判可删的稿怎么删」，不改删不删：
D-055 b 条（待删句前须是中文句末标点，只容 空格/Tab/全角空格）、c 条（句后只容 str.strip 意义的空白）不放宽，
NBSP、thin space 等在待删句前仍保持原状，零宽字符紧邻待删句仍保持原状。全部 mock，无网络。
"""
from __future__ import annotations

import sys
import unicodedata

import pytest

import ttauto.writer.speculation_revise as sr
from ttauto.queue import READY

from test_p5_d052_revise import _finding
from test_p5_d055_revise_structural import FILLER, NEXT, PREV, S, _keep, _run, LABEL

ZS = tuple(chr(c) for c in range(sys.maxunicode + 1) if unicodedata.category(chr(c)) == "Zs")
ZW = ("\u200b", "\u200c", "\u200d", "\u2060", "\ufeff")
TAIL = "\n\n" + NEXT + FILLER + "\n\n" + LABEL


def test_zs_inventory():
    assert len(ZS) == 17 and " " in ZS and "\u00a0" in ZS and "\u3000" in ZS and "\u2009" in ZS


@pytest.mark.parametrize("ch", ZS + ("\t",) + ZW, ids=lambda c: f"U+{ord(c):04X}")
@pytest.mark.parametrize("side", ["before", "after", "both"])
def test_unit_strips_blank(ch, side):
    b = ch * 2 if side in ("before", "both") else ""
    a = ch * 2 if side in ("after", "both") else ""
    for nl in ("\n", "\r\n"):
        body = "甲。乙。" + b + "丙。" + a + nl + nl + "丁。"
        s = body.index("丙")
        assert sr.delete_paragraph_end_sentences(body, [(s, s + 2)]) == "甲。乙。" + nl + nl + "丁。"


@pytest.mark.parametrize("ch", ["\n", "\r", "\u2028", "\u2029", "\x0b", "\x0c", "\x85"],
                         ids=["LF", "CR", "LS", "PS", "VT", "FF", "NEL"])
def test_unit_line_breaks_untouched(ch):
    body = "甲。乙。丙。" + ch + "丁。"
    s = body.index("丙")
    assert sr.delete_paragraph_end_sentences(body, [(s, s + 2)]) == "甲。乙。" + ch + "丁。"


def test_unit_does_not_cross_newline():
    body = "甲。\u2009\n\u2009乙。丙。\u202f\r\n\u2009丁。"
    s = body.index("丙")
    assert sr.delete_paragraph_end_sentences(body, [(s, s + 2)]) == "甲。\u2009\n\u2009乙。\r\n\u2009丁。"


def test_unit_mixed_both_sides():
    body = "甲。乙。 \t\u3000丙。\u2009\u00a0\u202f\u3000\t \n\n丁。"
    s = body.index("丙")
    assert sr.delete_paragraph_end_sentences(body, [(s, s + 2)]) == "甲。乙。\n\n丁。"


# ---------------- 整篇：已判可删的，残留空白全部去掉 ----------------
@pytest.mark.parametrize("after", [c for c in ZS] + ["\t", "\u2009\u00a0", "\u202f\u3000\t", "\u205f "],
                         ids=lambda s: "+".join(f"U+{ord(c):04X}" for c in s))
@pytest.mark.parametrize("nl", ["\n", "\r\n"], ids=["LF", "CRLF"])
def test_revise_after_blank_removed(monkeypatch, after, nl):
    body = (FILLER + "\n\n" + PREV + S + "。" + after + TAIL).replace("\n", nl)
    out, q, _ = _run(monkeypatch, body, [_finding(evidence=S)])
    assert out["ok"] is True and out["status"] == READY
    new = q.updates[0][2]["content"]["body"]
    assert new == (FILLER + "\n\n" + PREV + TAIL).replace("\n", nl)
    assert new.count("\r\n") == body.count("\r\n") and new.count("\n") == body.count("\n")


@pytest.mark.parametrize("before", [" ", "\t", "\u3000", " \t\u3000"])
def test_revise_before_blank_removed(monkeypatch, before):
    body = FILLER + "\n\n" + PREV + before + S + "。\u2009" + TAIL
    out, q, _ = _run(monkeypatch, body, [_finding(evidence=S)])
    assert out["ok"] is True
    assert q.updates[0][2]["content"]["body"] == FILLER + "\n\n" + PREV + TAIL


# ---------------- 不放宽：原先不删的仍不删 ----------------
@pytest.mark.parametrize("before", [c for c in ZS if c not in " \u3000"] + list(ZW),
                         ids=lambda c: f"U+{ord(c):04X}")
def test_blank_before_sentence_still_keeps(monkeypatch, before):
    _keep(monkeypatch, FILLER + "\n\n" + PREV + before + S + "。" + TAIL, [_finding(evidence=S)])


@pytest.mark.parametrize("after", list(ZW) + ["\u2009\u200b", "\u200b "], ids=lambda s: "+".join(
    f"U+{ord(c):04X}" for c in s))
def test_zero_width_after_sentence_still_keeps(monkeypatch, after):
    out = _keep(monkeypatch, FILLER + "\n\n" + PREV + S + "。" + after + TAIL, [_finding(evidence=S)])
    assert "最后一句" in out["reason"]
