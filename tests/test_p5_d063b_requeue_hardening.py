"""D-063b（负责人 12-04 13:19）：requeue-failed 与单事务代理的加固。

覆盖 QA 报告 qa-cloud-4901966-report.md（sha 9e98df33…）中 D-063 的全部绕过例与 R-A：
B1 --now 只在 test 角色、须带时区，新鲜度与审计时间恒用真实时钟；B2 payload 顶层键与 generation 子键封闭白名单；
B3 error 非空字符串、requeue/history 结构与键名精确，异常失败关闭不重置次数；B4 事务代理不再原样转发 cursor()，
提交前校验事务未被提前结束、如实报告。全部离线（0 连接），库在 tmp_path。
"""
from __future__ import annotations

import hashlib
import inspect
import json
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from ttauto.queue import SELECTED, TaskQueue
from ttauto.queue import requeue as rq
from ttauto.queue import status as st
from ttauto.queue import store as qstore
from ttauto.queue import topic_review

from test_p5_d063_requeue_failed import NOW, T0, _failed_task, _gen, _snap

SH = timezone(timedelta(hours=8))


def _pin(monkeypatch, real_iso):
    class _DT(datetime):
        @classmethod
        def now(cls, tz=None):
            real = datetime.fromisoformat(real_iso)
            return real.astimezone(tz) if tz else real.replace(tzinfo=None)
    monkeypatch.setattr(topic_review, "datetime", _DT)
    monkeypatch.setattr(topic_review, "now_iso", lambda *a, **k: real_iso)


@pytest.fixture
def q(tmp_path):
    queue = TaskQueue(tmp_path / "q.db", timezone="Asia/Shanghai")
    queue.init_db()
    return queue


FRESH_REAL = (T0 + timedelta(hours=3)).isoformat()
STALE_REAL = (T0 + timedelta(days=14, hours=2)).isoformat()


def _refused(q, tid, code, **kw):
    snap = _snap(q)
    with pytest.raises(rq.RequeueRefused) as ei:
        rq.requeue_failed(q, tid, reason=kw.pop("reason", "r"), operator="ops", **kw)
    assert ei.value.code == code, (ei.value.code, ei.value.reason)
    assert _snap(q) == snap
    assert q.get_task(tid).status == st.FAILED
    return ei.value


# ======================= B1 --now =======================

def test_b1_stale_task_with_backdated_now_refused_real_clock_wins(q, monkeypatch):
    """QA 绕过例：过期任务带旧时钟 --now 2026-11-20 / T0+2h → 旧实现放行。现在真实时钟过期即拒。"""
    t = _failed_task(q)
    _pin(monkeypatch, STALE_REAL)
    for now in (NOW, "2026-11-20T12:00:00+08:00"):
        _refused(q, t.task_id, "TOPIC_NOT_FRESH", now=now)
    _refused(q, t.task_id, "TOPIC_NOT_FRESH")


def test_b1_naive_now_refused(q, monkeypatch):
    t = _failed_task(q)
    _pin(monkeypatch, FRESH_REAL)
    for now in ("2026-11-20T12:00:00", "2026-12-04T12:00:00", datetime(2026, 12, 4, 12, 0)):
        _refused(q, t.task_id, "NOW_INVALID", now=now)
    _refused(q, t.task_id, "NOW_INVALID", now="昨天")


@pytest.mark.parametrize("role", ["production", "", "unknown", "prod", "tester", "test2"])
def test_b1_now_refused_outside_test_role(q, monkeypatch, role):
    t = _failed_task(q)
    _pin(monkeypatch, FRESH_REAL)
    if role:
        monkeypatch.setenv("TTAUTO_DB_ROLE", role)
    else:
        monkeypatch.delenv("TTAUTO_DB_ROLE", raising=False)
    snap = _snap(q)
    with pytest.raises(rq.RequeueRefused) as ei:
        rq.requeue_failed(q, t.task_id, reason="r", operator="ops", now=NOW)
    assert ei.value.code == "NOW_NOT_ALLOWED"
    monkeypatch.setenv("TTAUTO_DB_ROLE", "test")
    assert _snap(q) == snap and q.get_task(t.task_id).status == st.FAILED


