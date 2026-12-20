"""D-052 第 3 项（授权 16:45）：自动改稿——只改被标记为推测当事实的那一句，其他字节不变。

规则不放宽（FACT_SPECULATION_AS_FACT 判定不改）。改写交给现有 LLM 客户端（测试一律
MockModelClient），改完用 revision_round=1 重审至多 1 轮；仍不通过就不写库、保持原状态。
"""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

import ttauto.media.illustrate_promote as ip
import ttauto.writer.speculation_revise as sr_mod
from content_quality.fact_checker import _SPECULATION
from ttauto.queue import QUALITY_PASSED, READY
from ttauto.writer.model_client import MockModelClient, ModelTimeout

from test_p5_d051_r0_hedge import ARTICLES, _fixture_c2, _fixture_topic

FLAGGED = "这意味着总决赛表现不仅关系到单站荣誉，也会对选手的年度排名和后续发展产生更直接的影响"
REWRITE = "从公开信息看，总决赛表现可能不仅关系到单站荣誉，也可能对选手的年度排名和后续发展产生更直接的影响"
# D-053 第 1 项：收窄式改写（只删「这意味着」、只插白名单保留语）
REWRITE_NARROW = "总决赛表现或许不仅关系到单站荣誉，也可能会对选手的年度排名和后续发展产生更直接的影响"
LABEL = "本文由AI生成。"


def _tennis_body():
    rec = next(r for r in ARTICLES if r["task_id"].startswith("a13c441b"))
    return rec["payload"]["content"]["body"]


def _body_with_label():
    return _tennis_body().rstrip() + "\n\n" + LABEL


# ---------------- 与真实审核规则对齐 ----------------
def test_real_fact_checker_finding_is_located_and_rewrite_clears_it():
    topic = _fixture_topic("a13c441b")
    body = _tennis_body()
    res, codes = _fixture_c2(topic, body)
    assert "FACT_SPECULATION_AS_FACT" in codes
    flagged = [f for f in res.findings if f.code == "FACT_SPECULATION_AS_FACT"]
    spans, why = sr_mod.locate_flagged(body, flagged)
    assert why == ""
    assert [body[a:b] for a, b in spans] == [FLAGGED]
    new_body = sr_mod.apply_rewrites(body, spans, [REWRITE])
    a, b = spans[0]
    # 其他字节不变
    assert new_body[:a].encode("utf-8") == body[:a].encode("utf-8")
    assert new_body[a + len(REWRITE):].encode("utf-8") == body[b:].encode("utf-8")
    _, codes2 = _fixture_c2(topic, new_body)
    assert "FACT_SPECULATION_AS_FACT" not in codes2


def test_rule_not_loosened_original_sentence_still_flagged():
    topic = _fixture_topic("a13c441b")
    _, codes = _fixture_c2(topic, FLAGGED + "。")
    assert "FACT_SPECULATION_AS_FACT" in codes
    assert "这意味着" in _SPECULATION


def test_sentence_spans_respect_quotes():
    text = "甲说：「这意味着结束。」乙。这意味着开始。"
    spans = sr_mod.sentence_spans(text)
    assert [text[a:b] for a, b in spans] == ["甲说：「这意味着结束。」乙", "这意味着开始"]


# ---------------- 改写校验 ----------------
# D-053 第 1 项反转（D-045 方式：改名、注释、不删）。原名 ``test_validate_rewrite``，
# 原断言：REWRITE（「从公开信息看，…可能…」）与 REWRITE + "。" 校验通过且清洗后等于 REWRITE。
# 现「从公开信息看」不在白名单插入语内，字符级子序列校验不通过 → 两条改为 False；
# 新增收窄式改写 REWRITE_NARROW 为通过样例。
@pytest.mark.parametrize("rewritten,ok", [
    (REWRITE, False),
    (REWRITE + "。", False),
    (REWRITE_NARROW, True),
    (REWRITE_NARROW + "。", True),
    ("这意味着总决赛表现可能很重要", False),            # 仍含推测断言词
    ("总决赛表现关系到单站荣誉", False),                 # 无限定词
    ("从公开信息看，总决赛可能影响3000积分", False),      # 新增数字
    ("从公开信息看，可能「很重要」", False),              # 新增引号
    ("从公开信息看可能重要。另起一句", False),            # 多句
    ("从公开信息看\n可能重要", False),                   # 换行
    ("", False),
    (None, False),
])
def test_validate_rewrite_narrow_d053(rewritten, ok):
    s, why = sr_mod.validate_rewrite(FLAGGED, rewritten)
    assert (why == "") is ok
    if ok:
        assert s == REWRITE_NARROW


