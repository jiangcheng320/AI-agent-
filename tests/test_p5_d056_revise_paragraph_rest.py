"""D-056 第 3 项（负责人 19:59 授权）：删句后所在段只剩小标题、或不足 15 字 → 保持原状；
删句后去掉上一句末尾残留的空格、全角空格、Tab 与 NBSP（换行与 CRLF 原样保留）。

字数口径：只数 Unicode 字母类 L*（含汉字）与数字类 N* 字符；标点、空白、零宽字符不计。
小标题口径：剩余文本只有一句（除句尾外无 。！？），且①以编号开头（与第 2 项同口径，另加 第X章/节/部分/篇/条/点/项、#），
或②以 【〖[［〔#＃ 开头，或③不含逗号类标点（，、；：,;:）且不超过 20 字。
本项只增加「保持原状」条件，不出现拦→过。全部 mock，无网络。
"""
from __future__ import annotations

import pytest

import ttauto.writer.speculation_revise as sr
from ttauto.queue import QUALITY_PASSED, READY

from test_p5_d052_revise import FLAGGED, LABEL, _body_with_label, _finding
from test_p5_d055_revise_structural import FILLER, NEXT, PREV, S, _assert_keep, _body, _keep, _run

TAIL = "\n\n" + NEXT + FILLER + "\n\n" + LABEL


# ---------------- 单元：字数口径 ----------------
@pytest.mark.parametrize("rest, n", [
    ("前句。", 2),
    ("短正文一句。", 5),
    ("一、赛事看点。", 5),
    ("一二三四五六七八九十一二三四。", 14),
    ("一，二，三，四，五，六，七，八，九，十，一，二，三，四。", 14),   # 标点不计
    ("一 二\u3000三\u00a0四\t五六七八九十一二三四。", 14),            # 空白不计
    ("一\u200b二\u200c三\u200d四\ufeff五六七八九十一二三四。", 14),   # 零宽不计
    ("ab12cd34ef56gh。", 14),                                        # 字母、数字计入
])
def test_short_rest_keeps(rest, n):
    why = sr.remaining_paragraph_problem(rest)
    assert f"只剩 {n} 字" in why and "不足 15 字" in why


@pytest.mark.parametrize("rest", [
    "一二三四五，六七八九十。一二三四五。",          # 15 字、两句 → 可删
    "甲，乙，丙，丁，戊，己，庚，辛，壬，癸，子，丑，寅，卯，辰。",  # 15 字、有逗号 → 可删
    "第四届赛事看点，详见下文。本届比赛共设八个组别。",
    PREV,
    "第一句话说明背景情况。第二句话交代比赛的结果。",
    "这是一个超过二十个字而且没有任何逗号的普通叙述句子用来测试。",   # 29 字、无逗号 → 不算小标题
])
def test_normal_rest_ok(rest):
    assert sr.remaining_paragraph_problem(rest) == ""


def test_count_constant_is_15():
    assert sr.MIN_REMAINING_PARAGRAPH_CHARS == 15 and sr.SUBHEADING_MAX_CHARS == 20


# ---------------- 单元：小标题口径 ----------------
@pytest.mark.parametrize("rest", [
    "1. 第四届巡回赛总决赛赛事看点及参赛选手名单汇总，详见下文。",
    "１．第四届巡回赛总决赛赛事看点及参赛选手名单汇总，详见下文。",
    "2、第四届巡回赛总决赛赛事看点及参赛选手名单汇总，详见下文。",
    "3) 第四届巡回赛总决赛赛事看点及参赛选手名单汇总，详见下文。",
    "（4）第四届巡回赛总决赛赛事看点及参赛选手名单汇总，详见下文。",
    "一、第四届巡回赛总决赛赛事看点及参赛选手名单汇总，详见下文。",
    "（二）第四届巡回赛总决赛赛事看点及参赛选手名单汇总，详见下文。",
    "③第四届巡回赛总决赛赛事看点及参赛选手名单汇总，详见下文。",
    "第一章 第四届巡回赛总决赛赛事看点及参赛选手名单汇总，详见下文。",
    "第3部分 第四届巡回赛总决赛赛事看点及参赛选手名单汇总，详见下文。",
    "第二节：第四届巡回赛总决赛赛事看点及参赛选手名单汇总，详见下文。",
    "【赛事看点】第四届巡回赛总决赛赛事看点及参赛选手名单汇总，详见下文。",
    "〖赛事看点〗第四届巡回赛总决赛赛事看点及参赛选手名单汇总，详见下文。",
    "[赛事看点] 第四届巡回赛总决赛赛事看点及参赛选手名单汇总，详见下文。",
    "# 第四届巡回赛总决赛赛事看点及参赛选手名单汇总，详见下文。",
    "＃第四届巡回赛总决赛赛事看点及参赛选手名单汇总，详见下文。",
    "第四届巡回赛总决赛赛事看点与名单。",           # 15 字、无逗号 → 短句小标题
    "第四届巡回赛总决赛赛事看点与参赛名单汇总。",     # 19 字、无逗号
    "第四届中国青少年网球巡回赛总决赛看点汇总",       # 无句末标点、20 字
])
def test_subheading_rest_keeps(rest):
    assert sr.remaining_paragraph_problem(rest) == "删句后所在段只剩小标题，不删句"