def test_b1_future_now_does_not_write_future_audit_time(q, monkeypatch):
    """QA 例：--now 2026-12-10（未来）被接受且审计写到未来。现在审计 at/updated_at 恒为真实时钟。"""
    t = _failed_task(q)
    _pin(monkeypatch, FRESH_REAL)
    entry = rq.requeue_failed(q, t.task_id, reason="r", operator="ops", now="2026-12-10T12:00:00+08:00")
    t2 = q.get_task(t.task_id)
    assert entry["at"] == FRESH_REAL and t2.updated_at == FRESH_REAL
    assert entry["clock_override"].startswith("2026-12-10T12:00:00")
    assert t2.payload["requeue"]["history"][0]["at"] == FRESH_REAL


def test_b1_override_is_additional_stricter_check(q, monkeypatch):
    """真实时钟新鲜、但 test 下给的 --now 已过期 → 也拒（两次都须通过）。"""
    t = _failed_task(q)
    _pin(monkeypatch, FRESH_REAL)
    _refused(q, t.task_id, "TOPIC_NOT_FRESH", now=(T0 + timedelta(days=8)).isoformat())


def test_b1_without_now_uses_real_clock(q, monkeypatch):
    t = _failed_task(q)
    _pin(monkeypatch, FRESH_REAL)
    entry = rq.requeue_failed(q, t.task_id, reason="r", operator="ops")
    assert entry["at"] == FRESH_REAL and entry["clock_override"] is None


def test_b1_cli_now_backdated_on_stale_task_refused(tmp_path, monkeypatch, capsys):
    from ttauto.cli import main
    db = tmp_path / "cli.db"
    queue = TaskQueue(db, timezone="Asia/Shanghai"); queue.init_db()
    t = _failed_task(queue, title="stale")
    queue.close()
    _pin(monkeypatch, STALE_REAL)
    before = hashlib.sha256(db.read_bytes()).hexdigest()
    for now in (NOW, "2026-11-20T12:00:00+08:00", "2026-12-04T12:00:00"):
        rc = main(["requeue-failed", "--db", str(db), "--task", t.task_id, "--reason", "恢复",
                   "--operator", "ops", "--now", now, "--json"])
        out = json.loads(capsys.readouterr().out)
        assert rc == 1 and out["ok"] is False
        assert out["code"] in ("TOPIC_NOT_FRESH", "NOW_INVALID")
    assert hashlib.sha256(db.read_bytes()).hexdigest() == before


def test_b1_cli_now_refused_for_production_role_before_any_write(tmp_path, monkeypatch, capsys):
    # 对照：生产角色下 CLI 本就会被 db_guard 等更早拦下；判别性断言在 API 层 test_b1_now_refused_outside_test_role
    t_db = tmp_path / "cli.db"
    queue = TaskQueue(t_db, timezone="Asia/Shanghai"); queue.init_db()
    t = _failed_task(queue, title="role")
    queue.close()
    _pin(monkeypatch, FRESH_REAL)
    monkeypatch.setenv("TTAUTO_DB_ROLE", "production")
    before = hashlib.sha256(t_db.read_bytes()).hexdigest()
    from ttauto.cli import main
    try:
        rc = main(["requeue-failed", "--db", str(t_db), "--task", t.task_id, "--reason", "恢复",
                   "--operator", "ops", "--now", NOW, "--json"])
    except BaseException as exc:      # db_guard 拒绝也算拒（更早失败关闭）
        rc = exc
    capsys.readouterr()
    assert rc != 0
    assert hashlib.sha256(t_db.read_bytes()).hexdigest() == before


# ======================= B2 封闭键白名单 =======================