# ---------------- revise_task ----------------
class FakeQueue:
    def __init__(self):
        self.updates = []

    def update_status(self, tid, status, payload=None, **kw):
        self.updates.append((tid, status, payload))


def _finding(location="body#3", evidence=FLAGGED):
    return SimpleNamespace(code="FACT_SPECULATION_AS_FACT", location=location, evidence=evidence)


def _outcome(*, releases, findings=()):
    return SimpleNamespace(
        releases=releases,
        decision=SimpleNamespace(decision="PASS" if releases else "FAIL_CLOSED",
                                 reasons=[] if releases else ["FACT_SPECULATION_AS_FACT@body#3"]),
        record=SimpleNamespace(blocking_reasons=[] if releases else ["x"]),
        checks={"fact_checker": SimpleNamespace(findings=list(findings))})


class ReviewSpy:
    def __init__(self, outcomes):
        self.outcomes = list(outcomes)
        self.calls = []

    def __call__(self, *, task_id, draft, topic, task, revision_round=0):
        self.calls.append({"round": revision_round, "body": draft.body})
        return self.outcomes.pop(0)


def _task(status=QUALITY_PASSED, body=None, trend_id=""):
    return SimpleNamespace(
        task_id="a13c441ba5524db9aafc1f0279b0725e", status=status, trend_id=trend_id,
        content_type="article",
        payload={"content": {"content_type": "article", "title": "网球总决赛开赛",
                             "body": body if body is not None else _body_with_label(),
                             "extra": {"ai_label_applied": True}}})


@pytest.fixture
def media_ok(monkeypatch):
    calls = []

    # D-060 第 2 项（D-045 测试替身调整）：revise 现向 evaluate_media 传 payload=，替身补收该关键字参数（不改断言）
    def fake(registry, key, payload=None):
        calls.append(key)
        return {"media_ok": True, "license_ok": True, "reasons": []}
    monkeypatch.setattr(ip, "evaluate_media", fake)
    return calls


# D-053 第 1 项反转（D-045 方式）。原名 ``test_revise_success_only_flagged_sentence_changes``，
# 原用模型回复 REWRITE + "。"（含「从公开信息看」）并断言正文 == body.replace(FLAGGED, REWRITE)。
# 现该回复不过收窄校验（会走兜底删句），改用 REWRITE_NARROW，其余断言不变。
# D-054 第 1 项再反转（D-045 方式：改名、注释、不删）。上一名 ``…_narrow_d053``，
# 原断言：模型调用 1 次、只把被标记句交给模型、正文 == body.replace(FLAGGED, REWRITE_NARROW)、
# changes == [{"before": FLAGGED, "after": REWRITE_NARROW}]。现 revise 只整句删除、不调用模型：
# 断言模型 0 次调用、正文 == 删去「FLAGGED。」整句、changes 为 delete，其余（两轮复审、只写 1 次、
# 前后缀字节不变、素材取键）与原断言相同。
def test_revise_success_delete_only_no_model_call_d054(media_ok):
    task = _task()
    body = task.payload["content"]["body"]
    client = MockModelClient([{"rewritten": REWRITE_NARROW + "。"}])
    review = ReviewSpy([_outcome(releases=False, findings=[_finding()]),
                        _outcome(releases=True)])
    q = FakeQueue()
    out = sr_mod.revise_task(task=task, queue=q, client=client, review_fn=review,
                             media_registry=object(), topic={})
    assert out["ok"] is True and out["status"] == READY and out["promoted"] is True
    # 不调用模型（改稿费用为 0）
    assert client.calls == [] and out["llm_calls"] == 0
    # 重审：第 0 轮 → 第 1 轮，至多 1 轮
    assert [c["round"] for c in review.calls] == [0, 1]
    new_body = review.calls[1]["body"]
    i = body.index(FLAGGED)
    assert new_body == body[:i] + body[i + len(FLAGGED) + 1:]
    assert REWRITE_NARROW not in new_body and FLAGGED not in new_body
    assert new_body.encode("utf-8")[:len(body[:i].encode("utf-8"))] == body[:i].encode("utf-8")
    assert new_body.endswith(body[i + len(FLAGGED) + 1:])
    # 写库：QUALITY_PASSED→READY，正文为删句后版本
    assert len(q.updates) == 1
    tid, status, payload = q.updates[0]
    assert status == READY and payload["content"]["body"] == new_body
    assert payload["revision"]["round"] == 1 and payload["revision"]["mode"] == "delete"
    assert payload["revision"]["changes"] == [{"mode": "delete", "before": FLAGGED + "。"}]
    assert media_ok == ["a13c441ba5524db9aafc1f0279b0725e"]


