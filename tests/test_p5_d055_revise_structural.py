"""D-055 第 1 项（负责人 19:20 授权）：revise 删句改为结构性前提，不满足即保持原状。

a. 被标记句在同一段、同一行内；b. 待删片段与标记逐字相等并以中文句末标点结尾，片段内无 ASCII . ? ! 与换行；
c. 是所在段最后一句，删后该段至少剩一句；d. 下一段开头（NFKC、去零宽/BOM、去开头标点、繁转简）不以
代词/连接词开头（既有 7 个 + 测试报告 qa-cloud-d94251f §1.2 的 32 个）。
测试报告 X1（跨行）、X6（跨段）、英文句点、ASCII「?」、开头词绕过样例全部保持原状。全部 mock，无网络。
"""
from __future__ import annotations

import pytest

import ttauto.media.illustrate_promote as ip
import ttauto.writer.speculation_revise as sr
from ttauto.db_guard import DatabaseWriteRefused
from ttauto.queue import QUALITY_PASSED, READY
from ttauto.writer.model_client import MockModelClient

from test_p5_d052_revise import LABEL, FakeQueue, ReviewSpy, _finding, _outcome, _task

FILLER = "本届赛事共有来自全国各地的青少年选手参加，赛程安排紧凑，各组别比赛均按计划进行。" * 5
S = "这意味着总决赛成绩不只关系单座奖杯，也可能影响球员在官方排名体系中的位置和后续发展机会"
PREV = "由该体系产生的CTJ排名，是中国网球协会发布的青少年网球官方排名，为国家集训队选拔提供重要参考。"
NEXT = "中国青少年网球巡回赛自2023年创办以来已连续举办至第四届。"

#: 测试报告 qa-cloud-d94251f-report.md §1.2 原文（高 16、中 14、低 2）
QA32 = ("对于这一点", "他", "她", "其", "该", "它", "他们", "上述", "由此", "换言之", "也就是说",
        "对于这些", "就此", "鉴于此", "如此一来", "前者",
        "其实", "同时", "而", "于是", "然而", "可是", "而且", "因而", "那么", "与此同时",
        "相比之下", "尽管如此", "即便如此", "那",
        "另外", "总之")
OLD7 = ("这", "此", "对此", "因此", "所以", "但", "不过")


def _body(sentence=S, next_para=NEXT, prev=PREV, tail="。"):
    return (FILLER + "\n\n" + prev + sentence + tail + "\n\n" + next_para + FILLER
            + "\n\n" + LABEL)


def _media(monkeypatch, ok=True):
    # D-060 第 2 项（D-045 测试替身调整）：revise 现向 evaluate_media 传 payload=，替身补收该关键字参数（不改断言）
    monkeypatch.setattr(ip, "evaluate_media", lambda r, k, payload=None: {
        "media_ok": ok, "license_ok": True, "reasons": [] if ok else ["无素材"]})


def _run(monkeypatch, body, findings, *, second_ok=True, media_ok=True, queue=None,
         title="网球总决赛开赛"):
    _media(monkeypatch, ok=media_ok)
    task = _task(body=body)
    task.payload["content"]["title"] = title
    q = queue if queue is not None else FakeQueue()
    client = MockModelClient([])
    review = ReviewSpy([_outcome(releases=False, findings=findings), _outcome(releases=second_ok)])
    out = sr.revise_task(task=task, queue=q, client=client, review_fn=review,
                         media_registry=object())
    assert client.calls == [] and out.get("llm_calls") == 0
    return out, q, review


def _assert_keep(out, q):
    assert out["ok"] is False and out["status"] == QUALITY_PASSED and q.updates == []


def _keep(monkeypatch, body, findings, **kw):
    out, q, review = _run(monkeypatch, body, findings, **kw)
    _assert_keep(out, q)
    assert len(review.calls) == 1
    return out


# ---------------- 正例：结构满足即删句进 READY（a13c441b 同构） ----------------
def test_paragraph_end_sentence_deleted_ready(monkeypatch):
    body = _body()
    out, q, _ = _run(monkeypatch, body, [_finding(evidence=S)])
    assert out["ok"] is True and out["status"] == READY and out["mode"] == "delete"
    assert q.updates[0][2]["content"]["body"] == body.replace(S + "。", "")
    assert out["changes"] == [{"mode": "delete", "before": S + "。"}]


