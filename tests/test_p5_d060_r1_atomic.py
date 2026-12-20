"""D-060 R1（负责人 03:44 / 12-04 11:50）：普通补图晋级单连接单事务。

新图登记 → 新图证明校验与视觉 → 旧图 supersede → 稿件引用替换 → 复审 → AI 标识 → 素材授权 → 状态 READY，
全部在同一条连接、同一个事务内；只有全部通过才提交。下面在**每一步之后**注入失败（返回失败、抛异常、
先做完该步再抛异常、提交本身失败），断言：库文件（主库 + -wal）字节与全部内容和晋级前完全一致、新图在库里
不登记（文件可留盘）、旧图未标 superseded、任务状态与稿件不变。另验证：事务未提交前，其他连接看不到任何写入；
登记表与队列不能共用事务（内存假队列、不同库文件）时出图之前就拒绝。
全部离线：不联网、不调模型；库与素材都在 tmp_path。
"""
from __future__ import annotations

import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

from ttauto.media import illustrate_promote as ip
from ttauto.media import promote_txn as pt
from ttauto.media.ai_illustration import IllustrationService
from ttauto.media.illustrate_promote import promote_task
from ttauto.media.registry import MediaRegistryError, VERIFICATION_SUPERSEDED
from ttauto.queue.status import QUALITY_PASSED, READY
from ttauto.queue.store import TaskQueue

from test_p5_d059_supersede import _Gen, _VisionStub, _world
from test_p5_d060_supersede_by import _snap

FULL_STEPS = ["generate_register", "new_image_precheck", "supersede", "swap_reference", "review", "ai_label",
              "evaluate_media", "status_ready"]


def _count(db: Path) -> int:
    c = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        return c.execute("SELECT COUNT(*) FROM media_assets").fetchone()[0]
    finally:
        c.close()


class _Illu:
    """真实 IllustrationService 生成并登记新图；mode 控制登记之后的失败方式。记下新图文件路径。"""

    def __init__(self, w, mode="ok"):
        self.w, self.mode, self.inner, self.new_path, self.new_id = w, mode, IllustrationService(_Gen(start=11)), None, None

    def ensure_for_topic(self, svc, topic, **kw):
        out = self.inner.ensure_for_topic(svc, topic, **kw)
        self.new_id = out.asset_id
        rec = self.w.reg.get(out.asset_id)
        self.new_path = rec.local_path if rec is not None else None
        if self.mode == "raise_after_register":
            raise RuntimeError("injected after registration")
        if self.mode == "not_ok_after_register":
            return SimpleNamespace(ok=False, code="INJECTED", reason="injected", asset_id=out.asset_id,
                                   to_dict=lambda: {"ok": False, "code": "INJECTED"})
        return out


class _Review:
    def __init__(self, mode="pass", w=None):
        self.mode, self.calls, self.w, self.seen = mode, 0, w, None

    def __call__(self, **kw):
        self.calls += 1
        if self.w is not None:
            # 事务内：本连接（经登记表）能看到新图；独立连接看不到任何未提交写入
            self.seen = {"inside": len(list(self.w.reg.list_by_trend(self.w.tid))), "outside": _count(self.w.db)}
        if self.mode == "raise":
            raise RuntimeError("injected review error")
        return SimpleNamespace(releases=self.mode == "pass",
                               decision=SimpleNamespace(decision="PASS" if self.mode == "pass" else "REJECT",
                                                        reasons=["injected"]))