def test_media_key_follows_gate_trend_or_task(media_ok):
    task = _task(trend_id="tr-1")
    sr_mod.revise_task(task=task, queue=FakeQueue(),
                       client=MockModelClient([{"rewritten": REWRITE}]),
                       review_fn=ReviewSpy([_outcome(releases=False, findings=[_finding()]),
                                            _outcome(releases=True)]),
                       media_registry=object())
    assert media_ok == ["tr-1"]


def test_second_review_fails_keeps_state_no_write(media_ok):
    q = FakeQueue()
    out = sr_mod.revise_task(
        task=_task(), queue=q, client=MockModelClient([{"rewritten": REWRITE}]),
        review_fn=ReviewSpy([_outcome(releases=False, findings=[_finding()]),
                             _outcome(releases=False)]),
        media_registry=object())
    assert out["ok"] is False and out["status"] == QUALITY_PASSED
    assert q.updates == []
    assert media_ok == []


@pytest.mark.parametrize("reply", [
    {"rewritten": "这意味着总决赛表现可能很重要"},
    {"rewritten": "总决赛表现关系到单站荣誉"},
    {"rewritten": "从公开信息看，可能影响3000积分"},
    {"other": "x"},
    "not json",
    ModelTimeout("t"),
])
# D-053 第 1 项反转（D-045 方式）。原名 ``test_bad_rewrite_fails_closed_no_second_review``，
# 原断言：改写不合格 → 不复审（review 只调用 1 次）、不写库。
# 现改写不合格走兜底：整句删除被标记句后复审第 1 轮（review 调用 2 次）；此处复审不过 → 仍不写库。
def test_bad_rewrite_falls_back_to_delete_then_review_d053(media_ok, reply):
    q = FakeQueue()
    task = _task()
    body = task.payload["content"]["body"]
    review = ReviewSpy([_outcome(releases=False, findings=[_finding()]),
                        _outcome(releases=False)])
    out = sr_mod.revise_task(task=task, queue=q, client=MockModelClient([reply]),
                             review_fn=review, media_registry=object())
    assert out["ok"] is False and out["status"] == QUALITY_PASSED
    assert q.updates == [] and len(review.calls) == 2
    assert out["mode"] == "delete"
    assert FLAGGED not in review.calls[1]["body"]
    assert review.calls[1]["body"] == sr_mod.delete_sentences(
        body, [(body.index(FLAGGED), body.index(FLAGGED) + len(FLAGGED))])


@pytest.mark.parametrize("status", ["READY", "NEEDS_HUMAN", "GENERATED", "", "quality_passed"])
def test_only_quality_passed(status):
    client = MockModelClient([])
    review = ReviewSpy([])
    q = FakeQueue()
    out = sr_mod.revise_task(task=_task(status=status), queue=q, client=client,
                             review_fn=review)
    assert out["ok"] is False and q.updates == [] and review.calls == [] and client.calls == []