def test_tennis_fixture_body_deleted(monkeypatch):
    """仓库内网球稿夹具（a13c441b 的早期版本）：「这意味着…」是所在段最后一句，下一段开头不是承接词。
    真实库里的 a13c441b（下一段以「中国青少年网球巡回赛」开头）在端到端里验证。"""
    from test_p5_d052_revise import _tennis_body
    body = _tennis_body()
    real = next(ln for ln in body.split("\n") if "这意味着" in ln)
    sent = real[real.index("这意味着"):]
    assert sent.endswith("。") and real.rstrip().endswith(sent)
    paras = [p for p in body.split("\n") if p.strip()]
    i = paras.index(real)
    assert sr.dependent_opener(paras[i + 1]) == ""
    out, q, _ = _run(monkeypatch, body + "\n\n" + LABEL, [_finding(evidence=sent[:-1])])
    assert out["ok"] is True and out["status"] == READY
    assert q.updates[0][2]["content"]["body"] == (body + "\n\n" + LABEL).replace(sent, "")


# D-056 第 3 项反转（D-045 方式：改名、注释、不删）。原名 ``test_three_paragraph_end_sentences_deleted``，原断言三段各删
# 一句、写 READY。删后各段只剩「前句。」（2 字，不足 15 字），按 D-056 保持原状。三段剩余足字时可删的情形见
# test_p5_d056_revise_paragraph_rest。
def test_three_paragraph_end_sentences_short_rest_keeps_d056(monkeypatch):
    ss = [f"这意味着第{c}项判断必然成立" for c in "甲乙丙"]
    body = FILLER + "\n\n" + "".join("前句。" + s + "。\n\n" + NEXT for s in ss) + FILLER + "\n\n" + LABEL
    out, q, _ = _run(monkeypatch, body, [_finding(evidence=s) for s in ss])
    # 原断言：out["ok"] is True；正文 == FILLER + "\n\n前句。\n\n" + NEXT + ...（三段各删一句）
    _assert_keep(out, q)
    assert "不足 15 字" in out["reason"]


UNIT = ("这意味着总决赛成绩不只关系单座奖杯，也会影响球员排名", "这意味着该站比赛必然停办",
        "这意味着赛场气温必将降到-5度", "这意味着总决赛成绩不只关系单座奖杯")


@pytest.mark.parametrize("orig", UNIT, ids=["buzhi_guanxi", "tingban", "minus5", "comma"])
@pytest.mark.parametrize("second_ok", [True, False], ids=["review_pass", "review_fail"])
def test_unit_samples_only_delete_or_keep(monkeypatch, orig, second_ok):
    body = _body(orig)
    out, q, _ = _run(monkeypatch, body, [_finding(evidence=orig)], second_ok=second_ok)
    if second_ok:
        assert out["ok"] is True and q.updates[0][2]["content"]["body"] == body.replace(orig + "。", "")
    else:
        _assert_keep(out, q)


# ---------------- a/b：跨行、跨段、英文句点、ASCII ? ----------------
X1 = "这意味着总决赛成绩不只关系单座奖杯，\n也可能影响球员在官方排名体系中的位置和后续发展机会。"
X6 = "这意味着总决赛成绩不只关系单座奖杯，\n\n也可能影响球员在官方排名体系中的位置和后续发展机会。"


@pytest.mark.parametrize("piece", [X1, X6], ids=["X1_crossline", "X6_crosspara"])
@pytest.mark.parametrize("ev", ["first_line", "whole"])
def test_cross_line_or_paragraph_keeps(monkeypatch, piece, ev):
    body = FILLER + "\n\n" + PREV + piece + "\n\n" + NEXT + FILLER + "\n\n" + LABEL
    evidence = "这意味着总决赛成绩不只关系单座奖杯，" if ev == "first_line" else piece.rstrip("。")
    out = _keep(monkeypatch, body, [_finding(evidence=evidence)])
    assert "这意味着" in body and out["reason"]


def test_x1_x6_second_line_flagged_keeps(monkeypatch):
    for piece in (X1, X6):
        body = FILLER + "\n\n" + PREV + piece + "\n\n" + NEXT + FILLER + "\n\n" + LABEL
        _keep(monkeypatch, body, [_finding(evidence="这意味着也可能影响球员在官方排名体系中的位置和后续发展机会")])


@pytest.mark.parametrize("body_piece,ev", [
    ("这意味着 the final matters.赛事组委会表示，下一阶段将继续按计划推进。",
     "这意味着 the final matters.赛事组委会表示，下一阶段将继续按计划推进"),
    ("这意味着 the final matters.", "这意味着 the final matters."),
    ("这意味着 the final matters.", "这意味着 the final matters"),
    ("这意味着 why? 总决赛关键。", "这意味着 why"),
    ("这意味着 why? 总决赛必将关键。", "总决赛必将关键"),
    ("这意味着 why?总决赛必将关键。", "这意味着 why?总决赛必将关键"),
    ("这意味着冠军稳了!", "这意味着冠军稳了"),
    ("这意味着 Mr.Li 必将夺冠。", "这意味着 Mr.Li 必将夺冠"),
], ids=["en_period_merges_next", "en_period_end", "en_period_noev", "ascii_q_first",
        "ascii_q_second", "ascii_q_nospace", "ascii_bang", "ascii_dot_inside"])