def _inject(w, monkeypatch, point):
    """返回 (illustrator, review_fn, vision, 期望走到的最后一步)。"""
    illu, review, vision = _Illu(w), _Review(), _VisionStub()
    last = None
    if point == "register_raise":
        illu.mode, last = "raise_after_register", "generate_register"
    elif point == "register_not_ok":
        illu.mode, last = "not_ok_after_register", "generate_register"
    elif point == "precheck_vision_reject":
        vision, last = _VisionStub(ok=False), "new_image_precheck"
    elif point == "precheck_vision_missing":
        vision, last = None, "new_image_precheck"
    elif point in ("supersede_raise", "supersede_done_then_raise"):
        orig = w.reg.supersede_assets

        def boom(*a, **k):
            if point == "supersede_done_then_raise":
                assert orig(*a, **k)            # 先真正标完旧图
            raise MediaRegistryError("injected supersede")
        monkeypatch.setattr(w.reg, "supersede_assets", boom)
        last = "supersede"
    elif point in ("swap_raise", "swap_done_then_raise", "ready_raise", "ready_done_then_raise"):
        orig_u = w.q.update_status
        target = QUALITY_PASSED if point.startswith("swap") else READY

        def upd(tid, new_status, *a, **k):
            if new_status == target:
                if point.endswith("done_then_raise"):
                    orig_u(tid, new_status, *a, **k)
                raise RuntimeError("injected update_status")
            return orig_u(tid, new_status, *a, **k)
        monkeypatch.setattr(w.q, "update_status", upd)
        last = "swap_reference" if point.startswith("swap") else "status_ready"
    elif point == "review_raise":
        review, last = _Review("raise"), "review"
    elif point == "review_reject":
        review, last = _Review("reject"), "review"
    elif point == "review_missing":
        review, last = None, "review"
    elif point == "ai_label_fail":
        monkeypatch.setattr(ip, "explicit_ai_label_ok", lambda body: False)
        last = "ai_label"
    elif point == "media_not_ok":
        monkeypatch.setattr(ip, "evaluate_media", lambda *a, **k: {"media_ok": False, "license_ok": True,
                                                                     "reasons": ["injected"]})
        last = "evaluate_media"
    elif point == "media_raise":
        def m_boom(*a, **k):
            raise RuntimeError("injected evaluate_media")
        monkeypatch.setattr(ip, "evaluate_media", m_boom)
        last = "evaluate_media"
    elif point == "commit_fail":
        def c_boom(txn):
            raise sqlite3.OperationalError("injected commit failure")
        monkeypatch.setattr(pt, "_pre_commit_hook", c_boom)
        last = "status_ready"
    else:  # pragma: no cover
        raise AssertionError(point)
    return illu, review, vision, last


POINTS = ["register_raise", "register_not_ok", "precheck_vision_reject", "precheck_vision_missing",
          "supersede_raise", "supersede_done_then_raise", "swap_raise", "swap_done_then_raise",
          "review_raise", "review_reject", "review_missing", "ai_label_fail", "media_not_ok", "media_raise",
          "ready_raise", "ready_done_then_raise", "commit_fail"]


@pytest.mark.parametrize("n_old", [1, 2])
@pytest.mark.parametrize("point", POINTS)
def test_r1_failure_after_each_step_rolls_back_db_bytes_unchanged(tmp_path, monkeypatch, point, n_old):
    w = _world(tmp_path, n_old=n_old)
    olds = list(w.olds) + [w.new]
    before = _snap(w.db)
    n_before = _count(w.db)
    t0 = w.q.get_task(w.tid)
    payload0 = dict(t0.payload)
    illu, review, vision, last = _inject(w, monkeypatch, point)
    res = promote_task(task=t0, queue=w.q, media_service=w.svc, illustrator=illu, review_fn=review,
                       topic={"title": "滑雪赛事"}, vision=vision)
    assert res["ok"] is False and res["promoted"] is False, res
    assert res["atomic"]["used"] is True and res["atomic"]["rolled_back"] is True
    assert res["atomic"]["committed"] is False
    assert res["atomic"]["steps"][-1] == last, res["atomic"]["steps"]
    assert res["atomic"]["steps"] == FULL_STEPS[:FULL_STEPS.index(last) + 1]
    assert "superseded" not in res
    # 库：主库 + -wal 字节与全部内容同晋级前
    assert _snap(w.db) == before
    assert _count(w.db) == n_before
    assert illu.new_id and w.reg.get(illu.new_id) is None                 # 新图不登记
    assert illu.new_path and Path(illu.new_path).exists()                 # 新图文件可留盘
    for o in olds:
        r = w.reg.get(o)
        assert r.verification_status == "VERIFIED" and r.verification_status != VERIFICATION_SUPERSEDED
    t = w.q.get_task(w.tid)
    assert t.status == QUALITY_PASSED and t.payload == payload0
    # 连接已恢复：之后的普通写照常生效（先撤掉注入）
    monkeypatch.undo()
    w.q.update_status(w.tid, QUALITY_PASSED, payload={"r1_probe": 1})
    assert w.q.get_task(w.tid).payload.get("r1_probe") == 1


def test_r1_success_commits_all_steps_atomically_and_hides_until_commit(tmp_path):
    w = _world(tmp_path, n_old=2)
    n_before = _count(w.db)
    illu, review = _Illu(w), _Review(w=w)
    res = promote_task(task=w.q.get_task(w.tid), queue=w.q, media_service=w.svc, illustrator=illu,
                       review_fn=review, topic={"title": "滑雪赛事"}, vision=_VisionStub())
    assert res["ok"] is True and res["promoted"] is True, res
    assert res["atomic"] == {"used": True, "committed": True, "steps": FULL_STEPS}
    # 复审时：本事务内已看到新图（n_before + 1），独立连接仍只看到晋级前（未提交）
    assert review.seen == {"inside": n_before + 1, "outside": n_before}
    assert _count(w.db) == n_before + 1
    new = w.reg.get(illu.new_id)
    assert new is not None and new.verification_status == "VERIFIED"
    for o in list(w.olds) + [w.new]:
        assert w.reg.get(o).verification_status == VERIFICATION_SUPERSEDED
    t = w.q.get_task(w.tid)
    assert t.status == READY
    assert t.payload["content"]["extra"]["ai_illustration_asset_id"] == illu.new_id