QA_EXTRA_TOP = ["fact_check", "compliance", "copyright", "license", "media_check", "second_review", "topic_gate",
                "freshness", "draft", "article", "body", "reviews", "Review", "VALIDATION", "Content",
                "Generation", "Requeue", "REQUEUE", "requeue_x", "ready", "media", "illustration",
                "topic_qualification", "rights_check", "quality", ""]


@pytest.mark.parametrize("key", QA_EXTRA_TOP)
def test_b2_unknown_top_level_key_refused(q, monkeypatch, key):
    _pin(monkeypatch, FRESH_REAL)
    t = _failed_task(q, title=f"top-{key}")
    p = dict(t.payload); p[key] = {"x": 1}
    _tamper(q, t, p)        # 直接写库（绕过 merge 校验），只验 requeue 自身的封闭名单
    _refused(q, t.task_id, "FAILURE_UNCLASSIFIABLE", now=NOW)


@pytest.mark.parametrize("key", ["validation", "review", "content", "fact_check", "compliance", "Error",
                                 "error_message", "requeue", "nested"])
def test_b2_unknown_generation_subkey_refused(q, monkeypatch, key):
    _pin(monkeypatch, FRESH_REAL)
    t = _failed_task(q, title=f"gen-{key}")
    p = dict(t.payload); gen = dict(p["generation"]); gen[key] = {"ok": True}; p["generation"] = gen
    _tamper(q, t, p)
    _refused(q, t.task_id, "FAILURE_UNCLASSIFIABLE", now=NOW)


def test_b2_full_whitelist_payload_still_allowed(q, monkeypatch):
    _pin(monkeypatch, FRESH_REAL)
    t = _failed_task(q, title="full")
    p = dict(t.payload)
    for k in rq.PAYLOAD_TOP_KEYS - set(p) - {"requeue", "generation"}:
        p[k] = None
    gen = dict(p["generation"])
    gen.update({"model_source": "m", "generated_at": "", "latency_ms": 1, "usage": {}, "trend_id": "tr",
                "source_url": "u", "material": {}})
    p["generation"] = gen
    _tamper(q, t, p)
    assert set(q.get_task(t.task_id).payload) == rq.PAYLOAD_TOP_KEYS - {"requeue"}
    assert set(q.get_task(t.task_id).payload["generation"]) <= rq.GENERATION_KEYS
    assert set(q.get_task(t.task_id).payload) <= rq.PAYLOAD_TOP_KEYS
    entry = rq.requeue_failed(q, t.task_id, reason="r", operator="ops", now=NOW)
    assert q.get_task(t.task_id).status == SELECTED and entry["seq"] == 1


def _dict_keys(src: str, start: str) -> set:
    body = src[src.index(start):]
    body = body[:body.index("}")]
    return set(re.findall(r'"([a-z_]+)"\s*:', body))


def test_b2_whitelists_match_pipeline_and_collector_code():
    from ttauto import pipeline
    from ttauto.collector import base, news
    gen_keys = _dict_keys(inspect.getsource(pipeline), "gen_meta = {")
    assert gen_keys == rq.GENERATION_KEYS
    base_keys = _dict_keys(inspect.getsource(base), "def to_payload")
    news_src = inspect.getsource(news)
    news_body = news_src[news_src.index("    def to_payload(self)"):]
    news_body = news_body[:news_body.index("\n\n\n")]
    news_keys = set(re.findall(r'^\s{12}"([a-z_]+)"\s*:', news_body, re.M))
    pipeline_keys = {"content_type", "generation", "asset_link_ids"}
    assert rq.PAYLOAD_TOP_KEYS == base_keys | news_keys | pipeline_keys | {"requeue"}


# ======================= B3 error / requeue 结构 =======================

