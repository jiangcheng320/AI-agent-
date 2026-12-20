"""D-057 第 3 项（负责人 20:33 授权）：revise 下一段开头再去掉测试报告 qa-cloud-e635173 §2 列的 14 种编号。

㊀、1.1、[1]、1:、A.、a)、Ⅰ.、ⅰ）、第一，、第一章、第1条、Step 1.、(a)、i.。「编号 + 承接词」保持原状；编号后接
正常开头照删。``dependent_opener`` 对 D-056 归一化与 D-057 扩充归一化取并集，只扩大保持原状、不增加删除。
全部 mock，无网络。
"""
from __future__ import annotations

import pytest

import ttauto.writer.speculation_revise as sr
from ttauto.queue import READY

from test_p5_d052_revise import _finding
from test_p5_d055_revise_structural import FILLER, NEXT, PREV, S, _body, _keep, _run, LABEL

QA14 = ("㊀", "1.1 ", "[1]", "1:", "A. ", "a)", "Ⅰ.", "ⅰ）", "第一，", "第一章 ", "第1条 ", "Step 1. ", "(a) ", "i. ")
VARIANTS = ("㊉", "1.2.3 ", "1.1.", "[12] ", "【1】", "［1］", "１：", "1：", "Ａ．", "B)", "x)", "Ⅳ. ", "ⅲ)", "ii. ",
            "iv) ", "第二、", "第三：", "第１条", "第三节", "第二部分 ", "第4款 ", "step 2: ", "STEP 3 ", "（b）",
            "I.", "1.1 [2] ", "A. 1. ", "\u200bA. ", "\u3000(a)\u3000")
OPENERS = ("这", "此外这", "后者", "因此", "他们", "如此", "也", "然而", "這", "對此")
NORMAL = ("中国队获胜", "2026赛季开幕", "赛事组委会表示", "本次比赛", "第一时间赶到现场", "A股市场", "记者获悉")


@pytest.mark.parametrize("num", QA14 + VARIANTS)
@pytest.mark.parametrize("w", OPENERS)
def test_numbered_dependent_opener_detected(num, w):
    assert sr.dependent_opener(num + w + "项安排得到认可。")


@pytest.mark.parametrize("num", QA14 + VARIANTS)
@pytest.mark.parametrize("head", NORMAL)
def test_numbered_normal_head_not_opener(num, head):
    assert sr.dependent_opener(num + head + "。") == ""


@pytest.mark.parametrize("num", QA14)
def test_revise_numbered_opener_keeps(monkeypatch, num):
    out = _keep(monkeypatch, _body(next_para=num + "这项安排得到认可。"), [_finding(evidence=S)])
    assert "开头" in out["reason"] and "「这」" in out["reason"]


@pytest.mark.parametrize("num", QA14)
def test_revise_numbered_opener_keeps_crlf(monkeypatch, num):
    body = _body(next_para=num + "后者同样得到认可。").replace("\n", "\r\n")
    out = _keep(monkeypatch, body, [_finding(evidence=S)])
    assert "后者" in out["reason"]


@pytest.mark.parametrize("num", QA14)
def test_revise_numbered_normal_head_deletes(monkeypatch, num):
    body = _body(next_para=num + NEXT)
    out, q, _ = _run(monkeypatch, body, [_finding(evidence=S)])
    assert out["ok"] is True and out["status"] == READY
    assert q.updates[0][2]["content"]["body"] == body.replace(S + "。", "", 1)


@pytest.mark.parametrize("num", ("[1]", "A.", "第一章", "Step 1.", "1.1", "㊀", "(a)"))
def test_numbering_alone_on_line_then_opener_keeps(monkeypatch, num):
    body = FILLER + "\n\n" + PREV + S + "。\n\n" + num + "\n这项安排得到认可。" + FILLER + "\n\n" + LABEL
    out = _keep(monkeypatch, body, [_finding(evidence=S)])
    assert "开头" in out["reason"]


def test_numbering_alone_on_line_then_normal_deletes(monkeypatch):
    body = FILLER + "\n\n" + PREV + S + "。\n\n[1]\n" + NEXT + FILLER + "\n\n" + LABEL
    out, q, _ = _run(monkeypatch, body, [_finding(evidence=S)])
    assert out["ok"] is True


@pytest.mark.parametrize("text, expect", [
    ("A. 这", "A. 这"), ("[1]这", "1]这"), ("第一章 这", "第一章 这"), ("1.1 这", "1 这"), ("㊀这", "一这"),
])
def test_normalize_opener_d056_unchanged(text, expect):
    # 公开的 normalize_opener 保持 D-056 行为；扩充只在 dependent_opener 里取并集
    assert sr.normalize_opener(text) == expect


@pytest.mark.parametrize("text, expect", [
    ("A. 这", "这"), ("[1]这", "这"), ("第一章 这", "这"), ("1.1 这", "这"), ("㊀这", "这"), ("Step 1. 这", "这"),
    ("(a) 这", "这"), ("i. 这", "这"), ("Ⅰ.这", "这"), ("ⅰ）这", "这"), ("第一，这", "这"), ("第1条 这", "这"),
    ("1:这", "这"), ("a)这", "这"), ("第一时间这", "第一时间这"), ("A股这", "A股这"), ("mix.这", "mix.这"),
])
def test_normalize_opener_d057(text, expect):
    assert sr._normalize_opener_d057(text) == expect


@pytest.mark.parametrize("text", ["这项", "1.这", "（一）此外", "①因此", "一、因此", "１．後者", "2）屆時", "• 这", "> 这",
                                  "1. 2. 也", "⒈这", "❶这", "㈠这"])
def test_d056_detections_kept(text):
    assert sr.dependent_opener(text)
