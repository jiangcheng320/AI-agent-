"""D-063（负责人 12-04 12:38）：受控重排入口 requeue-failed（FAILED → SELECTED）。

允许路径：模型/网络类失败（ModelTimeout、ModelConnectionError、ModelHTTPError 5xx）+ 新鲜 + 未超次数 → SELECTED，
审计追加进 payload.requeue.history，原失败记录保留。拒绝路径：非模型失败、非 FAILED、超时效、超次数、无法归类、
事务内任一步失败（库字节不变，同 D-060 R1 故障注入断言）。全部离线，时钟注入（上海时间）。
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from ttauto.queue import COLLECTED, SELECTED, TaskQueue
from ttauto.queue import requeue as rq
from ttauto.queue import status as st

from _seed_helpers import TRUSTED_ADAPTER, TRUSTED_URL, write_topic_pass

SH = timezone(timedelta(hours=8))
T0 = datetime(2026, 12, 4, 10, 0, tzinfo=SH)
NOW = (T0 + timedelta(hours=2)).isoformat()
STALE = (T0 + timedelta(days=8)).isoformat()
#: D-063b B1：新鲜度与审计时间一律用真实时钟。测试里把「真实时钟」（topic_review 的系统时间来源）固定为
#: T0+3h（与注入的 NOW 不同，便于区分两者）；原先这些用例的新鲜度只看注入的 now（夹具时间写死 12-04，
#: 不固定真实时钟会在 7 天后过期）。夹具适配，断言见各用例。
REAL = (T0 + timedelta(hours=3)).isoformat()


class _PinnedDT(datetime):
    @classmethod
    def now(cls, tz=None):
        real = datetime.fromisoformat(REAL)
        return real.astimezone(tz) if tz else real.replace(tzinfo=None)


@pytest.fixture(autouse=True)
def _pin_real_clock(monkeypatch):
    from ttauto.queue import topic_review
    monkeypatch.setattr(topic_review, "datetime", _PinnedDT)
    monkeypatch.setattr(topic_review, "now_iso", lambda *a, **k: REAL)


def _gen(error_type, error, status="FAILED"):
    return {"ok": False, "status": status, "model_status": "", "is_ai": True, "model": "m", "provider": "p",
            "error_type": error_type, "error": error, "prompt_version": "v"}


def _failed_task(q, *, error_type="ModelTimeout", error="模型调用超时（60s）", gen_status="FAILED",
                 extra_payload=None, last_error=None, title="d063 测试题"):
    payload = {"title": title, "source": "douyin_billboard_word", "adapter_key": TRUSTED_ADAPTER,
               "source_url": TRUSTED_URL, "trend_id": "tr-d063", "hot_value": 100000, "rank": 1,
               "collected_at": T0.isoformat(), "extra": {}}
    task, _ = q.create_task(task_type="hotspot", dedup_key=f"d063-{title}", title=title,
                            source=payload["source"], source_url=TRUSTED_URL, trend_id="tr-d063",
                            payload=payload, status=COLLECTED)
    write_topic_pass(q, task, checked_at=(T0 + timedelta(minutes=5)).isoformat())
    q.update_status(task.task_id, SELECTED, now=(T0 + timedelta(minutes=10)).isoformat())
    patch = {"generation": _gen(error_type, error, gen_status), "asset_link_ids": []}
    patch.update(extra_payload or {})
    le = last_error if last_error is not None else f"生成失败（{gen_status}）：{error}"
    q.update_status(task.task_id, st.FAILED, error=le, payload=patch)
    return q.get_task(task.task_id)


@pytest.fixture
def q(tmp_path):
    queue = TaskQueue(tmp_path / "q.db", timezone="Asia/Shanghai")
    queue.init_db()
    return queue


def _snap(q):
    q.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    p = q.db_path
    data = open(p, "rb").read()
    dump = "\n".join(sqlite3.connect(p).iterdump())
    return hashlib.sha256(data).hexdigest(), hashlib.sha256(dump.encode()).hexdigest()


# ---------------- 允许路径 ----------------
@pytest.mark.parametrize("etype,err", [
    ("ModelTimeout", "模型调用超时（60s）"),
    ("ModelConnectionError", "模型连接失败：ConnectionError: x"),
    ("ModelHTTPError", "模型返回 HTTP 503：busy"),
    ("ModelHTTPError", "模型返回 HTTP 500："),
])
def test_d063_model_network_failure_requeued_with_audit_d063b(q, etype, err):
    # D-045 反转（D-063b B1）：原名 test_d063_model_network_failure_requeued_with_audit，原末行断言
    # entry["at"].startswith("2026-12-04T12:00:00")（= 注入的 now）。新口径：审计时间恒为真实时钟（此处固定为 REAL），
    # 注入的 now 只留痕在 clock_override。
    t = _failed_task(q, error_type=etype, error=err)
    before_gen = dict(t.payload["generation"]); before_last = t.last_error
    entry = rq.requeue_failed(q, t.task_id, reason="模型服务恢复", operator="ops-a", now=NOW)
    t2 = q.get_task(t.task_id)
    assert t2.status == SELECTED
    assert t2.last_error == before_last                         # 原失败记录保留
    assert t2.payload["generation"] == before_gen
    h = t2.payload["requeue"]["history"]
    assert t2.payload["requeue"]["count"] == 1 and len(h) == 1 and h[0] == entry
    assert entry["from_status"] == "FAILED" and entry["to_status"] == "SELECTED"
    assert entry["failure_error_type"] == etype and entry["failure_last_error"] == before_last
    assert entry["failure_generation"] == before_gen
    assert entry["operator"] == "ops-a" and entry["reason"] == "模型服务恢复"
    assert entry["at"].startswith("2026-12-04T13:00:00") and entry["at"].endswith("+08:00")
    assert entry["clock_override"].startswith("2026-12-04T12:00:00")
    assert t2.updated_at.startswith("2026-12-04T13:00:00")


# ---------------- 拒绝：非模型/网络类失败或无法归类 ----------------
@pytest.mark.parametrize("kw", [
    dict(error_type="ModelHTTPError", error="模型返回 HTTP 401：unauthorized"),
    dict(error_type="ModelHTTPError", error="模型返回 HTTP 429：rate"),
    dict(error_type="ModelHTTPError", error="模型返回 HTTP 404：x"),
    dict(error_type="ModelInvalidResponse", error="模型响应不是合法 JSON：x"),
    dict(error_type="ModelEmptyResponse", error="空"),
    dict(error_type="ModelNotConfigured", error="未配置", gen_status="BLOCKED"),
    dict(error_type="MaterialMissing", error="缺正文"),
    dict(error_type="MissingTopic", error="热点缺少标题"),
    dict(error_type="EvidenceBlocked", error="证据闸门拒绝生成 [EVIDENCE_FRESHNESS_STALE]"),
    dict(error_type="", error="x"),
    dict(error_type="ModelTimeoutX", error="x"),
    dict(extra_payload={"validation": {"ok": False}}),                     # 校验失败
    dict(extra_payload={"quality_check": {"ok": False}}),
    dict(extra_payload={"review": {"decision": "REJECT"}}),                # 事实核查/合规/版权审核
    dict(extra_payload={"ready_at": "x"}),
    dict(last_error="校验未通过：C2"),                                      # last_error 与生成记录不一致
    dict(last_error=""),
])
def test_d063_non_model_or_unclassifiable_failure_refused_db_unchanged(q, kw):
    t = _failed_task(q, **kw)
    snap = _snap(q)
    with pytest.raises(rq.RequeueRefused) as ei:
        rq.requeue_failed(q, t.task_id, reason="r", operator="ops", now=NOW)
    assert ei.value.code in ("FAILURE_NOT_MODEL", "FAILURE_UNCLASSIFIABLE")
    assert _snap(q) == snap and q.get_task(t.task_id).status == st.FAILED


def test_d063_missing_generation_record_refused(q):
    t = _failed_task(q)
    q.conn.execute("UPDATE tasks SET payload_json = ? WHERE task_id = ?",
                   (json.dumps({k: v for k, v in t.payload.items() if k != "generation"}), t.task_id))
    with pytest.raises(rq.RequeueRefused) as ei:
        rq.requeue_failed(q, t.task_id, reason="r", operator="ops", now=NOW)
    assert ei.value.code == "FAILURE_UNCLASSIFIABLE"


# ---------------- 拒绝：非 FAILED 状态 ----------------
@pytest.mark.parametrize("target", [st.READY, st.BLOCKED, st.REJECTED])
def test_d063_non_failed_status_refused(q, target):
    t = _failed_task(q)
    q.update_status(t.task_id, target)
    snap = _snap(q)
    with pytest.raises(rq.RequeueRefused) as ei:
        rq.requeue_failed(q, t.task_id, reason="r", operator="ops", now=NOW)
    assert ei.value.code == "NOT_FAILED" and _snap(q) == snap


def test_d063_selected_status_refused_and_unknown_task_refused(q):
    t = _failed_task(q)
    rq.requeue_failed(q, t.task_id, reason="r", operator="ops", now=NOW)
    with pytest.raises(rq.RequeueRefused) as ei:
        rq.requeue_failed(q, t.task_id, reason="r", operator="ops", now=NOW)
    assert ei.value.code == "NOT_FAILED"
    with pytest.raises(rq.RequeueRefused) as ei:
        rq.requeue_failed(q, "nope", reason="r", operator="ops", now=NOW)
    assert ei.value.code == "TASK_NOT_FOUND"


# ---------------- 拒绝：超时效（7 天，注入上海时钟） ----------------
@pytest.mark.parametrize("now", [STALE, (T0 + timedelta(days=7, hours=1)).isoformat()])
def test_d063_stale_topic_refused_db_unchanged(q, now):
    t = _failed_task(q)
    snap = _snap(q)
    with pytest.raises(rq.RequeueRefused) as ei:
        rq.requeue_failed(q, t.task_id, reason="r", operator="ops", now=now)
    assert ei.value.code == "TOPIC_NOT_FRESH" and _snap(q) == snap


# ---------------- 拒绝：超次数（缺省 1） ----------------
def test_d063_requeue_limit_default_one(q):
    t = _failed_task(q)
    rq.requeue_failed(q, t.task_id, reason="r1", operator="ops", now=NOW)
    q.update_status(t.task_id, st.FAILED, error="生成失败（FAILED）：模型调用超时（60s）",
                    payload={"generation": _gen("ModelTimeout", "模型调用超时（60s）")})
    snap = _snap(q)
    with pytest.raises(rq.RequeueRefused) as ei:
        rq.requeue_failed(q, t.task_id, reason="r2", operator="ops", now=NOW)
    assert ei.value.code == "REQUEUE_LIMIT" and _snap(q) == snap
    assert len(q.get_task(t.task_id).payload["requeue"]["history"]) == 1


def test_d063_limit_resolution_defaults_to_one_and_is_configurable():
    from types import SimpleNamespace as NS
    assert rq.resolve_max_requeues(None) == 1
    assert rq.resolve_max_requeues(NS()) == 1
    assert rq.resolve_max_requeues(NS(queue=NS())) == 1
    assert rq.resolve_max_requeues(NS(queue=NS(requeue_max_per_task=2))) == 2
    assert rq.resolve_max_requeues(NS(queue={"requeue_max_per_task": "x"})) == 1


def test_d063_configured_limit_two_allows_second_and_history_appends(q):
    t = _failed_task(q)
    rq.requeue_failed(q, t.task_id, reason="r1", operator="ops", now=NOW, max_requeues=2)
    q.update_status(t.task_id, st.FAILED, error="生成失败（FAILED）：模型连接失败：x",
                    payload={"generation": _gen("ModelConnectionError", "模型连接失败：x")})
    rq.requeue_failed(q, t.task_id, reason="r2", operator="ops", now=NOW, max_requeues=2)
    h = q.get_task(t.task_id).payload["requeue"]["history"]
    assert [e["reason"] for e in h] == ["r1", "r2"] and h[0]["failure_error_type"] == "ModelTimeout"
    assert h[1]["failure_error_type"] == "ModelConnectionError"


@pytest.mark.parametrize("reason,operator,code", [("", "ops", "REASON_REQUIRED"), ("  ", "ops", "REASON_REQUIRED"),
                                                  ("r", "", "OPERATOR_REQUIRED")])
def test_d063_reason_and_operator_required(q, reason, operator, code):
    t = _failed_task(q)
    snap = _snap(q)
    with pytest.raises(rq.RequeueRefused) as ei:
        rq.requeue_failed(q, t.task_id, reason=reason, operator=operator, now=NOW)
    assert ei.value.code == code and _snap(q) == snap


# ---------------- 事务回滚：写库后、提交前注入失败 → 库字节不变 ----------------
def test_d063_failure_before_commit_rolls_back_db_bytes_unchanged(q, monkeypatch):
    t = _failed_task(q)
    snap = _snap(q)

    def boom(conn, entry):
        assert conn.execute("SELECT status FROM tasks WHERE task_id=?", (t.task_id,)).fetchone()[0] == SELECTED
        raise RuntimeError("injected")
    monkeypatch.setattr(rq, "_pre_commit_hook", boom)
    with pytest.raises(RuntimeError):
        rq.requeue_failed(q, t.task_id, reason="r", operator="ops", now=NOW)
    monkeypatch.setattr(rq, "_pre_commit_hook", None)
    assert _snap(q) == snap
    t2 = q.get_task(t.task_id)
    assert t2.status == st.FAILED and "requeue" not in t2.payload


def test_d063_freshness_gate_exception_rolls_back(q, monkeypatch):
    t = _failed_task(q)
    snap = _snap(q)
    from ttauto.queue import topic_review

    def boom(*a, **k):
        raise RuntimeError("gate crashed")
    monkeypatch.setattr(topic_review, "require_pass", boom)
    with pytest.raises(RuntimeError):
        rq.requeue_failed(q, t.task_id, reason="r", operator="ops", now=NOW)
    monkeypatch.undo()
    assert _snap(q) == snap


# ---------------- 状态机本身不变 ----------------
def test_d063_state_machine_unchanged_failed_to_selected_not_generally_allowed(q):
    assert st.ALLOWED_TRANSITIONS[st.FAILED] == frozenset({st.READY, st.BLOCKED, st.REJECTED})
    t = _failed_task(q)
    with pytest.raises(Exception):
        q.update_status(t.task_id, SELECTED, now=NOW)
    assert q.get_task(t.task_id).status == st.FAILED


# ---------------- CLI ----------------
def test_d063_cli_requeue_and_refusal(tmp_path, monkeypatch, capsys):
    from ttauto.cli import main
    db = tmp_path / "cli.db"
    queue = TaskQueue(db, timezone="Asia/Shanghai"); queue.init_db()
    ok = _failed_task(queue, title="ok")
    bad = _failed_task(queue, title="bad", error_type="ModelInvalidResponse", error="坏 JSON")
    called = []
    import ttauto.publisher as pub
    monkeypatch.setattr(pub, "Publisher", lambda *a, **k: called.append(1), raising=False)
    rc = main(["requeue-failed", "--db", str(db), "--task", ok.task_id, "--reason", "恢复", "--operator", "ops",
               "--now", NOW, "--json"])
    out = json.loads(capsys.readouterr().out)
    assert rc == 0 and out["ok"] and out["code"] == "REQUEUED" and out["audit"]["operator"] == "ops"
    rc = main(["requeue-failed", "--db", str(db), "--task", bad.task_id, "--reason", "恢复", "--now", NOW, "--json"])
    out = json.loads(capsys.readouterr().out)
    assert rc == 1 and not out["ok"] and out["code"] == "FAILURE_NOT_MODEL"
    q2 = TaskQueue(db, timezone="Asia/Shanghai")
    assert q2.get_task(ok.task_id).status == SELECTED and q2.get_task(bad.task_id).status == st.FAILED
    assert called == []