def test_yi_comma_is_numbering():
    # 「一，」按第 2 项编号口径算编号开头 → 单句时视为小标题
    assert "小标题" in sr.remaining_paragraph_problem("一，二，三，四，五，六，七，八，九，十，一，二，三，四，五。")


@pytest.mark.parametrize("rest", [
    "1. 背景说明。第四届巡回赛总决赛赛事看点及参赛选手名单汇总。",   # 两句 → 不是小标题
    "【看点】本届赛事共有来自全国各地的选手参加。赛程安排紧凑。",
])
def test_multi_sentence_not_subheading(rest):
    assert sr.remaining_paragraph_problem(rest) == ""


# ---------------- 单元：删句时去空白 ----------------
@pytest.mark.parametrize("ws_before, ws_after", [
    (" ", ""), ("\u3000", ""), ("\t", ""), ("  \t\u3000", ""),
    ("", "\u00a0"), ("", " \u00a0\u3000\t"), (" ", "\u00a0 "),
])
def test_delete_strips_residual_whitespace(ws_before, ws_after):
    body = "甲。乙。" + ws_before + "丙。" + ws_after + "\n\n丁。"
    a = body.index("丙")
    out = sr.delete_paragraph_end_sentences(body, [(a, a + 2)])
    assert out == "甲。乙。\n\n丁。"


def test_delete_preserves_crlf():
    body = "甲。乙。 丙。\u00a0\r\n\r\n丁。\r\n"
    a = body.index("丙")
    out = sr.delete_paragraph_end_sentences(body, [(a, a + 2)])
    assert out == "甲。乙。\r\n\r\n丁。\r\n"


def test_delete_does_not_cross_newline():
    body = "甲。\n 乙。丙。\u00a0\n丁。"
    a = body.index("丙")
    out = sr.delete_paragraph_end_sentences(body, [(a, a + 2)])
    assert out == "甲。\n 乙。\n丁。"


def test_delete_multiple_spans():
    body = "甲。乙。 丙。\u00a0\n\n丁。戊。\u3000己。 \n\n庚。"
    spans = [(body.index("丙"), body.index("丙") + 2), (body.index("己"), body.index("己") + 2)]
    assert sr.delete_paragraph_end_sentences(body, spans) == "甲。乙。\n\n丁。戊。\n\n庚。"


def test_old_delete_sentences_unchanged():
    body = "甲。乙。 丙。\u00a0\n\n丁。"
    a = body.index("丙")
    assert sr.delete_sentences(body, [(a, a + 2)]) == "甲。乙。 \u00a0\n\n丁。"


# ---------------- 整篇：保持原状 ----------------
@pytest.mark.parametrize("prev", [
    "前句。", "短正文一句。", "一、赛事看点。", "本站看点：前两日。",
])
def test_revise_short_rest_keeps(monkeypatch, prev):
    out = _keep(monkeypatch, _body(prev=prev), [_finding(evidence=S)])
    assert "不足 15 字" in out["reason"] and out["reason"].endswith("保持原状态")


@pytest.mark.parametrize("prev", [
    "一、第四届巡回赛总决赛赛事看点及参赛选手名单汇总，详见下文。",
    "【赛事看点】第四届巡回赛总决赛赛事看点及参赛选手名单汇总，详见下文。",
    "第一章 第四届巡回赛总决赛赛事看点及参赛选手名单汇总，详见下文。",
    "第四届巡回赛总决赛赛事看点与参赛名单汇总。",
])
def test_revise_subheading_rest_keeps(monkeypatch, prev):
    out = _keep(monkeypatch, _body(prev=prev), [_finding(evidence=S)])
    assert "只剩小标题" in out["reason"]


