"""D-064（负责人 12-04 14:52）：

* T1：promote 单事务（promote_txn）与 requeue/``TaskQueue._tx`` 的事务在连接上装 sqlite3 授权回调，编译期拒绝
  SQLITE_TRANSACTION / SQLITE_SAVEPOINT（任何写法：带注释、换行、END、ROLLBACK、SAVEPOINT/RELEASE…），事务结束后恢复。
  QA 报告 qa-cloud-7f0fe59-report.md（sha 33c44ecc…）T1 复现：``registry.conn.execute("COMMIT -- qa")`` /
  ``"/*qa*/ COMMIT"`` / ``"COMMIT\\n-- x"`` 经代理 execute 真提交半截写入。现在：拒绝、整体回滚、库字节不变、任务状态不变。
* N7：证明里没有可解析日期时词表对整行拦；中文数字日期/无法解析的日期写法一律按到期失败关闭。
* 重复的「生成时间」「政策版本」键 → 按到期失败关闭。
全部离线（0 连接），库在 tmp_path。
"""
from __future__ import annotations

import sqlite3
from datetime import date
from types import SimpleNamespace

import pytest

from content_quality import license_checker as lc
from ttauto.media import promote_txn as pt
from ttauto.queue import store as qstore
from ttauto.queue import requeue as rq
from ttauto.queue import status as st

from test_p5_d059_supersede import _world
from test_p5_d060_supersede_by import _snap as _db_snap
from test_p5_d063_requeue_failed import NOW, T0, _failed_task, _snap as _q_snap
from test_p5_d063b_requeue_hardening import FRESH_REAL, _pin

#: QA T1 三种 + 负责人点名的 END、ROLLBACK、SAVEPOINT/RELEASE，再加若干等价写法
TXN_SQL = [
    "COMMIT", "COMMIT -- qa", "/*qa*/ COMMIT", "COMMIT\n-- x", "END", "ROLLBACK", "SAVEPOINT qa", "RELEASE qa",
    "RELEASE SAVEPOINT d060r1_sp1", "ROLLBACK TO SAVEPOINT d060r1_sp1", "BEGIN", "BEGIN IMMEDIATE",
    "COMMIT TRANSACTION", " commit ;", "END TRANSACTION -- x", "/*a*/ END /*b*/", "-- c\nCOMMIT",
    "ROLLBACK -- qa", "/*x*/ SAVEPOINT s",
]


# =================== store._tx / requeue ===================

@pytest.fixture
def q(tmp_path):
    queue = qstore.TaskQueue(tmp_path / "q.db", timezone="Asia/Shanghai")
    queue.init_db()
    return queue


@pytest.mark.parametrize("sql", TXN_SQL)
def test_t1_requeue_txn_control_refused_rolled_back(q, monkeypatch, sql):
    _pin(monkeypatch, FRESH_REAL)
    t = _failed_task(q)
    snap = _q_snap(q)
    monkeypatch.setattr(rq, "_pre_commit_hook", lambda conn, entry: conn.execute(sql))
    with pytest.raises(rq.RequeueRefused) as ei:
        rq.requeue_failed(q, t.task_id, reason="r", operator="ops", now=NOW)
    assert ei.value.code == "TXN_CONTROL_REFUSED"
    monkeypatch.setattr(rq, "_pre_commit_hook", None)
    assert _q_snap(q) == snap
    t2 = q.get_task(t.task_id)
    assert t2.status == st.FAILED and "requeue" not in t2.payload
    assert not q.conn.in_transaction


@pytest.mark.parametrize("how", ["commit_method", "cursor_commit", "executescript", "executemany"])
def test_t1_requeue_other_commit_forms_refused(q, monkeypatch, how):
    _pin(monkeypatch, FRESH_REAL)
    t = _failed_task(q)
    snap = _q_snap(q)
    fn = {"commit_method": lambda c: c.commit(), "cursor_commit": lambda c: c.cursor().execute("COMMIT -- x"),
          "executescript": lambda c: c.executescript("COMMIT;"),
          "executemany": lambda c: c.executemany("COMMIT -- x", [()])}[how]
    monkeypatch.setattr(rq, "_pre_commit_hook", lambda conn, entry: fn(conn))
    with pytest.raises((rq.RequeueRefused, sqlite3.DatabaseError)):
        rq.requeue_failed(q, t.task_id, reason="r", operator="ops", now=NOW)
    monkeypatch.setattr(rq, "_pre_commit_hook", None)
    assert _q_snap(q) == snap and q.get_task(t.task_id).status == st.FAILED