@pytest.mark.parametrize("err", [None, "", "   ", 123, ["模型调用超时"], {"e": 1}])
def test_b3_error_must_be_non_empty_string(q, monkeypatch, err):
    _pin(monkeypatch, FRESH_REAL)
    t = _failed_task(q, title=f"err-{err!r}")
    """QA 例：error=None 且 last_error=「生成失败（FAILED）：」时旧实现放行。last_error 按旧实现的字符串化口径同步伪造。"""
    p = dict(t.payload); gen = dict(p["generation"]); gen["error"] = err; p["generation"] = gen
    _tamper(q, t, p)
    q.conn.execute("UPDATE tasks SET last_error = ? WHERE task_id = ?", ("生成失败（FAILED）：" + str(err or ""), t.task_id))
    q.conn.commit()
    _refused(q, t.task_id, "FAILURE_UNCLASSIFIABLE", now=NOW)


@pytest.mark.parametrize("etype", [None, 1, ["ModelTimeout"], {"t": "ModelTimeout"}])
def test_b3_error_type_must_be_string(q, monkeypatch, etype):
    _pin(monkeypatch, FRESH_REAL)
    t = _failed_task(q, title=f"et-{etype!r}")
    p = dict(t.payload); gen = dict(p["generation"]); gen["error_type"] = etype; p["generation"] = gen
    _tamper(q, t, p)
    _refused(q, t.task_id, "FAILURE_UNCLASSIFIABLE", now=NOW)


def _requeued_then_failed_again(q, monkeypatch, title):
    _pin(monkeypatch, FRESH_REAL)
    t = _failed_task(q, title=title)
    rq.requeue_failed(q, t.task_id, reason="r1", operator="ops", now=NOW)
    q.update_status(t.task_id, st.GENERATING)
    q.update_status(t.task_id, st.FAILED, error=t.last_error,
                    payload={"generation": dict(t.payload["generation"])})
    t2 = q.get_task(t.task_id)
    assert t2.payload["requeue"]["count"] == 1
    return t2


def _tamper(q, t, payload):
    q.conn.execute("UPDATE tasks SET payload_json = ? WHERE task_id = ?",
                   (json.dumps(payload, ensure_ascii=False), t.task_id))
    q.conn.commit()


@pytest.mark.parametrize("mut", [
    "list", "only_count", "upper_key", "empty_history", "count_mismatch", "count_bool", "count_str",
    "history_dict", "history_str", "extra_key", "entry_extra_key", "entry_missing_key", "seq_wrong", "entry_not_dict",
    "none", "drop_history_keep_count0",
])
def test_b3_tampered_requeue_record_refused_not_reset(q, monkeypatch, mut):
    """QA 例：requeue 改 list / 只留 count / 大写 Requeue / 清空 history 均曾重置计数放行。现在结构异常一律拒。"""
    t = _requeued_then_failed_again(q, monkeypatch, f"tamper-{mut}")
    p = dict(t.payload); r = dict(p["requeue"]); h = [dict(x) for x in r["history"]]
    if mut == "list":
        p["requeue"] = h
    elif mut == "only_count":
        p["requeue"] = {"count": 1}
    elif mut == "upper_key":
        p["Requeue"] = p.pop("requeue")
    elif mut == "empty_history":
        p["requeue"] = {"history": [], "count": 0}
    elif mut == "count_mismatch":
        p["requeue"] = {"history": h, "count": 0}
    elif mut == "count_bool":
        p["requeue"] = {"history": h, "count": True}
    elif mut == "count_str":
        p["requeue"] = {"history": h, "count": "1"}
    elif mut == "history_dict":
        p["requeue"] = {"history": {"0": h[0]}, "count": 1}
    elif mut == "history_str":
        p["requeue"] = {"history": "x", "count": 1}
    elif mut == "extra_key":
        p["requeue"] = {"history": h, "count": 1, "reset": True}
    elif mut == "entry_extra_key":
        h[0]["x"] = 1; p["requeue"] = {"history": h, "count": 1}
    elif mut == "entry_missing_key":
        h[0].pop("operator"); p["requeue"] = {"history": h, "count": 1}
    elif mut == "seq_wrong":
        h[0]["seq"] = 2; p["requeue"] = {"history": h, "count": 1}
    elif mut == "entry_not_dict":
        p["requeue"] = {"history": ["x"], "count": 1}
    elif mut == "none":
        p["requeue"] = None
    elif mut == "drop_history_keep_count0":
        p["requeue"] = {"count": 0}
    _tamper(q, t, p)
    code = "FAILURE_UNCLASSIFIABLE" if mut == "upper_key" else "REQUEUE_RECORD_INVALID"
    _refused(q, t.task_id, code, now=NOW)