def test_ascii_terminators_keep(monkeypatch, body_piece, ev):
    body = FILLER + "\n\n" + PREV + body_piece + "\n\n" + NEXT + FILLER + "\n\n" + LABEL
    _keep(monkeypatch, body, [_finding(evidence=ev)])


# ---------------- c：段末、段内余句、片段起点 ----------------
def test_not_last_sentence_in_paragraph_keeps(monkeypatch):
    body = FILLER + "\n\n" + PREV + S + "。赛事组委会表示将做好后勤保障。\n\n" + NEXT + FILLER + "\n\n" + LABEL
    out = _keep(monkeypatch, body, [_finding(evidence=S)])
    assert "最后一句" in out["reason"]


def test_only_sentence_in_paragraph_keeps(monkeypatch):
    out = _keep(monkeypatch, _body(prev=""), [_finding(evidence=S)])
    assert "不剩句子" in out["reason"]


@pytest.mark.parametrize("prev", ["前面的分句；", "前面的分句，", "前面的分句：", "前面的说法。」",
                                  "前面 why? ", "前面的句子."],
                         ids=["semicolon", "comma", "colon", "close_quote", "ascii_q", "ascii_dot"])
def test_fragment_must_start_after_cn_stop(monkeypatch, prev):
    _keep(monkeypatch, _body(prev=prev), [_finding(evidence=S)])


def test_trailing_close_quote_keeps(monkeypatch):
    body = FILLER + "\n\n" + PREV + S + "？」\n\n" + NEXT + FILLER + "\n\n" + LABEL
    _keep(monkeypatch, body, [_finding(evidence=S)])


def test_trailing_text_after_stop_keeps(monkeypatch):
    _keep(monkeypatch, _body(tail="。（记者 张三）"), [_finding(evidence=S)])


def test_duplicate_sentence_keeps(monkeypatch):
    body = FILLER + "\n\n" + PREV + S + "。\n\n" + PREV + S + "。\n\n" + NEXT + FILLER + "\n\n" + LABEL
    _keep(monkeypatch, body, [_finding(evidence=S)])


def test_evidence_prefix_only_keeps(monkeypatch):
    _keep(monkeypatch, _body(), [_finding(evidence=S[:-4])])


def test_trailing_spaces_after_stop_allowed(monkeypatch):
    body = _body(tail="。 \u3000")
    out, q, _ = _run(monkeypatch, body, [_finding(evidence=S)])
    assert out["ok"] is True


# ---------------- d：下一段开头 ----------------
@pytest.mark.parametrize("word", OLD7 + QA32)
def test_next_paragraph_dependent_opener_keeps(monkeypatch, word):
    out = _keep(monkeypatch, _body(next_para=word + "项安排得到各方认可。"), [_finding(evidence=S)])
    assert "开头" in out["reason"]


BYPASS = {
    "zwsp": "\u200b这", "bom": "\ufeff这", "zwj": "\u200d这", "wj": "\u2060这", "shy": "\u00ad这",
    "dash": "——这", "ellipsis": "……这", "tortoise": "〔这", "lenticular": "【这", "corner": "「这",
    "paren": "（这", "fullwidth_space": "\u3000这", "nbsp": "\u00a0这", "tab": "\t这", "dash_zwsp": "——\u200b这",
    "bullet": "●这", "trad_zhe": "這", "trad_duici": "對此", "trad_buguo": "不過", "trad_tamen": "他們",
    "trad_gai": "該", "trad_yushi": "於是", "trad_yucitongshi": "與此同時", "trad_jinguan": "儘管如此",
    "trad_zongzhi": "總之", "trad_huanyan": "換言之", "trad_jiushishuo": "也就是說", "trad_jianyu": "鑑於此",
    "trad_name": "那麼", "trad_qishi": "其實", "trad_tongshi": "同時", "trad_ruci": "如此一來",
    "fullwidth_compat": "\uff08\u200b對於這一點",
}


@pytest.mark.parametrize("prefix", list(BYPASS.values()), ids=list(BYPASS))
def test_opener_bypass_variants_keep(monkeypatch, prefix):
    out = _keep(monkeypatch, _body(next_para=prefix + "项安排得到各方认可。"), [_finding(evidence=S)])
    assert "开头" in out["reason"]


