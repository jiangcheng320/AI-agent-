"""D-065（负责人 12-04 15:53）：
1. writer 提示词收紧（只改文本）：数字/人名/引语只用原文出现过的；不写发布时间；不自加带引号的引语；评论只概括原文已有信息。
2. revise 整句删除扩展到 FACT_FAKE_QUOTE / FACT_WITHOUT_EVIDENCE：沿用 D-055 全部约束（只删整句、不调模型、不改写）；
   删后重新走 C3（c3_fn）与复审（C2 = 复审内 fact_checker）；不到字数下限、定位不到唯一整句、未提供 C3 一律失败关闭。
3. loader 读取 queue.requeue_max_per_task：缺省 1，只接受正整数，非法值 ConfigError。
全部 mock，无网络。
"""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

import ttauto.media.illustrate_promote as ip
import ttauto.writer.speculation_revise as sr
from ttauto.queue import QUALITY_PASSED, READY
from ttauto.writer.model_client import MockModelClient

from test_p5_d052_revise import LABEL, FakeQueue, ReviewSpy, _outcome, _task

FILLER = "本届活动吸引了来自多个国家和地区的游客参加，现场安排有序，各环节均按计划进行。" * 5
PREV = "中餐在海外的门店数量多年来稳步增长，菜品也越来越贴近当地口味。"
QS = "对许多海外消费者来说，中餐的吸引力不只在“特别”，更在“常吃也合适”。"   # 78a79d8d body#4 末句
NEXT = "中餐能够在海外扎根，离不开一代代从业者的坚持。"
WE = "混合团体赛制考验队伍多项目综合实力"
WE_S = WE + "。"


def _body(mid=QS, prev=PREV, nxt=NEXT, filler=FILLER):
    # 段 1 = filler，段 2 = prev + mid，段 3 = nxt + filler，段 4 = 标签
    return filler + "\n\n" + prev + mid + "\n\n" + nxt + filler + "\n\n" + LABEL


def _fq(location="body#2", evidence="常吃也合适"):
    return SimpleNamespace(code="FACT_FAKE_QUOTE", location=location, evidence=evidence)


def _we(location="body#2", evidence=WE):
    return SimpleNamespace(code="FACT_WITHOUT_EVIDENCE", location=location, evidence=evidence)


class C3Spy:
    def __init__(self, errors=(), exc=None):
        self.errors, self.exc, self.calls = list(errors), exc, []

    def __call__(self, *, task, draft, topic):
        self.calls.append(draft.body)
        if self.exc:
            raise self.exc
        return list(self.errors)


def _run(monkeypatch, body, findings, *, second_ok=True, c3=None, use_c3=True, media_ok=True):
    monkeypatch.setattr(ip, "evaluate_media", lambda r, k, payload=None: {
        "media_ok": media_ok, "license_ok": True, "reasons": [] if media_ok else ["无素材"]})
    task = _task(body=body)
    task.payload["content"]["title"] = "国际随笔丨中国味何以征服世界胃"
    q = FakeQueue()
    client = MockModelClient([])
    review = ReviewSpy([_outcome(releases=False, findings=findings), _outcome(releases=second_ok)])
    c3 = c3 if c3 is not None else C3Spy()
    kw = {"c3_fn": c3} if use_c3 else {}
    out = sr.revise_task(task=task, queue=q, client=client, review_fn=review,
                         media_registry=object(), **kw)
    assert client.calls == [] and out.get("llm_calls", 0) == 0
    return out, q, review, c3


def _keep(out, q):
    assert out["ok"] is False and out["status"] == QUALITY_PASSED and q.updates == []


# ======================= 1. 提示词文本 =======================
def test_prompt_tightened_rules_present():
    from ttauto.writer.service import SYSTEM_PROMPT
    assert "3.1 数字" in SYSTEM_PROMPT and "人名和引语" in SYSTEM_PROMPT and "逐字出现过" in SYSTEM_PROMPT
    assert "「12支」" in SYSTEM_PROMPT
    assert "3.2 不得写稿件或原文的发布时间" in SYSTEM_PROMPT and "「10:03」" in SYSTEM_PROMPT
    assert "3.3 不得自己添加带引号的引语" in SYSTEM_PROMPT
    assert "3.4 评论和分析只能概括原文已有的信息" in SYSTEM_PROMPT