def test_b3_genuine_history_still_counts_limit(q, monkeypatch):
    t = _requeued_then_failed_again(q, monkeypatch, "limit")
    _refused(q, t.task_id, "REQUEUE_LIMIT", now=NOW)
    entry = rq.requeue_failed(q, t.task_id, reason="r2", operator="ops", now=NOW, max_requeues=2)
    assert entry["seq"] == 2


def test_b3_legacy_d063_entry_without_clock_override_accepted(q, monkeypatch):
    t = _requeued_then_failed_again(q, monkeypatch, "legacy")
    p = dict(t.payload); h = [dict(x) for x in p["requeue"]["history"]]
    h[0].pop("clock_override"); p["requeue"] = {"history": h, "count": 1}
    _tamper(q, t, p)
    assert set(h[0]) == rq.REQUEUE_ENTRY_KEYS_D063
    entry = rq.requeue_failed(q, t.task_id, reason="r2", operator="ops", now=NOW, max_requeues=2)
    assert entry["seq"] == 2


# ======================= B4 事务提前结束如实报告 =======================

def _no_authorizer(monkeypatch):
    """D-064：关闭第一层（授权回调），只测第二层。"""
    from ttauto.queue import store as _store
    monkeypatch.setattr(_store.TxnControlGuard, "install", lambda self: self)


def test_b4_requeue_commit_inside_tx_reported_honestly_second_layer_d064(q, monkeypatch):
    # D-064（T1，D-045）：原名 test_b4_requeue_commit_inside_tx_reported_honestly。第一层改为 SQLite 授权回调后，这里的注入在编译期即被拒并整体回滚
    # （见 test_p5_d064_txn_authorizer_n7.py）。本例改为在**关闭授权回调**的前提下运行，断言原样保留，
    # 用来锁住第二层（in_transaction 校验 + 如实报告 broken/TXN_ENDED_EARLY，不假报回滚）。
    _no_authorizer(monkeypatch)
    _pin(monkeypatch, FRESH_REAL)
    t = _failed_task(q)
    monkeypatch.setattr(rq, "_pre_commit_hook", lambda conn, entry: conn.execute("COMMIT"))
    with pytest.raises(rq.RequeueTxnBroken) as ei:
        rq.requeue_failed(q, t.task_id, reason="r", operator="ops", now=NOW)
    assert ei.value.code == "TXN_ENDED_EARLY"
    assert "不是回滚" in ei.value.reason or "可能已经生效" in ei.value.reason
    assert not isinstance(ei.value, rq.RequeueRefused)
    # 如实：写入确实已生效（被提前提交），报告没有声称回滚
    with pytest.raises(qstore.TransactionEndedEarly):
        q.get_task(t.task_id)
    # The quarantined queue must refuse access. Inspect the commit read-only.
    from contextlib import closing
    from ttauto import db_guard
    with closing(db_guard.open_readonly(q.db_path)) as db:
        assert db.execute("SELECT status FROM tasks WHERE task_id=?", (t.task_id,)).fetchone()[0] == SELECTED