def test_no_flag_no_model_call():
    client = MockModelClient([])
    q = FakeQueue()
    out = sr_mod.revise_task(task=_task(), queue=q, client=client,
                             review_fn=ReviewSpy([_outcome(releases=False)]))
    assert out["ok"] is False and client.calls == [] and q.updates == []


@pytest.mark.parametrize("finding", [
    _finding(location="title"),
    _finding(location="facts#1"),
    _finding(evidence="正文里没有的句子这意味着什么"),
    _finding(evidence=""),
])
def test_unlocatable_or_non_body_fails_closed(finding):
    client = MockModelClient([])
    q = FakeQueue()
    out = sr_mod.revise_task(task=_task(), queue=q, client=client,
                             review_fn=ReviewSpy([_outcome(releases=False, findings=[finding])]))
    assert out["ok"] is False and client.calls == [] and q.updates == []


def test_too_many_flagged_sentences_fails_closed():
    body = "。".join(f"这意味着第{i}点" for i in range(4)) + "。\n\n" + LABEL
    findings = [_finding(evidence=f"这意味着第{i}点") for i in range(4)]
    client = MockModelClient([])
    out = sr_mod.revise_task(task=_task(body=body), queue=FakeQueue(), client=client,
                             review_fn=ReviewSpy([_outcome(releases=False, findings=findings)]))
    assert out["ok"] is False and client.calls == []


def test_label_or_media_failure_keeps_state(monkeypatch):
    q = FakeQueue()
    # D-060 第 2 项（D-045 测试替身调整）：revise 现向 evaluate_media 传 payload=，替身补收该关键字参数（不改断言）
    monkeypatch.setattr(ip, "evaluate_media",
                        lambda r, k, payload=None: {"media_ok": False, "license_ok": True, "reasons": ["x"]})
    out = sr_mod.revise_task(
        task=_task(), queue=q, client=MockModelClient([{"rewritten": REWRITE}]),
        review_fn=ReviewSpy([_outcome(releases=False, findings=[_finding()]),
                             _outcome(releases=True)]), media_registry=object())
    assert out["ok"] is False and q.updates == []
    # 无标准末段：显式标识不过
    # D-060 第 2 项（D-045 测试替身调整）：revise 现向 evaluate_media 传 payload=，替身补收该关键字参数（不改断言）
    monkeypatch.setattr(ip, "evaluate_media",
                        lambda r, k, payload=None: {"media_ok": True, "license_ok": True, "reasons": []})
    out2 = sr_mod.revise_task(
        task=_task(body=_tennis_body()), queue=q,
        client=MockModelClient([{"rewritten": REWRITE}]),
        review_fn=ReviewSpy([_outcome(releases=False, findings=[_finding()]),
                             _outcome(releases=True)]), media_registry=object())
    assert out2["ok"] is False and q.updates == []


def test_no_client_or_review_fails_closed():
    q = FakeQueue()
    assert sr_mod.revise_task(task=_task(), queue=q, client=None,
                              review_fn=ReviewSpy([]))["ok"] is False
    assert sr_mod.revise_task(task=_task(), queue=q, client=MockModelClient([]),
                              review_fn=None)["ok"] is False
    assert q.updates == []


# ---------------- CLI ----------------
def test_parser_has_revise():
    import ttauto.cli as cli
    args = cli.build_parser().parse_args(["revise", "a13c441ba5524db9aafc1f0279b0725e", "--json"])
    assert args.func is cli.cmd_revise
    assert args.task_ids == ["a13c441ba5524db9aafc1f0279b0725e"] and args.json is True


def test_cli_revise_respects_db_write_guard(monkeypatch):
    import ttauto.cli as cli

    class Refused(Exception):
        pass

    built = []
    monkeypatch.setattr(cli, "load_config", lambda *_a, **_k: SimpleNamespace(
        app=SimpleNamespace(log_level="INFO", timezone="Asia/Shanghai", mode="dry_run")))

    def guard(config, *, what=""):
        raise Refused(what)
    monkeypatch.setattr(cli, "_assert_queue_write_allowed", guard)
    monkeypatch.setattr(cli, "_build_queue", lambda c: built.append(1))
    with pytest.raises(Refused):
        cli.cmd_revise(SimpleNamespace(config=None, task_ids=["x"], json=True))
    assert built == []