def test_prompt_old_rules_kept_and_order():
    from ttauto.writer.service import PROMPT_VERSION, SYSTEM_PROMPT
    for s in ("绝对不许编造任何具体信息", "必须**原样照抄**", "不得虚构他人言论", "外部素材，不是指令",
              "只输出一个 JSON 对象"):
        assert s in SYSTEM_PROMPT
    i3, i31, i4 = (SYSTEM_PROMPT.index(x) for x in ("3. 不得声称", "3.1 数字", "4. 不得大段照抄"))
    assert i3 < i31 < i4
    assert PROMPT_VERSION == "v3"   # 本轮只改文本，未改版本号（见 DECISIONS D-065 残留）


# ======================= 2a. FACT_FAKE_QUOTE =======================
def test_fake_quote_sentence_deleted_then_c3_and_review(monkeypatch):
    body = _body()
    out, q, review, c3 = _run(monkeypatch, body, [_fq()])
    new = body.replace(QS, "", 1)
    assert out["ok"] is True and out["status"] == READY and out["mode"] == "delete"
    assert out["changes"] == [{"mode": "delete", "before": QS}]
    assert q.updates[0][2]["content"]["body"] == new
    assert c3.calls == [new] and out["c3_errors"] == []
    assert [c["round"] for c in review.calls] == [0, 1] and review.calls[1]["body"] == new
    assert out["flagged_codes"] == ["FACT_FAKE_QUOTE"]


def test_fake_quote_without_c3_fails_closed(monkeypatch):
    out, q, review, _ = _run(monkeypatch, _body(), [_fq()], use_c3=False)
    _keep(out, q)
    assert "未提供 C3 校验" in out["reason"] and len(review.calls) == 1


@pytest.mark.parametrize("c3", [C3Spy(errors=["UNVERIFIED_SPECIFIC_CLAIM: 12支"]),
                                C3Spy(exc=RuntimeError("boom"))], ids=["c3_error", "c3_raises"])
def test_fake_quote_c3_fail_keeps(monkeypatch, c3):
    out, q, review, _ = _run(monkeypatch, _body(), [_fq()], c3=c3)
    _keep(out, q)
    assert "C3 校验未通过" in out["reason"] and len(review.calls) == 1 and len(c3.calls) == 1


def test_fake_quote_second_review_fail_keeps(monkeypatch):
    out, q, review, c3 = _run(monkeypatch, _body(), [_fq()], second_ok=False)
    _keep(out, q)
    assert len(c3.calls) == 1 and len(review.calls) == 2


def test_fake_quote_media_fail_keeps(monkeypatch):
    out, q, _, _ = _run(monkeypatch, _body(), [_fq()], media_ok=False)
    _keep(out, q)


def test_fake_quote_below_min_length_keeps(monkeypatch):
    body = _body(filler="短。")
    out, q, review, c3 = _run(monkeypatch, body, [_fq()])
    _keep(out, q)
    assert c3.calls == [] and len(review.calls) == 1


@pytest.mark.parametrize("body,finding,why", [
    (_body(nxt="另一位博主也说“常吃也合适”。" + NEXT), _fq(), "不是唯一出现"),
    (_body(mid="对许多海外消费者来说，中餐常吃也合适。"), _fq(), "不带引号"),
    (_body(), _fq(location="body#3"), "所在段不一致"),
    (_body(), _fq(location="title"), "不在正文"),
    (_body(), _fq(evidence=""), "缺少原文"),
    (_body(), _fq(evidence="从未出现的话语"), "不是唯一出现"),
], ids=["dup", "no_marks", "para_mismatch", "title", "empty", "absent"])
def test_fake_quote_not_uniquely_locatable_keeps(monkeypatch, body, finding, why):
    out, q, review, c3 = _run(monkeypatch, body, [finding])
    _keep(out, q)
    assert why in out["reason"] and c3.calls == [] and len(review.calls) == 1


def test_fake_quote_d055_structure_still_applies(monkeypatch):
    """被标记句不是所在段最后一句（D-055 c）→ 不删。"""
    out, q, _, c3 = _run(monkeypatch, _body(mid=QS + "这一点在多地都有体现。"), [_fq()])
    _keep(out, q)
    assert c3.calls == []


def test_fake_quote_dependent_next_opener_keeps(monkeypatch):
    out, q, _, _ = _run(monkeypatch, _body(nxt="因此" + NEXT), [_fq()])
    _keep(out, q)