@pytest.mark.parametrize("sql", TXN_SQL)
def test_t1_store_tx_refuses_and_rolls_back(q, sql):
    t = _failed_task(q)
    snap = _q_snap(q)
    with pytest.raises(qstore.TransactionControlRefused):
        with q._tx() as conn:
            conn.execute("UPDATE tasks SET status = 'SELECTED' WHERE task_id = ?", (t.task_id,))
            conn.execute(sql)
    assert _q_snap(q) == snap and q.get_task(t.task_id).status == st.FAILED


def _authorizer_gone(conn):
    """授权回调已卸下：真实连接上可以正常 BEGIN/COMMIT。"""
    conn.execute("BEGIN")
    conn.execute("COMMIT -- probe")
    return not conn.in_transaction and id(conn) not in qstore._ACTIVE_AUTHORIZERS


def test_t1_store_tx_restores_authorizer_on_every_path(q):
    with q._tx() as conn:
        conn.execute("SELECT 1")
    assert _authorizer_gone(q.conn)
    with pytest.raises(ValueError):
        with q._tx():
            raise ValueError("x")
    assert _authorizer_gone(q.conn)
    with pytest.raises(qstore.TransactionControlRefused):
        with q._tx() as conn:
            conn.execute("COMMIT -- qa")
    assert _authorizer_gone(q.conn)
    # 正常写入不受影响
    t = _failed_task(q, title="after")
    assert q.get_task(t.task_id).status == st.FAILED


def test_t1_guard_restores_previous_authorizer_when_nested(tmp_path):
    c = sqlite3.connect(tmp_path / "g.db", isolation_level=None)
    c.execute("CREATE TABLE t(a)")
    outer = qstore.TxnControlGuard(c).install()
    inner = qstore.TxnControlGuard(c).install()
    inner.uninstall()
    with pytest.raises(sqlite3.DatabaseError):
        c.execute("BEGIN")                  # 外层回调已恢复，仍然拒绝
    assert qstore._ACTIVE_AUTHORIZERS[id(c)] == outer._authorizer
    outer.uninstall()
    outer.uninstall()                        # 幂等
    c.execute("BEGIN")
    c.execute("COMMIT")
    assert id(c) not in qstore._ACTIVE_AUTHORIZERS


def test_t1_guard_rechecks_cached_statements(tmp_path):
    """语句缓存里预先编译过的 COMMIT 在装上回调后也会被重新授权（set_authorizer 使已编译语句过期）。"""
    c = sqlite3.connect(tmp_path / "c.db", isolation_level=None)
    c.execute("CREATE TABLE t(a)")
    for _ in range(2):
        c.execute("BEGIN")
        c.execute("COMMIT -- qa")
    c.execute("BEGIN IMMEDIATE")
    g = qstore.TxnControlGuard(c).install()
    c.execute("INSERT INTO t VALUES (1)")
    with pytest.raises(sqlite3.DatabaseError):
        c.execute("COMMIT -- qa")
    assert c.in_transaction
    g.uninstall()
    c.execute("ROLLBACK")
    assert c.execute("SELECT COUNT(*) FROM t").fetchone()[0] == 0


# =================== promote_txn ===================