def test_b4_requeue_commit_then_raise_reported_honestly_second_layer_d064(q, monkeypatch):
    # D-064（T1，D-045）：原名 test_b4_requeue_commit_then_raise_reported_honestly。第一层改为 SQLite 授权回调后，这里的注入在编译期即被拒并整体回滚
    # （见 test_p5_d064_txn_authorizer_n7.py）。本例改为在**关闭授权回调**的前提下运行，断言原样保留，
    # 用来锁住第二层（in_transaction 校验 + 如实报告 broken/TXN_ENDED_EARLY，不假报回滚）。
    _no_authorizer(monkeypatch)
    _pin(monkeypatch, FRESH_REAL)
    t = _failed_task(q)

    def hook(conn, entry):
        conn.execute("COMMIT")
        raise RuntimeError("after commit")
    monkeypatch.setattr(rq, "_pre_commit_hook", hook)
    with pytest.raises(rq.RequeueTxnBroken):
        rq.requeue_failed(q, t.task_id, reason="r", operator="ops", now=NOW)


def test_b4_store_tx_detects_early_end_second_layer_d064(q, monkeypatch, tmp_path):
    # D-064（T1，D-045）：原名 test_b4_store_tx_detects_early_end。第一层改为 SQLite 授权回调后，这里的注入在编译期即被拒并整体回滚
    # （见 test_p5_d064_txn_authorizer_n7.py）。本例改为在**关闭授权回调**的前提下运行，断言原样保留，
    # 用来锁住第二层（in_transaction 校验 + 如实报告 broken/TXN_ENDED_EARLY，不假报回滚）。
    _no_authorizer(monkeypatch)
    with pytest.raises(qstore.TransactionEndedEarly):
        with q._tx() as conn:
            conn.execute("COMMIT")
    with pytest.raises(qstore.TransactionEndedEarly):
        with q._tx():
            pytest.fail("quarantined queue was reused")
    with TaskQueue(tmp_path / "second.db").init_db() as second:
        with pytest.raises(qstore.TransactionEndedEarly):
            with second._tx() as conn:
                conn.execute("COMMIT")
                raise ValueError("x")
    # A healthy independent queue can still commit or roll back normally.
    with TaskQueue(tmp_path / "healthy.db").init_db() as healthy:
        with healthy._tx() as conn:
            conn.execute("SELECT 1")
        with pytest.raises(ValueError):
            with healthy._tx() as conn:
                raise ValueError("y")


def test_b4_cli_reports_txn_broken_second_layer_d064(tmp_path, monkeypatch, capsys):
    # D-064（T1，D-045）：原名 test_b4_cli_reports_txn_broken。第一层改为 SQLite 授权回调后，这里的注入在编译期即被拒并整体回滚
    # （见 test_p5_d064_txn_authorizer_n7.py）。本例改为在**关闭授权回调**的前提下运行，断言原样保留，
    # 用来锁住第二层（in_transaction 校验 + 如实报告 broken/TXN_ENDED_EARLY，不假报回滚）。
    _no_authorizer(monkeypatch)
    from ttauto.cli import main
    db = tmp_path / "cli.db"
    queue = TaskQueue(db, timezone="Asia/Shanghai"); queue.init_db()
    t = _failed_task(queue, title="cli-broken")
    queue.close()
    _pin(monkeypatch, FRESH_REAL)
    monkeypatch.setattr(rq, "_pre_commit_hook", lambda conn, entry: conn.execute("COMMIT"))
    rc = main(["requeue-failed", "--db", str(db), "--task", t.task_id, "--reason", "恢复", "--operator", "ops",
               "--now", NOW, "--json"])
    out = json.loads(capsys.readouterr().out)
    assert rc == 1 and out["code"] == "TXN_ENDED_EARLY"
    assert "库未改" not in out["reason"] and "回滚" not in out["reason"].replace("不是回滚", "")


# ---------------- promote_txn 代理 ----------------
from ttauto.media import promote_txn as pt  # noqa: E402
from test_p5_d059_supersede import _world  # noqa: E402
from test_p5_d060_supersede_by import _snap as _db_snap  # noqa: E402