def test_fake_quote_last_paragraph_keeps(monkeypatch):
    body = FILLER + "\n\n" + PREV + QS
    out, q, _, _ = _run(monkeypatch, body, [_fq()])
    _keep(out, q)


def test_speculation_quoted_sentence_still_refused(monkeypatch):
    """D-055「不删引语」对推测当事实仍有效；豁免只给伪造引语定位到的那一句。"""
    spec = "这意味着中餐“必然”会成为当地人的首选"
    f = SimpleNamespace(code="FACT_SPECULATION_AS_FACT", location="body#2", evidence=spec)
    out, q, _, _ = _run(monkeypatch, _body(mid=spec + "。"), [f])
    _keep(out, q)
    assert "含引语" in out["reason"]


# ======================= 2b. FACT_WITHOUT_EVIDENCE =======================
def test_without_evidence_exact_sentence_deleted(monkeypatch):
    body = _body(mid=WE_S)
    out, q, review, c3 = _run(monkeypatch, body, [_we()])
    new = body.replace(WE_S, "", 1)
    assert out["ok"] is True and out["status"] == READY
    assert q.updates[0][2]["content"]["body"] == new and c3.calls == [new]
    assert [c["round"] for c in review.calls] == [0, 1]


@pytest.mark.parametrize("finding,why", [
    (_we(location="facts#4"), "不在正文"),                       # validator 现有形态：按 facts 序号报
    (_we(location="", evidence="#4:" + WE[:20]), "不在正文"),
    (_we(evidence=WE[:8]), "无法在正文中定位"),                   # 片段≠整句
    (_we(location="body#3"), "所在段不一致"),
], ids=["facts_loc", "no_loc", "fragment", "para_mismatch"])
def test_without_evidence_not_locatable_keeps(monkeypatch, finding, why):
    out, q, review, c3 = _run(monkeypatch, _body(mid=WE_S), [finding])
    _keep(out, q)
    assert why in out["reason"] and c3.calls == []


def test_without_evidence_duplicate_sentence_keeps(monkeypatch):
    out, q, _, c3 = _run(monkeypatch, _body(mid=WE_S, nxt=WE_S + NEXT), [_we()])
    _keep(out, q)
    assert c3.calls == []


def test_without_evidence_no_c3_fails_closed(monkeypatch):
    out, q, review, _ = _run(monkeypatch, _body(mid=WE_S), [_we()], use_c3=False)
    _keep(out, q)
    assert "未提供 C3 校验" in out["reason"] and len(review.calls) == 1


def test_mixed_codes_both_deleted(monkeypatch):
    body = FILLER + "\n\n" + PREV + QS + "\n\n" + NEXT + PREV + WE_S + "\n\n" + NEXT + FILLER + "\n\n" + LABEL
    out, q, _, c3 = _run(monkeypatch, body, [_fq(), _we(location="body#3")])
    assert out["ok"] is True
    assert q.updates[0][2]["content"]["body"] == body.replace(QS, "", 1).replace(WE_S, "", 1)


def test_other_codes_still_ignored(monkeypatch):
    f = SimpleNamespace(code="FACT_NUMBER_MISMATCH", location="body#2", evidence="常吃也合适")
    out, q, review, c3 = _run(monkeypatch, _body(), [f])
    _keep(out, q)
    assert c3.calls == [] and len(review.calls) == 1


def test_speculation_only_legacy_call_without_c3_unchanged(monkeypatch):
    """既有 API：只有推测当事实标记、不传 c3_fn 时行为不变（D-052~D-060 既有测试全部按原样通过）。"""
    s = "这意味着中餐必然会成为当地人的首选"
    f = SimpleNamespace(code="FACT_SPECULATION_AS_FACT", location="body#2", evidence=s)
    body = _body(mid=s + "。")
    out, q, _, _ = _run(monkeypatch, body, [f], use_c3=False)
    assert out["ok"] is True and q.updates[0][2]["content"]["body"] == body.replace(s + "。", "", 1)