def test_r1_fake_queue_refused_before_generation(tmp_path):
    w = _world(tmp_path, n_old=1)
    before = _snap(w.db)
    t0 = w.q.get_task(w.tid)
    calls = []

    class _FakeQ:
        def update_status(self, *a, **k):
            calls.append(a)

    illu = _Illu(w)
    res = promote_task(task=t0, queue=_FakeQ(), media_service=w.svc, illustrator=illu,
                       review_fn=_Review(), topic={}, vision=_VisionStub())
    assert res["ok"] is False and res["atomic"] == {"used": False, "refused": "任务队列不支持单连接事务"}
    assert illu.new_id is None and calls == [] and _snap(w.db) == before


def test_r1_queue_on_other_db_file_refused_before_generation(tmp_path):
    w = _world(tmp_path, n_old=1)
    other = TaskQueue(tmp_path / "other.db", timezone="Asia/Shanghai")
    other.init_db()
    before = _snap(w.db)
    illu = _Illu(w)
    res = promote_task(task=w.q.get_task(w.tid), queue=other, media_service=w.svc, illustrator=illu,
                       review_fn=_Review(), topic={}, vision=_VisionStub())
    assert res["ok"] is False and "不是同一个库文件" in res["reason"]
    assert illu.new_id is None and _snap(w.db) == before
    other.close()


def test_r1_savepoint_conn_refuses_direct_commit_and_executescript(tmp_path):
    w = _world(tmp_path, n_old=1)
    before = _snap(w.db)
    with pt.promote_transaction(w.reg, w.q) as txn:
        assert w.reg.conn is w.q.conn
        with pytest.raises(pt.PromoteTransactionError):
            w.reg.conn.commit()
        with pytest.raises(pt.PromoteTransactionError):
            w.reg.conn.executescript("SELECT 1;")
        with pytest.raises(pt.PromoteTransactionError):
            w.reg.conn.rollback()
        w.q.update_status(w.tid, QUALITY_PASSED, payload={"x": 1})   # 内部 BEGIN/COMMIT → 保存点
        assert txn.state == "open"
    assert txn.state == "rolled_back"                    # 没有 mark_commit → 回滚
    assert _snap(w.db) == before and "x" not in w.q.get_task(w.tid).payload


def test_r1_inner_method_failure_rolls_back_to_its_savepoint_only_then_whole(tmp_path):
    w = _world(tmp_path, n_old=2)
    before = _snap(w.db)
    with pt.promote_transaction(w.reg, w.q) as txn:
        w.q.update_status(w.tid, QUALITY_PASSED, payload={"y": 2})
        with pytest.raises(MediaRegistryError):          # by 校验不过：方法内整批回滚到自己的保存点
            w.reg.supersede_assets(list(w.olds), by=w.new, reason="t", by_review_record=None)
        assert all(w.reg.get(o).verification_status == "VERIFIED" for o in w.olds)
        assert w.q.get_task(w.tid).payload.get("y") == 2  # 同事务内先前的写仍在
        txn.mark_commit()
        raise_later = True
    assert raise_later and txn.state == "committed"
    assert w.q.get_task(w.tid).payload.get("y") == 2 and _snap(w.db) != before


def test_r1_exception_inside_block_rolls_back_even_if_marked(tmp_path):
    w = _world(tmp_path, n_old=1)
    before = _snap(w.db)
    with pytest.raises(RuntimeError):
        with pt.promote_transaction(w.reg, w.q) as txn:
            w.q.update_status(w.tid, QUALITY_PASSED, payload={"z": 3})
            txn.mark_commit()
            raise RuntimeError("boom")
    assert txn.state == "rolled_back" and _snap(w.db) == before


def test_r1_other_connection_cannot_write_while_promote_txn_open(tmp_path):
    w = _world(tmp_path, n_old=1)
    with pt.promote_transaction(w.reg, w.q):
        c = sqlite3.connect(str(w.db), timeout=0.05)
        try:
            with pytest.raises(sqlite3.OperationalError):
                c.execute("BEGIN IMMEDIATE")
        finally:
            c.close()