def test_revise_crlf_short_rest_keeps(monkeypatch):
    body = _body(prev="前句。").replace("\n", "\r\n")
    _keep(monkeypatch, body, [_finding(evidence=S)])


def test_existing_reasons_take_priority(monkeypatch):
    # 末段、超过 3 句等既有原因先于本项报告（只改原因顺序之外不改既有判定）
    s = "这意味着总决赛必将决定最终排名"
    out = _keep(monkeypatch, FILLER + "\n\n" + FILLER + "\n\n" + LABEL + s + "。", [_finding(evidence=s)])
    assert "末段" in out["reason"]
    ss = [f"这意味着第{c}项判断必然成立" for c in "甲乙丙丁"]
    body = FILLER + "\n\n" + "".join("前句。" + x + "。\n\n" + NEXT for x in ss) + FILLER + "\n\n" + LABEL
    out = _keep(monkeypatch, body, [_finding(evidence=x) for x in ss])
    assert "3 句" in out["reason"]


def test_body_min_still_applies_with_long_rest(monkeypatch):
    s = "这意味着总决赛必将决定最终排名"
    body = PREV + s + "。\n\n" + NEXT + "\n\n" + LABEL
    out = _keep(monkeypatch, body, [_finding(evidence=s)])
    assert "下限" in out["reason"]


def test_nbsp_before_sentence_still_keeps(monkeypatch):
    # D-055 b 条：上一句与待删句之间是 NBSP 时不删（本项不放宽）
    _keep(monkeypatch, _body(prev=PREV + "\u00a0"), [_finding(evidence=S)])


# ---------------- 整篇：仍删句进 READY ----------------
def test_revise_normal_rest_deletes_ready(monkeypatch):
    out, q, review = _run(monkeypatch, _body(), [_finding(evidence=S)])
    assert out["ok"] is True and out["status"] == READY and len(review.calls) == 2
    assert q.updates[0][2]["content"]["body"] == FILLER + "\n\n" + PREV + TAIL


@pytest.mark.parametrize("ws_before, ws_after", [
    (" ", ""), ("\u3000", ""), ("\t", ""), ("", "\u00a0"), ("  ", " \u00a0\u3000"),
])
def test_revise_strips_residual_whitespace(monkeypatch, ws_before, ws_after):
    body = FILLER + "\n\n" + PREV + ws_before + S + "。" + ws_after + TAIL
    out, q, _ = _run(monkeypatch, body, [_finding(evidence=S)])
    assert out["ok"] is True
    new = q.updates[0][2]["content"]["body"]
    assert new == FILLER + "\n\n" + PREV + TAIL
    assert not new.split("\n\n")[1].endswith((" ", "\u00a0", "\u3000", "\t"))


def test_revise_crlf_preserved(monkeypatch):
    body = (FILLER + "\n\n" + PREV + " " + S + "。\u00a0" + TAIL).replace("\n", "\r\n")
    out, q, _ = _run(monkeypatch, body, [_finding(evidence=S)])
    assert out["ok"] is True
    assert q.updates[0][2]["content"]["body"] == (FILLER + "\n\n" + PREV + TAIL).replace("\n", "\r\n")


def test_three_paragraphs_long_rest_deleted(monkeypatch):
    ss = [f"这意味着第{c}项判断必然成立" for c in "甲乙丙"]
    body = FILLER + "\n\n" + "".join(PREV + x + "。\n\n" + NEXT for x in ss) + FILLER + "\n\n" + LABEL
    out, q, _ = _run(monkeypatch, body, [_finding(evidence=x) for x in ss])
    assert out["ok"] is True
    assert q.updates[0][2]["content"]["body"] == FILLER + "\n\n" + (PREV + "\n\n" + NEXT) * 3 \
        + FILLER + "\n\n" + LABEL


def test_tennis_a13c441b_still_deletes(monkeypatch):
    body = _body_with_label()
    out, q, review = _run(monkeypatch, body, [_finding()])
    assert out["ok"] is True and out["status"] == READY and len(review.calls) == 2
    new = q.updates[0][2]["content"]["body"]
    assert new == body.replace(FLAGGED + "。", "", 1) and FLAGGED not in new