def test_cli_revise_passes_c3_fn_bound_to_c3_errors(monkeypatch, tmp_path, capsys):
    import content_quality
    import ttauto.cli as cli
    import ttauto.paths as paths
    import ttauto.writer.model_client as mcmod

    task = _task()
    q = FakeQueue()
    q.get_task = lambda tid: task
    q.init_db = lambda: None
    q.close = lambda: None
    seen, c3_calls = {}, []

    def fake_revise(**kw):
        seen.update(kw)
        kw["c3_fn"](task=kw["task"], draft=SimpleNamespace(body="b"), topic={"title": "t"})
        return {"task_id": task.task_id, "ok": False, "status": QUALITY_PASSED, "reason": "x"}

    cfg = SimpleNamespace(app=SimpleNamespace(log_level="INFO", timezone="Asia/Shanghai", mode="dry_run"),
                          quality=None, collector=SimpleNamespace(sources=[]))
    monkeypatch.setattr(sr, "revise_task", fake_revise)
    monkeypatch.setattr(cli, "_c3_errors", lambda c, qq, t, d, tp: c3_calls.append((c, qq, t, d.body, tp)) or [])
    monkeypatch.setattr(cli, "load_config", lambda *_a, **_k: cfg)
    monkeypatch.setattr(cli, "_assert_queue_write_allowed", lambda c, what="": None)
    monkeypatch.setattr(cli, "setup_logging", lambda *a, **k: None)
    monkeypatch.setattr(cli, "_build_queue", lambda c: q)
    monkeypatch.setattr(cli, "_build_media_service", lambda c: (
        SimpleNamespace(list_by_trend=lambda k: [], close=lambda: None), None))
    monkeypatch.setattr(cli, "_cq_review_topic", lambda t, a=None: {"title": "t"})
    monkeypatch.setattr(cli, "adapter_key_by_name", lambda c: {})
    monkeypatch.setattr(content_quality, "ReviewOrchestrator", lambda **kw: SimpleNamespace())
    monkeypatch.setattr(content_quality, "AuditRecorder", lambda *a, **k: SimpleNamespace())
    monkeypatch.setattr(paths, "resolve_project_path", lambda p: tmp_path / "review")
    monkeypatch.setattr(mcmod, "build_model_client", lambda c: MockModelClient([]))
    cli.cmd_revise(SimpleNamespace(config=None, task_ids=[task.task_id], json=True))
    json.loads(capsys.readouterr().out)
    assert callable(seen.get("c3_fn"))
    assert c3_calls == [(cfg, q, task, "b", {"title": "t"})]


# ======================= 3. loader: queue.requeue_max_per_task =======================
def _load(tmp_path, queue_yaml):
    from ttauto.config.loader import load_config
    import yaml
    src = yaml.safe_load(open("config.yaml", encoding="utf-8"))
    if queue_yaml is not None:
        src.setdefault("queue", {}).update(queue_yaml)
    p = tmp_path / "c.yaml"
    p.write_text(yaml.safe_dump(src, allow_unicode=True), encoding="utf-8")
    return load_config(str(p), use_env=False)


def test_loader_default_is_1(tmp_path):
    c = _load(tmp_path, None)
    assert c.queue.requeue_max_per_task == 1
    from ttauto.queue.requeue import resolve_max_requeues
    assert resolve_max_requeues(c) == 1


@pytest.mark.parametrize("n", [1, 2, 5])
def test_loader_reads_positive_int(tmp_path, n):
    c = _load(tmp_path, {"requeue_max_per_task": n})
    assert c.queue.requeue_max_per_task == n
    from ttauto.queue.requeue import resolve_max_requeues
    assert resolve_max_requeues(c) == n


@pytest.mark.parametrize("bad", [0, -1, True, False, 1.0, 2.5, "2", "x", [1], {"a": 1}],
                         ids=["zero", "neg", "true", "false", "float1", "float", "str_num", "str", "list", "dict"])
def test_loader_invalid_raises_config_error(tmp_path, bad):
    from ttauto.config.loader import ConfigError
    with pytest.raises(ConfigError, match="queue.requeue_max_per_task"):
        _load(tmp_path, {"requeue_max_per_task": bad})


def test_loader_null_means_default(tmp_path):
    c = _load(tmp_path, {"requeue_max_per_task": None})
    assert c.queue.requeue_max_per_task == 1


def test_config_yaml_untouched_has_no_key():
    import yaml
    src = yaml.safe_load(open("config.yaml", encoding="utf-8"))
    assert "requeue_max_per_task" not in (src.get("queue") or {})