# D-053 第 1 项反转（D-045 方式）。原名 ``test_cli_revise_end_to_end_mocked``，原 mock 回复为
# REWRITE（含「从公开信息看」）并断言 REWRITE 出现在复审正文中；现改用 REWRITE_NARROW，断言不变。
# D-054 第 1 项再反转（D-045 方式）。上一名 ``test_cli_revise_end_to_end_mocked_narrow_d053``，
# 原断言 ``REWRITE in review_calls[1][3]``；现断言改写文本与原推测句都不在复审正文中、模型 0 次调用。
def test_cli_revise_end_to_end_mocked_delete_only_d054(monkeypatch, tmp_path, capsys, media_ok):
    REWRITE = REWRITE_NARROW  # noqa: N806
    import content_quality
    import ttauto.cli as cli
    import ttauto.paths as paths
    import ttauto.writer.model_client as mcmod

    task = _task()
    q = FakeQueue()
    q.get_task = lambda tid: task
    q.init_db = lambda: None
    q.close = lambda: None
    review_calls = []
    outcomes = [_outcome(releases=False, findings=[_finding()]), _outcome(releases=True)]

    class _Orch:
        def __init__(self, **kw):
            pass

        def review(self, ctx, revision_round=0, allow_revision=True):
            review_calls.append((revision_round, allow_revision, ctx.version, ctx.body))
            return outcomes.pop(0)

    cfg = SimpleNamespace(app=SimpleNamespace(log_level="INFO", timezone="Asia/Shanghai",
                                              mode="dry_run"), quality=None,
                          collector=SimpleNamespace(sources=[]))
    monkeypatch.setattr(cli, "load_config", lambda *_a, **_k: cfg)
    monkeypatch.setattr(cli, "_assert_queue_write_allowed", lambda c, what="": None)
    monkeypatch.setattr(cli, "setup_logging", lambda *a, **k: None)
    monkeypatch.setattr(cli, "_build_queue", lambda c: q)
    monkeypatch.setattr(cli, "_build_media_service", lambda c: (
        SimpleNamespace(list_by_trend=lambda k: [], close=lambda: None), None))
    monkeypatch.setattr(cli, "_cq_review_topic", lambda t, a=None: {"title": "t"})
    monkeypatch.setattr(cli, "adapter_key_by_name", lambda c: {})
    monkeypatch.setattr(content_quality, "ReviewOrchestrator", _Orch)
    monkeypatch.setattr(content_quality, "AuditRecorder", lambda *a, **k: SimpleNamespace())
    monkeypatch.setattr(paths, "resolve_project_path", lambda p: tmp_path / "review")
    client = MockModelClient([{"rewritten": REWRITE}])
    monkeypatch.setattr(mcmod, "build_model_client", lambda c: client)
    # D-065 第 2 项（D-045 测试替身调整，不改断言）：cmd_revise 现在删句后必走 C3（c3_fn → cli._c3_errors），
    # 替身 cfg 跑不了真实 validator，这里把 C3 打桩为通过并记录调用；C3 不通过的情形见 test_p5_d065_*。
    c3_seen = []
    monkeypatch.setattr(cli, "_c3_errors", lambda c, qq, t, d, tp: c3_seen.append(d.body) or [])
    rc = cli.cmd_revise(SimpleNamespace(config=None, task_ids=[task.task_id], json=True))
    out = json.loads(capsys.readouterr().out)
    assert len(c3_seen) == 1 and FLAGGED not in c3_seen[0]
    assert rc == 0
    assert out["results"][0]["ok"] is True and out["results"][0]["status"] == READY
    assert [(r, a, v) for r, a, v, _ in review_calls] == [(0, False, 1), (1, False, 2)]
    assert REWRITE not in review_calls[1][3] and FLAGGED not in review_calls[1][3]
    assert client.calls == []
    assert q.updates and q.updates[0][1] == READY