@pytest.mark.parametrize("sql", TXN_SQL)
def test_t1_promote_proxy_execute_txn_control_refused_rolled_back(tmp_path, sql):
    w = _world(tmp_path, n_old=1)
    before = _db_snap(w.db)
    if pt._BEGIN.match(sql):
        # 整句 BEGIN 由代理改写为内部保存点（第二层原有设计）；未配对 → 不提交，整体回滚
        with pt.promote_transaction(w.reg, w.q) as txn:
            w.reg.conn.execute("UPDATE media_assets SET verification_status = 'SUPERSEDED'")
            w.reg.conn.execute(sql)
            txn.mark_commit()
    else:
        with pytest.raises(pt.PromoteTransactionError) as ei:
            with pt.promote_transaction(w.reg, w.q) as txn:
                w.reg.conn.execute("UPDATE media_assets SET verification_status = 'SUPERSEDED'")
                w.reg.conn.execute(sql)
                txn.mark_commit()
        assert not isinstance(ei.value, pt.PromoteTransactionBroken)
    assert txn.state == "rolled_back"
    assert _db_snap(w.db) == before


def test_t1_promote_restores_authorizer_on_commit_rollback_and_error(tmp_path):
    w = _world(tmp_path, n_old=1)
    with pt.promote_transaction(w.reg, w.q) as txn:
        txn.mark_commit()
    assert txn.state == "committed" and _authorizer_gone(w.reg.conn)
    with pt.promote_transaction(w.reg, w.q) as txn:
        pass
    assert txn.state == "rolled_back" and _authorizer_gone(w.reg.conn)
    with pytest.raises(RuntimeError):
        with pt.promote_transaction(w.reg, w.q):
            raise RuntimeError("x")
    assert _authorizer_gone(w.reg.conn)
    with pytest.raises(pt.PromoteTransactionError):
        with pt.promote_transaction(w.reg, w.q):
            w.reg.conn.execute("/*qa*/ COMMIT")
    assert _authorizer_gone(w.reg.conn)


def test_t1_promote_internal_savepoint_rewrite_still_works(tmp_path):
    """代理把内部方法的 BEGIN/COMMIT/ROLLBACK 改写为保存点：在守卫放行区内执行，不受影响。"""
    w = _world(tmp_path, n_old=1)
    with pt.promote_transaction(w.reg, w.q) as txn:
        w.q.update_status(w.tid, st.QUALITY_PASSED, payload={"content": w.draft.to_dict()})
        w.reg.conn.execute("BEGIN IMMEDIATE")
        w.reg.conn.execute("UPDATE media_assets SET verification_status = verification_status")
        w.reg.conn.execute("ROLLBACK")
        txn.mark_commit()
    assert txn.state == "committed"


@pytest.mark.parametrize("sql", ["COMMIT -- qa", "/*qa*/ COMMIT", "COMMIT\n-- x", "END", "ROLLBACK",
                                 "SAVEPOINT qa", "RELEASE SAVEPOINT d060r1_sp1"])
def test_t1_promote_task_qa_injection_after_supersede_fully_rolled_back(tmp_path, monkeypatch, sql):
    """QA T1 原注入点：supersede_after_swap 之后 ``registry.conn.execute(<sql>)``（同 run_fault7f.sh）。"""
    from ttauto.media import supersede as sup
    from ttauto.media.ai_illustration import IllustrationService
    from ttauto.media.illustrate_promote import promote_task
    from test_p5_d059_supersede import _Gen, _VisionStub
    w = _world(tmp_path, n_old=2)
    before = _db_snap(w.db)
    status_before = w.q.get_task(w.tid).status
    fired = []
    orig = sup.supersede_after_swap

    def s(registry, *a, **k):
        r = orig(registry, *a, **k)
        fired.append(type(registry.conn).__name__)
        registry.conn.execute(sql)
        return r
    monkeypatch.setattr(sup, "supersede_after_swap", s)
    res = promote_task(task=w.q.get_task(w.tid), queue=w.q, media_service=w.svc,
                       illustrator=IllustrationService(_Gen(start=31)),
                       review_fn=lambda **k: SimpleNamespace(releases=True), topic={"title": "滑雪赛事"},
                       vision=_VisionStub())
    assert fired == ["_SavepointConn"]
    assert res["ok"] is False and res["promoted"] is False
    assert res["atomic"]["rolled_back"] is True and not res["atomic"].get("broken")
    assert _db_snap(w.db) == before
    assert w.q.get_task(w.tid).status == status_before
    assert all(w.reg.get(a).verification_status == "VERIFIED" for a in w.olds)


# =================== N7 / 重复键 ===================

