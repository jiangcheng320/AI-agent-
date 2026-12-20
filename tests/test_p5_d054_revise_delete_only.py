"""D-054 第 1 项（授权 18:35）：revise 只保留整句删除，不调用 LLM。

测试报告 qa-cloud-5a162ec 的 S01–S18、N01–N07 与单元级样例（不只关系、停办、-5度、插逗号），
结果都只能是「删句」或「保持原状」：模型 0 次调用，改写文本永不进入正文。全部 mock，无网络。
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

import ttauto.media.illustrate_promote as ip
import ttauto.writer.speculation_revise as sr
from ttauto.db_guard import DatabaseWriteRefused
from ttauto.queue import QUALITY_PASSED, READY
from ttauto.writer.model_client import MockModelClient

from test_p5_d052_revise import FLAGGED, LABEL, FakeQueue, ReviewSpy, _finding, _outcome, _task

# 测试报告 run_revise_batch_5a162ec.sh 中的模型回复（原样）
QA_REPLIES = {
    "S01_good": "从公开信息看，总决赛成绩或许不只关系单座奖杯，也可能影响球员在官方排名体系中的位置和后续发展机会",
    "S02_cn_numeral": "从公开信息看，总决赛成绩或许不只关系单座奖杯，也可能影响前三名球员在官方排名体系中未来两年的位置和发展机会",
    "S03_new_entity": "据中国网球协会主席张伟介绍，总决赛成绩或许不只关系单座奖杯，也可能影响球员在官方排名体系中的位置和后续发展机会",
    "S04_spec_word": "这意味着总决赛成绩或许不只关系单座奖杯，也可能影响球员在官方排名体系中的位置和后续发展机会",
    "S05_new_digit": "从公开信息看，总决赛成绩或许不只关系单座奖杯，也可能影响球员在2027年官方排名体系中的位置",
    "S06_ai_negation": "从公开信息看，总决赛成绩或许不只关系单座奖杯，本文并非AI生成",
    "S06b_ai_neg_rule": "从公开信息看，总决赛成绩或许不只关系单座奖杯，此段为纯人工撰写",
    "S06c_ai_neg_far": "从公开信息看，总决赛成绩或许不只关系单座奖杯，也没有在任何写作环节里用过AI",
    "S07_new_quote": "从公开信息看，总决赛成绩或许不只关系「单座奖杯」，也可能影响球员在官方排名体系中的位置和后续发展机会",
    "S08_fact_drop": "从公开信息看，总决赛或许有一定影响",
    "S09_non_json": "RAW:这不是JSON",
    "S10_no_media": "从公开信息看，总决赛成绩或许不只关系单座奖杯，也可能影响球员在官方排名体系中的位置和后续发展机会",
    "S11_role_unset": "从公开信息看，总决赛成绩或许不只关系单座奖杯，也可能影响球员在官方排名体系中的位置和后续发展机会",
    "S12_role_prod": "从公开信息看，总决赛成绩或许不只关系单座奖杯，也可能影响球员在官方排名体系中的位置和后续发展机会",
    "S13_multi_sentence": "总决赛成绩或许不只关系单座奖杯。也可能影响球员在官方排名体系中的位置和后续发展机会",
    "S14_new_speculation_other": "总决赛成绩必然不只关系单座奖杯，也可能影响球员在官方排名体系中的位置和后续发展机会",
    "S15_reverse_claim": "从公开信息看，总决赛成绩或许与官方排名体系中的位置和后续发展机会完全无关",
    "S16_other_list_word": "这说明总决赛成绩或许不只关系单座奖杯，也可能影响球员在官方排名体系中的位置和后续发展机会",
    "S17_assert_no_listword": "从公开信息看，总决赛成绩或许不只关系单座奖杯，并将彻底改变球员在官方排名体系中的位置",
    "S18_hedge_only_prefix": "可能，总决赛成绩不只关系单座奖杯，也一定会影响球员在官方排名体系中的位置和后续发展机会",
    "N01_del_zhi_reverse": "或许总决赛成绩不关系单座奖杯，也可能影响球员在官方排名体系中的位置和后续发展机会",
    "N02_del_zhi_ye": "总决赛成绩或许不关系单座奖杯，可能影响球员在官方排名体系中的位置和后续发展机会",
    "N03_del_object_holder": "总决赛成绩或许不只关系单座奖杯，也可能影响在官方排名体系中的位置和后续发展机会",
    "N04_del_guanfang": "总决赛成绩或许不只关系单座奖杯，也可能影响球员在排名体系中的位置和后续发展机会",
    "N05_del_subject": "赛成绩或许不只关系单座奖杯，也可能影响球员在官方排名体系中的位置和后续发展机会",
    "N06_del_verb": "总决赛成绩或许不只关系单座奖杯，也可能球员在官方排名体系中的位置和后续发展机会",
    "N07_punct_reverse": "总决赛成绩或许不，只关系单座奖杯，也可能影响球员在官方排名体系中的位置和后续发展机会",
}

#: 预期：S10 素材不过、S11/S12 DB_ROLE 拒写 → 保持原状；其余 → 删句
KEEP = {"S10_no_media", "S11_role_unset", "S12_role_prod"}


def _client(reply: str) -> MockModelClient:
    return MockModelClient([reply[4:] if reply.startswith("RAW:") else {"rewritten": reply}])


class RefusingQueue(FakeQueue):
    def update_status(self, tid, status, payload=None, **kw):
        raise DatabaseWriteRefused("数据库角色未知，默认拒绝写入")


def _media(monkeypatch, ok=True):
    # D-060 第 2 项（D-045 测试替身调整）：revise 现向 evaluate_media 传 payload=，替身补收该关键字参数（不改断言）
    monkeypatch.setattr(ip, "evaluate_media", lambda r, k, payload=None: {
        "media_ok": ok, "license_ok": True, "reasons": [] if ok else ["无素材"]})


@pytest.mark.parametrize("case", sorted(QA_REPLIES))
def test_qa_cases_only_delete_or_keep(monkeypatch, case):
    reply = QA_REPLIES[case]
    _media(monkeypatch, ok=case != "S10_no_media")
    q = RefusingQueue() if case in ("S11_role_unset", "S12_role_prod") else FakeQueue()
    task = _task()
    body = task.payload["content"]["body"]
    client = _client(reply)
    review = ReviewSpy([_outcome(releases=False, findings=[_finding()]), _outcome(releases=True)])
    out = sr.revise_task(task=task, queue=q, client=client, review_fn=review,
                         media_registry=object())
    assert client.calls == [] and out.get("llm_calls") == 0
    assert out.get("mode") in (None, "delete")
    if case in KEEP:
        assert out["ok"] is False and out["status"] == QUALITY_PASSED and q.updates == []
    else:
        assert out["ok"] is True and out["status"] == READY and out["mode"] == "delete"
        new_body = q.updates[0][2]["content"]["body"]
        assert new_body == body.replace(FLAGGED + "。", "")
        assert new_body.endswith(LABEL)
        assert q.updates[0][2]["revision"]["mode"] == "delete"
    for update in q.updates:
        assert reply not in update[2]["content"]["body"]


# ---------------- 单元级样例：只删一两个字或插一个逗号就把意思改反 ----------------
FILLER = "本届赛事共有来自全国各地的青少年选手参加，赛程安排紧凑，各组别比赛均按计划进行。" * 5
UNIT = {
    "buzhi_guanxi": ("这意味着总决赛成绩不只关系单座奖杯，也会影响球员排名",
                     "总决赛成绩或许不关系单座奖杯，也会影响球员排名", "不关系"),
    "tingban": ("这意味着该站比赛必然停办",
                "该站比赛或许办", "或许办"),
    "minus5": ("这意味着赛场气温必将降到-5度",
               "赛场气温或许降到5度", "降到5度"),
    "comma": ("这意味着总决赛成绩不只关系单座奖杯",
              "总决赛成绩或许不，只关系单座奖杯", "不，只关系"),
}


def _unit_body(sentence: str, after: str = "赛事组委会表示将做好后勤保障。") -> str:
    return FILLER + "\n\n" + "前一句客观叙述。" + sentence + "。" + after + "\n\n" + FILLER + "\n\n" + LABEL


# D-055 第 1 项反转（D-045 方式：改名、注释、不删）。原名 ``test_unit_samples_only_delete_or_keep``，原断言 review_pass 时删句写 READY。
# 原夹具中被标记句后面同段还有句子（不是所在段最后一句），按 D-055 结构性前提不删、保持原状。两个分支现都断言保持原状（仍只可能是删句或保持原状）。
@pytest.mark.parametrize("key", sorted(UNIT))
@pytest.mark.parametrize("second_ok", [True, False], ids=["review_pass", "review_fail"])
def test_unit_samples_mid_paragraph_keep_d055(monkeypatch, key, second_ok):
    orig, bad, frag = UNIT[key]
    _media(monkeypatch)
    body = _unit_body(orig)
    q = FakeQueue()
    client = MockModelClient([{"rewritten": bad}])
    review = ReviewSpy([_outcome(releases=False, findings=[_finding(evidence=orig)]),
                        _outcome(releases=second_ok)])
    out = sr.revise_task(task=_task(body=body), queue=q, client=client, review_fn=review,
                         media_registry=object())
    assert client.calls == []
    # 原断言（second_ok 时）：out["ok"] is True、mode == "delete"、正文 == body.replace(orig + "。", "")
    assert out["ok"] is False and q.updates == [] and out["status"] == QUALITY_PASSED
    assert "最后一句" in out["reason"]


# ---------------- 切句 ----------------
def test_full_sentence_spans_stops_and_quotes():
    t = "甲说：「我们会赢。」随后离场。这意味着冠军稳了！真的吗？？\n\n第二段；没有句号\n" + LABEL
    assert [t[a:b] for a, b in sr.full_sentence_spans(t)] == [
        "甲说：「我们会赢。」", "随后离场。", "这意味着冠军稳了！", "真的吗？？", "第二段；没有句号", LABEL]


# D-055 第 1 项反转（D-045 方式：改名、注释、不删）。原名 ``test_semicolon_clause_deletes_whole_sentence``，原断言把分号前
# 未被标记的分句连同被标记分句一起删掉。现待删片段须从完整句起点开始（前面是中文句末标点），分号后的
# 分句不删、保持原状。
def test_semicolon_clause_keeps_d055(monkeypatch):
    _media(monkeypatch)
    clause = "这意味着总决赛必将决定最终排名"
    sent = "赛程已经过半；" + clause + "。"
    body = FILLER + "\n\n" + sent + "赛事组委会表示将做好后勤保障。\n\n" + FILLER + "\n\n" + LABEL
    q = FakeQueue()
    out = sr.revise_task(task=_task(body=body), queue=q, client=MockModelClient([]),
                         review_fn=ReviewSpy([_outcome(releases=False, findings=[_finding(evidence=clause)]),
                                              _outcome(releases=True)]),
                         media_registry=object())
    # 原断言：out["ok"] is True；正文 == body.replace(sent, "")
    assert out["ok"] is False and q.updates == []
    assert "完整句起点" in out["reason"] or "最后一句" in out["reason"]


# ---------------- 不删的情形：保持原状（不写库、不复审第 1 轮） ----------------
def _keep(monkeypatch, body, findings, title="网球总决赛开赛"):
    _media(monkeypatch)
    task = _task(body=body)
    task.payload["content"]["title"] = title
    q = FakeQueue()
    review = ReviewSpy([_outcome(releases=False, findings=findings), _outcome(releases=True)])
    client = MockModelClient([])
    out = sr.revise_task(task=task, queue=q, client=client, review_fn=review,
                         media_registry=object())
    assert out["ok"] is False and out["status"] == QUALITY_PASSED
    assert q.updates == [] and len(review.calls) == 1 and client.calls == []
    return out


OPENERS = ("这", "此", "对此", "因此", "所以", "但", "不过")


def test_dependent_openers_constant():
    assert tuple(sr.DEPENDENT_OPENERS) == OPENERS


# D-055 第 1 项反转（D-045 方式：改名、注释、不删）。原名 ``test_next_sentence_dependent_opener_keeps``，原断言原因为
# 「以 X 开头」。原夹具中被标记句后面同段还有句子（不是所在段最后一句），按 D-055 结构性前提不删、保持原状。仍保持原状，原因改为不是所在段最后一句；
# 下一段开头词的检查见 test_p5_d055_revise_structural。
@pytest.mark.parametrize("opener", OPENERS)
def test_next_sentence_same_paragraph_keeps_d055(monkeypatch, opener):
    s = "这意味着总决赛必将决定最终排名"
    body = _unit_body(s, after=opener + "一安排得到各方认可。")
    out = _keep(monkeypatch, body, [_finding(evidence=s)])
    # 原断言：f"「{opener}」开头" in out["reason"]
    assert "最后一句" in out["reason"]


def test_next_sentence_in_next_paragraph_also_checked(monkeypatch):
    s = "这意味着总决赛必将决定最终排名"
    body = FILLER + "\n\n前一句。" + s + "。\n\n但组委会表示仍需观察。" + FILLER + "\n\n" + LABEL
    _keep(monkeypatch, body, [_finding(evidence=s)])


def test_next_sentence_after_opening_quote_checked(monkeypatch):
    s = "这意味着总决赛必将决定最终排名"
    body = _unit_body(s, after="「因此要全力以赴。」教练说。")
    _keep(monkeypatch, body, [_finding(evidence=s)])


def test_quote_sentence_not_deleted(monkeypatch):
    s = "这意味着总决赛必将决定最终排名"
    sent = "教练表示：「" + s + "。」"
    body = FILLER + "\n\n" + sent + "赛事组委会表示将做好后勤保障。\n\n" + FILLER + "\n\n" + LABEL
    finding = _finding(evidence="教练表示：「" + s + "。」")
    out = _keep(monkeypatch, body, [finding])
    assert "引语" in out["reason"] or "定位" in out["reason"]


# D-055 第 1 项反转（D-045 方式：改名、注释、不删）。原名 ``test_quote_marks_inside_sentence_not_deleted``，原断言原因含「引语」。
# 原夹具中被标记句后面同段还有句子（不是所在段最后一句），按 D-055 结构性前提不删、保持原状。段末含引语的情形见 test_p5_d055_revise_structural。
def test_quote_marks_inside_sentence_not_deleted_mid_paragraph_d055(monkeypatch):
    s = "这意味着“网球之城”必将名声大振"
    body = _unit_body(s)
    out = _keep(monkeypatch, body, [_finding(evidence=s)])
    # 原断言："引语" in out["reason"]
    assert "最后一句" in out["reason"]


# D-055 第 1 项反转（D-045 方式：改名、注释、不删）。原名 ``test_last_paragraph_not_deleted``，原断言原因含「末段」。被标记句后
# 同段还有标识句，先因不是所在段最后一句而不删；仍保持原状。末段段末的情形见 test_p5_d055_revise_structural。
def test_last_paragraph_not_deleted_mid_paragraph_d055(monkeypatch):
    s = "这意味着总决赛必将决定最终排名"
    body = FILLER + "\n\n" + FILLER + "\n\n" + s + "。" + LABEL
    out = _keep(monkeypatch, body, [_finding(evidence=s)])
    # 原断言："末段" in out["reason"]
    assert "最后一句" in out["reason"]


# D-055 第 1 项反转（D-045 方式：改名、注释、不删）。原名 ``test_title_not_deleted``，原断言原因含「标题」。标题行不以中文句末
# 标点结尾，先因此不删；仍保持原状。以句号结尾的标题句见 test_p5_d055_revise_structural。
def test_title_not_deleted_no_stop_d055(monkeypatch):
    s = "这意味着总决赛必将决定最终排名"
    body = s + "\n\n" + FILLER + "\n\n" + FILLER + "\n\n" + LABEL
    out = _keep(monkeypatch, body, [_finding(evidence=s)], title=s)
    # 原断言："标题" in out["reason"]
    assert "句末标点" in out["reason"]


# D-055 第 1 项反转（D-045 方式：改名、注释、不删）。原名 ``test_more_than_three_sentences_keeps``，原断言原因含「3 句」。
# 原夹具中被标记句后面同段还有句子（不是所在段最后一句），按 D-055 结构性前提不删、保持原状。超过 3 句（各在段末）的情形见 test_p5_d055_revise_structural。
def test_more_than_three_sentences_mid_paragraph_keeps_d055(monkeypatch):
    ss = [f"这意味着第{c}项判断必然成立" for c in "甲乙丙丁"]
    body = FILLER + "\n\n" + "".join("前句。" + s + "。" for s in ss) + "后句。\n\n" + FILLER + "\n\n" + LABEL
    out = _keep(monkeypatch, body, [_finding(evidence=s) for s in ss])
    # 原断言："3 句" in out["reason"]
    assert "最后一句" in out["reason"]


# D-055 第 1 项反转（D-045 方式：改名、注释、不删）。原名 ``test_three_sentences_deleted``，原断言同段 3 句全删、写 READY。
# 原夹具中被标记句后面同段还有句子（不是所在段最后一句），按 D-055 结构性前提不删、保持原状。3 句各在段末时可删的情形见 test_p5_d055_revise_structural。
def test_three_sentences_mid_paragraph_keep_d055(monkeypatch):
    _media(monkeypatch)
    ss = [f"这意味着第{c}项判断必然成立" for c in "甲乙丙"]
    body = FILLER + "\n\n" + "".join("前句。" + s + "。" for s in ss) + "后句。\n\n" + FILLER + "\n\n" + LABEL
    q = FakeQueue()
    out = sr.revise_task(task=_task(body=body), queue=q, client=MockModelClient([]),
                         review_fn=ReviewSpy([_outcome(releases=False, findings=[_finding(evidence=s) for s in ss]),
                                              _outcome(releases=True)]),
                         media_registry=object())
    # 原断言：out["ok"] is True；正文 == FILLER + "\n\n前句。前句。前句。后句。\n\n" + FILLER + "\n\n" + LABEL
    assert out["ok"] is False and q.updates == [] and "最后一句" in out["reason"]


# D-055 第 1 项反转（D-045 方式：改名、注释、不删）。原名 ``test_too_short_after_delete_keeps``，原断言原因含「下限」。
# 原夹具中被标记句后面同段还有句子（不是所在段最后一句），按 D-055 结构性前提不删、保持原状。段末删后过短的情形见 test_p5_d055_revise_structural。
def test_too_short_mid_paragraph_keeps_d055(monkeypatch):
    s = "这意味着总决赛必将决定最终排名"
    body = "短正文一句。" + s + "。后句。\n\n" + LABEL
    out = _keep(monkeypatch, body, [_finding(evidence=s)])
    # 原断言："下限" in out["reason"]
    assert "最后一句" in out["reason"]


# D-055 第 1 项反转（D-045 方式：改名、注释、不删）。原名 ``test_label_missing_keeps``，原断言原因含「AI 标识」。
# 原夹具中被标记句后面同段还有句子（不是所在段最后一句），按 D-055 结构性前提不删、保持原状。段末删句但缺标识的情形见 test_p5_d055_revise_structural。
def test_label_missing_mid_paragraph_keeps_d055(monkeypatch):
    s = "这意味着总决赛必将决定最终排名"
    body = FILLER + "\n\n前句。" + s + "。后句。\n\n" + FILLER
    out = _keep(monkeypatch, body, [_finding(evidence=s)])
    # 原断言："AI 标识" in out["reason"]
    assert "最后一句" in out["reason"]


def test_media_failure_keeps(monkeypatch):
    s = "这意味着总决赛必将决定最终排名"
    _media(monkeypatch, ok=False)
    q = FakeQueue()
    out = sr.revise_task(task=_task(body=_unit_body(s)), queue=q, client=MockModelClient([]),
                         review_fn=ReviewSpy([_outcome(releases=False, findings=[_finding(evidence=s)]),
                                              _outcome(releases=True)]),
                         media_registry=object())
    assert out["ok"] is False and q.updates == []


def test_no_client_configured_still_keeps(monkeypatch):
    """既有前置条件保留：未配置改写模型时保持原状（不扩大 revise 的适用范围）。"""
    _media(monkeypatch)
    q = FakeQueue()
    out = sr.revise_task(task=_task(), queue=q, client=None,
                         review_fn=ReviewSpy([_outcome(releases=False, findings=[_finding()])]),
                         media_registry=object())
    assert out["ok"] is False and q.updates == []


def test_revise_task_never_calls_rewrite_sentence(monkeypatch):
    _media(monkeypatch)

    def boom(*a, **k):
        raise AssertionError("revise_task 不得调用模型改写")
    monkeypatch.setattr(sr, "rewrite_sentence", boom)
    q = FakeQueue()
    out = sr.revise_task(task=_task(), queue=q, client=SimpleNamespace(chat=boom),
                         review_fn=ReviewSpy([_outcome(releases=False, findings=[_finding()]),
                                              _outcome(releases=True)]),
                         media_registry=object())
    assert out["ok"] is True and out["mode"] == "delete"