def test_b4_proxy_cursor_not_raw_and_commit_via_cursor_refused(tmp_path):
    w = _world(tmp_path, n_old=1)
    before = _db_snap(w.db)
    with pytest.raises(pt.PromoteTransactionError):
        with pt.promote_transaction(w.reg, w.q) as txn:
            cur = w.reg.conn.cursor()
            assert not isinstance(cur, sqlite3.Cursor)
            w.reg.conn.execute("UPDATE media_assets SET verification_status = 'SUPERSEDED'")
            cur.execute("COMMIT")
            txn.mark_commit()
    assert _db_snap(w.db) == before


@pytest.mark.parametrize("sql", ["COMMIT", "commit;", "END", " /*x*/ COMMIT", "ROLLBACK", "BEGIN",
                                 "RELEASE SAVEPOINT d060r1_sp1", "SAVEPOINT x"])
def test_b4_proxy_cursor_refuses_transaction_control(tmp_path, sql):
    w = _world(tmp_path, n_old=1)
    before = _db_snap(w.db)
    with pytest.raises(pt.PromoteTransactionError):
        with pt.promote_transaction(w.reg, w.q):
            w.reg.conn.cursor().execute(sql)
    assert _db_snap(w.db) == before


def test_b4_proxy_cursor_normal_queries_work(tmp_path):
    w = _world(tmp_path, n_old=1)
    with pt.promote_transaction(w.reg, w.q) as txn:
        cur = w.reg.conn.cursor()
        n = cur.execute("SELECT COUNT(*) FROM media_assets").fetchone()[0]
        assert n >= 1
        assert list(w.q.conn.cursor().execute("SELECT 1"))
        txn.mark_commit()
    assert txn.state == "committed"


def test_b4_early_commit_via_unrecognized_form_reported_as_broken_not_rolled_back_second_layer_d064(tmp_path, monkeypatch):
    """经未被改写规则识别的写法（带注释的 COMMIT）真正提交：之后的语句一律拒绝，结束时报 broken，绝不报回滚。"""
    # D-064（T1，D-045）：原名 test_b4_early_commit_via_unrecognized_form_reported_as_broken_not_rolled_back。第一层改为 SQLite 授权回调后，这里的注入在编译期即被拒并整体回滚
    # （见 test_p5_d064_txn_authorizer_n7.py）。本例改为在**关闭授权回调**的前提下运行，断言原样保留，
    # 用来锁住第二层（in_transaction 校验 + 如实报告 broken/TXN_ENDED_EARLY，不假报回滚）。
    _no_authorizer(monkeypatch)
    w = _world(tmp_path, n_old=1)
    old = w.olds[0]
    with pytest.raises(pt.PromoteTransactionBroken):
        with pt.promote_transaction(w.reg, w.q) as txn:
            w.reg.conn.execute("UPDATE media_assets SET verification_status = 'SUPERSEDED' WHERE asset_id = ?",
                               (old,))
            w.reg.conn.execute("/*x*/ COMMIT")
            with pytest.raises(pt.PromoteTransactionBroken):
                w.reg.conn.execute("UPDATE media_assets SET verification_status = 'VERIFIED'")
            assert w.reg.conn.in_transaction is False
            txn.mark_commit()
    assert txn.state == "broken"
    # 如实：提前提交的那次写入已生效；之后被拒的写入没有生效
    assert w.reg.get(old).verification_status == "SUPERSEDED"