# D-056 第 2 项反转（D-045 方式：改名、注释、不删）。原名 ``test_opener_constants``，原断言
# ``ALL_DEPENDENT_OPENERS == OLD7 + QA32``。D-056 在其后追加测试报告 qa-cloud-7a3ff52 §1.4 的 33 个词，
# 现断言前 39 个不变、总表 = OLD7 + QA32 + QA_OPENERS_D056（33 个）。
def test_opener_constants_extended_d056():
    assert tuple(sr.DEPENDENT_OPENERS) == OLD7
    assert tuple(sr.QA_OPENERS_D055) == QA32 and len(QA32) == 32
    # 原断言：tuple(sr.ALL_DEPENDENT_OPENERS) == OLD7 + QA32
    assert tuple(sr.ALL_DEPENDENT_OPENERS)[:39] == OLD7 + QA32
    assert tuple(sr.ALL_DEPENDENT_OPENERS) == OLD7 + QA32 + tuple(sr.QA_OPENERS_D056)
    assert len(sr.QA_OPENERS_D056) == 33


@pytest.mark.parametrize("text,expect", [
    ("\u200b這些", "这些"), ("——【對此", "对此"), ("\ufeff\u3000不過", "不过"), ("中国青少年", "中国青少年"),
    ("2026赛季", "2026赛季"), ("ＡＢＣ", "ABC"),
])
def test_normalize_opener(text, expect):
    assert sr.normalize_opener(text) == expect


# ---------------- 其余既有条件（结构满足时） ----------------
def test_quote_in_sentence_keeps(monkeypatch):
    s = "这意味着“网球之城”必将名声大振"
    out = _keep(monkeypatch, _body(s), [_finding(evidence=s)])
    assert "引语" in out["reason"]


def test_last_paragraph_keeps(monkeypatch):
    s = "这意味着总决赛必将决定最终排名"
    body = FILLER + "\n\n" + FILLER + "\n\n" + LABEL + s + "。"
    out = _keep(monkeypatch, body, [_finding(evidence=s)])
    assert "末段" in out["reason"]


def test_title_sentence_keeps(monkeypatch):
    s = "这意味着总决赛必将决定最终排名"
    out = _keep(monkeypatch, _body(s), [_finding(evidence=s)], title=s)
    assert "标题" in out["reason"]


def test_more_than_three_keeps(monkeypatch):
    ss = [f"这意味着第{c}项判断必然成立" for c in "甲乙丙丁"]
    body = FILLER + "\n\n" + "".join("前句。" + s + "。\n\n" + NEXT for s in ss) + FILLER + "\n\n" + LABEL
    out = _keep(monkeypatch, body, [_finding(evidence=s) for s in ss])
    assert "3 句" in out["reason"]


# D-056 第 3 项反转（D-045 方式：改名、注释、不删）。原名 ``test_too_short_keeps``，原断言原因含「下限」（全文字数）。
# 删后该段只剩「短正文一句。」（5 字），先按 D-056 段落不足 15 字保持原状；全文下限的情形见
# test_p5_d056_revise_paragraph_rest。
def test_too_short_paragraph_rest_keeps_d056(monkeypatch):
    s = "这意味着总决赛必将决定最终排名"
    body = "短正文一句。" + s + "。\n\n" + NEXT + "\n\n" + LABEL
    out = _keep(monkeypatch, body, [_finding(evidence=s)])
    # 原断言："下限" in out["reason"]
    assert "不足 15 字" in out["reason"]


def test_label_missing_keeps(monkeypatch):
    body = FILLER + "\n\n" + PREV + S + "。\n\n" + NEXT + FILLER
    out = _keep(monkeypatch, body, [_finding(evidence=S)])
    assert "AI 标识" in out["reason"]


def test_review_fail_keeps(monkeypatch):
    out, q, _ = _run(monkeypatch, _body(), [_finding(evidence=S)], second_ok=False)
    _assert_keep(out, q)


def test_media_fail_keeps(monkeypatch):
    out, q, _ = _run(monkeypatch, _body(), [_finding(evidence=S)], media_ok=False)
    _assert_keep(out, q)
    assert "素材" in out["reason"]


class _Refusing(FakeQueue):
    def update_status(self, tid, status, payload=None, **kw):
        raise DatabaseWriteRefused("数据库角色未知，默认拒绝写入")


def test_db_role_refused_keeps(monkeypatch):
    out, q, _ = _run(monkeypatch, _body(), [_finding(evidence=S)], queue=_Refusing())
    assert out["ok"] is False and out["status"] == QUALITY_PASSED and q.updates == []