HEADER = "本系统原创 AI 配图（自有来源，非转载）"
REAL_OK = (HEADER + "。模型=doubao-seedream-5-0-flash-260915；生成时间=2026-11-28T03:07:00+08:00；"
           "政策版本=2026-11-13.1；提示词哈希=" + "ab" * 32)


def _asset(evidence):
    return SimpleNamespace(asset_id="a", media_type="image", rights_status="owned", verification_status="VERIFIED",
                           license_evidence=evidence, usage_restrictions="", source_url="ai://x",
                           license_ledger_present=False)


def _audit(evidence, today):
    from content_quality.config import ReviewConfig
    return lc.audit_asset(_asset(evidence), ReviewConfig(), today=today)


DATES = [date(2026, 11, 28), date(2026, 12, 4)]
#: QA N7 两例 × 3 种结构（同 QA 探针：单独、首句后、带已知段前缀）
QA_N7 = ["授权于二〇二六年十一月一日到期", "授权已到期，禁止使用"]
STRUCTS = [lambda s: s, lambda s: HEADER + "。" + s, lambda s: "模型=（未记录）；" + s]


@pytest.mark.parametrize("today", DATES)
@pytest.mark.parametrize("si", range(3))
@pytest.mark.parametrize("text", QA_N7)
def test_n7_qa_cases_blocked(text, si, today):
    v = _audit(STRUCTS[si](text), today)
    assert v.expired is True and v.releases is False
    assert any("失败关闭" in r for r in v.reasons)


@pytest.mark.parametrize("text", [
    "授权于二〇二六年十一月一日到期", "授权于二零二六年十一月一日", "有效期：十二月三十一日", "许可至二〇二七年",
    "二〇二六年十一月一日", "授权书签于贰零贰陆年拾壹月壹日", "２０２６年１１月", "授权 2026年11月 到期", "11月1日止",
    "授权至2026-02-30", "valid until 11/01/2026", "1/11/2026", "expires Nov 1, 2026", "到期日 1 Dec 2026",
    "2026-11（到期）", "2026/13/01", "失效", "过期作废", "valid", "license expired", "不得使用", "期限：一年",
    "授\u200b权已到期", "ＥＸＰＩＲＥＤ",
])
def test_n7_unparsable_or_wordy_without_date_blocked(text):
    for today in DATES:
        v = _audit(text, today)
        assert v.expired is True and v.releases is False, (text, v.reasons)


@pytest.mark.parametrize("text", [
    "生成时间=2026-11-28T03:07:00+08:00；生成时间=2026-11-01",
    "政策版本=2026-12-01；政策版本=2026-11-13.1",
    REAL_OK + "；生成时间=2026-11-28T03:07:00+08:00",
    REAL_OK + "；政策版本=2026-11-13.1",
    REAL_OK.replace("；政策版本", "；政策版本=2026-11-13.1；政策版本"),
    REAL_OK + "；生成时间：2026-11-28",
    REAL_OK + "；生成 时间=2026-11-28",
    REAL_OK + "；ＧＥＮ；生成時間=x；生成时间=",
])
def test_duplicate_date_key_blocked(text):
    for today in DATES:
        v = _audit(text, today)
        assert v.expired is True and v.releases is False, (text, v.reasons)


@pytest.mark.parametrize("text", [REAL_OK, HEADER, "永久授权", "本系统自有素材", HEADER + "。模型=（未记录）",
                                  "模型=（未记录）；生成时间=；政策版本=2026-11-13.1；提示词哈希="])
def test_n7_controls_still_pass(text):
    for today in DATES + [date(2030, 1, 1)]:
        v = _audit(text, today)
        assert v.expired is False and v.releases is True, (text, v.reasons)


def test_failclosed_reasons_helper_reports_each_cause():
    r = lc._evidence_failclosed_reasons("授权于二〇二六年十一月一日到期")
    assert any("没有可解析的日期" in x for x in r) and any("中文数字" in x for x in r)
    assert lc._evidence_failclosed_reasons(REAL_OK) == []
    assert any("出现 2 次" in x for x in lc._evidence_failclosed_reasons("政策版本=2026-12-01；政策版本=2026-11-13.1"))