def test_b4_promote_task_reports_broken_honestly_second_layer_d064(tmp_path, monkeypatch):
    """QA R-A 复现形态：supersede 后经连接提前提交。旧实现报「整体回滚」而实际已写入；现在报 broken、要求人工核查。"""
    # D-064（T1，D-045）：原名 test_b4_promote_task_reports_broken_honestly。第一层改为 SQLite 授权回调后，这里的注入在编译期即被拒并整体回滚
    # （见 test_p5_d064_txn_authorizer_n7.py）。本例改为在**关闭授权回调**的前提下运行，断言原样保留，
    # 用来锁住第二层（in_transaction 校验 + 如实报告 broken/TXN_ENDED_EARLY，不假报回滚）。
    _no_authorizer(monkeypatch)
    from types import SimpleNamespace
    from ttauto.media.ai_illustration import IllustrationService
    from ttauto.media.illustrate_promote import promote_task
    from test_p5_d059_supersede import _Gen, _VisionStub
    w = _world(tmp_path, n_old=1)
    orig = w.reg.supersede_assets

    def sup(*a, **k):
        out = orig(*a, **k)
        w.reg.conn.execute("/*inj*/ COMMIT")
        return out
    monkeypatch.setattr(w.reg, "supersede_assets", sup)
    res = promote_task(task=w.q.get_task(w.tid), queue=w.q, media_service=w.svc,
                       illustrator=IllustrationService(_Gen(start=21)),
                       review_fn=lambda **k: SimpleNamespace(releases=True), topic={"title": "滑雪赛事"},
                       vision=_VisionStub())
    assert res["ok"] is False and res["promoted"] is False
    assert res["atomic"]["rolled_back"] is False and res["atomic"]["broken"] is True
    assert res["needs_manual_check"] is True and "未能保证回滚" in res["reason"]
    assert "整体回滚" not in res["reason"]


def test_b4_promote_task_cursor_commit_injection_now_rolled_back(tmp_path, monkeypatch):
    """QA R-A 原注入：supersede 后 registry.conn.cursor().execute("COMMIT")。现在被拒，整体回滚且库字节不变。"""
    from types import SimpleNamespace
    from ttauto.media.ai_illustration import IllustrationService
    from ttauto.media.illustrate_promote import promote_task
    from test_p5_d059_supersede import _Gen, _VisionStub
    w = _world(tmp_path, n_old=1)
    before = _db_snap(w.db)
    orig = w.reg.supersede_assets

    def sup(*a, **k):
        out = orig(*a, **k)
        w.reg.conn.cursor().execute("COMMIT")
        return out
    monkeypatch.setattr(w.reg, "supersede_assets", sup)
    res = promote_task(task=w.q.get_task(w.tid), queue=w.q, media_service=w.svc,
                       illustrator=IllustrationService(_Gen(start=23)),
                       review_fn=lambda **k: SimpleNamespace(releases=True), topic={"title": "滑雪赛事"},
                       vision=_VisionStub())
    assert res["ok"] is False and res["atomic"]["rolled_back"] is True
    assert _db_snap(w.db) == before
    assert w.reg.get(w.olds[0]).verification_status == "VERIFIED"


def test_b4_proxy_in_transaction_reflects_reality_second_layer_d064(tmp_path, monkeypatch):
    # D-064（T1，D-045）：原名 test_b4_proxy_in_transaction_reflects_reality。第一层改为 SQLite 授权回调后，这里的注入在编译期即被拒并整体回滚
    # （见 test_p5_d064_txn_authorizer_n7.py）。本例改为在**关闭授权回调**的前提下运行，断言原样保留，
    # 用来锁住第二层（in_transaction 校验 + 如实报告 broken/TXN_ENDED_EARLY，不假报回滚）。
    _no_authorizer(monkeypatch)
    w = _world(tmp_path, n_old=1)
    with pytest.raises(pt.PromoteTransactionBroken):
        with pt.promote_transaction(w.reg, w.q):
            assert w.reg.conn.in_transaction is True
            w.reg.conn.execute("-- c\nCOMMIT")
            assert w.reg.conn.in_transaction is False


@pytest.mark.parametrize("name", ["backup", "iterdump", "isolation_level", "set_authorizer"])
def test_b4_proxy_blocks_raw_connection_escape_hatches(tmp_path, name):
    w = _world(tmp_path, n_old=1)
    with pytest.raises(pt.PromoteTransactionError):
        with pt.promote_transaction(w.reg, w.q):
            getattr(w.reg.conn, name)
