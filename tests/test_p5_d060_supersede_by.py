"""D-060 第 4 项专项（负责人 02:24 / 02:55）：

* 补图晋级定序：生成新图 → 新图单独通过证明校验与视觉审核 → 素材库单事务标旧图 superseded → 写回稿件进入
  合规链路。新图不过 → 整体回滚：旧图不标 superseded、任务状态与稿件不变、库字节不变（相对新图登记后）、
  不进复审。D-060 R1 起新图登记与各步同一事务：库字节不变改为相对晋级前，新图不登记（文件可留盘）。
* ``registry.supersede_assets`` 底层对 ``by`` 的校验：须为图片并满足 D-059「已通过」；不满足（非图片、未通过、
  已 superseded、不存在、哈希不符、非 VISION_OK、无记录）→ 整批回滚、抛错、库字节不变。
* ``--reuse-current`` 不生成图，也绝不做 supersede。
全部离线：不联网、不调模型；库与素材都在 tmp_path。
"""
from __future__ import annotations

import hashlib
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

from ttauto.media import supersede as sp
from ttauto.media.ai_illustration import IllustrationService
from ttauto.media.illustrate_promote import promote_task
from ttauto.media.registry import MediaRegistryError, VERIFICATION_SUPERSEDED
from ttauto.queue.status import QUALITY_PASSED, READY

from test_p5_d059_supersede import _Gen, _VisionStub, _vok, _world


def _files(db: Path):
    out = {}
    for suf in ("", "-wal"):
        p = Path(str(db) + suf)
        if p.exists():
            out[suf or "db"] = hashlib.sha256(p.read_bytes()).hexdigest()
    return out


def _dump(db: Path):
    c = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        return "\n".join(c.iterdump())
    finally:
        c.close()


def _snap(db: Path):
    return _files(db), _dump(db)


class _SpyReg:
    """包住真实素材库，只统计 supersede_assets 调用次数（其余照转）。"""

    def __init__(self, reg):
        self._reg, self.supersede_calls = reg, 0

    def supersede_assets(self, *a, **k):
        self.supersede_calls += 1
        return self._reg.supersede_assets(*a, **k)

    def __getattr__(self, name):
        return getattr(self._reg, name)


class _Illu:
    """真实 IllustrationService 生成并登记新图后，按 mode 制造「新图不过」，再记下库快照。"""

    def __init__(self, w, mode):
        self.w, self.mode, self.inner, self.snap = w, mode, IllustrationService(_Gen(start=7)), None
        self.new_path = None

    def ensure_for_topic(self, svc, topic, **kw):
        out = self.inner.ensure_for_topic(svc, topic, **kw)
        reg, aid = self.w.reg, out.asset_id
        self.new_path = reg.get(aid).local_path
        if self.mode == "hash":
            Path(reg.get(aid).local_path).write_bytes(b"tampered-after-registration")
        elif self.mode in ("not_candidate", "license", "non_image"):
            col, val = {"not_candidate": ("verification_status", "UNVERIFIED"),
                        "license": ("license_evidence", "本系统原创 AI 配图；到期=2020-01-01"),
                        "non_image": ("media_type", "video")}[self.mode]
            reg.conn.execute(f"UPDATE media_assets SET {col}=? WHERE asset_id=?", (val, aid))
            # D-060 R1（D-045 调整）：此刻处在晋级单事务内，连接拒绝直接 commit()；篡改随事务生效/回滚。
            # 原写法：reg.conn.commit()
        self.snap = _snap(self.w.db)
        return out


class _RaisingVision(_VisionStub):
    def check_image(self, path, *, topic_text=""):
        self.calls.append(str(path))
        raise RuntimeError("vision backend down")


FAIL_MODES = ["vision_off_topic", "vision_exception", "vision_missing", "hash", "not_candidate", "license",
              "non_image"]


# D-060 R1（负责人 03:44 / 12-04，D-045 方式）：原名 ``test_promote_new_image_fails_rolls_back_everything``。
# 原断言：「_snap(w.db) == illu.snap（新图登记之后，库字节与内容均未再变）」与「vision.calls == [w.reg.get(新图).local_path]」
# ——即新图登记本身会留在库里。R1 后新图登记与其余各步同一事务，新图不过 → 连登记一起回滚。新断言：库字节与内容
# 与晋级前完全一致、新图在库里不存在、新图文件可留在磁盘、视觉看的是该文件。
@pytest.mark.parametrize("mode", FAIL_MODES)
def test_d060r1_promote_new_image_fails_rolls_back_including_registration(tmp_path, mode):
    w = _world(tmp_path, n_old=2)
    spy = _SpyReg(w.reg)
    w.svc.registry = spy
    snap_before = _snap(w.db)
    task_before = w.q.get_task(w.tid)
    payload_before, status_before = dict(task_before.payload), task_before.status
    olds = list(w.olds) + [w.new]
    vision = {"vision_off_topic": _VisionStub(ok=False), "vision_exception": _RaisingVision(),
              "vision_missing": None}.get(mode, _VisionStub())
    illu = _Illu(w, mode if mode in ("hash", "not_candidate", "license", "non_image") else "none")
    reviews = []
    res = promote_task(task=task_before, queue=w.q, media_service=w.svc, illustrator=illu,
                       review_fn=lambda **k: reviews.append(k) or SimpleNamespace(releases=True),
                       topic={"title": "滑雪赛事"}, vision=vision)
    assert res["illustration"]["ok"] is True
    assert res["ok"] is False and res["promoted"] is False and "整体回滚" in res["reason"]
    assert res["new_image_check"].get("passed") is not True
    assert spy.supersede_calls == 0 and "superseded" not in res and reviews == []
    for o in olds:
        assert w.reg.get(o).verification_status == "VERIFIED"
    t = w.q.get_task(w.tid)
    assert t.status == status_before == QUALITY_PASSED and t.payload == payload_before
    assert _snap(w.db) == snap_before                   # R1：连新图登记一起回滚，库字节与内容同晋级前
    assert w.reg.get(res["illustration"]["asset_id"]) is None          # 新图在库里不登记
    assert res["atomic"]["rolled_back"] is True and res["atomic"]["committed"] is False
    assert illu.new_path and Path(illu.new_path).exists()               # 新图文件可留盘
    if mode in ("hash", "not_candidate", "license", "non_image"):
        assert vision.calls == []                       # 证明/授权/哈希不过就不调视觉
    elif mode != "vision_missing":
        assert vision.calls == [illu.new_path]


def test_promote_new_image_passes_supersedes_in_one_batch_then_ready(tmp_path):
    w = _world(tmp_path, n_old=2)
    spy = _SpyReg(w.reg)
    w.svc.registry = spy
    res = promote_task(task=w.q.get_task(w.tid), queue=w.q, media_service=w.svc,
                       illustrator=IllustrationService(_Gen(start=7)),
                       review_fn=lambda **k: SimpleNamespace(releases=True),
                       topic={"title": "滑雪赛事"}, vision=_VisionStub())
    new2 = res["illustration"]["asset_id"]
    assert res["promoted"] is True and w.q.get_task(w.tid).status == READY
    assert spy.supersede_calls == 1 and sorted(res["superseded"]) == sorted(w.olds + [w.new])
    for o in w.olds + [w.new]:
        assert w.reg.get(o).verification_notes == f"superseded_by={new2}"


def test_promote_review_failure_after_supersede_keeps_status(tmp_path):
    # 新图已通过并已标旧图；合规链路（复审）不过 → 任务保持 QUALITY_PASSED，不进 READY（失败关闭）
    # D-060 R1：此时事务内已做的新图登记与旧图标记一并回滚（见 test_p5_d060_r1_atomic），本例断言不变
    w = _world(tmp_path, n_old=1)
    res = promote_task(task=w.q.get_task(w.tid), queue=w.q, media_service=w.svc,
                       illustrator=IllustrationService(_Gen(start=7)),
                       review_fn=lambda **k: SimpleNamespace(releases=False), topic={}, vision=_VisionStub())
    assert res["promoted"] is False and "复审未通过" in res["reason"]
    assert w.q.get_task(w.tid).status == QUALITY_PASSED


# ------------------------------------------------------------------ 素材库底层：by 校验整批回滚
BY_CASES = ["non_image", "not_candidate", "license_expired", "superseded", "missing", "hash", "vision_off_topic",
            "vision_sha_mismatch", "no_record", "other_asset_record"]


@pytest.mark.parametrize("case", BY_CASES)
def test_registry_supersede_by_not_passed_rolls_back_whole_batch(tmp_path, case):
    w = _world(tmp_path, n_old=3)
    by = w.new
    rec = _vok(w)
    if case == "non_image":
        w.reg.conn.execute("UPDATE media_assets SET media_type='video' WHERE asset_id=?", (by,))
    elif case == "not_candidate":
        w.reg.conn.execute("UPDATE media_assets SET verification_status='UNVERIFIED' WHERE asset_id=?", (by,))
    elif case == "license_expired":
        w.reg.conn.execute("UPDATE media_assets SET license_evidence=? WHERE asset_id=?",
                           ("本系统原创 AI 配图；生成时间=2026-11-01后失效", by))
    elif case == "superseded":
        w.reg.conn.execute("UPDATE media_assets SET verification_status=? WHERE asset_id=?",
                           (VERIFICATION_SUPERSEDED, by))
    elif case == "missing":
        by = "0" * 32
    elif case == "hash":
        Path(w.reg.get(by).local_path).write_bytes(b"changed")
    elif case == "vision_off_topic":
        for r in rec["media_results"]["vision"]["results"]:
            r.update(ok=False, code="VISION_OFF_TOPIC")
    elif case == "vision_sha_mismatch":
        for r in rec["media_results"]["vision"]["results"]:
            r["file_sha256"] = "f" * 64
    elif case == "no_record":
        rec = None
    elif case == "other_asset_record":
        rec = _vok(w, ids=list(w.olds))
    w.reg.conn.commit()
    before = _snap(w.db)
    with pytest.raises(MediaRegistryError):
        w.reg.supersede_assets(list(w.olds), by=by, reason="t", by_review_record=rec)
    assert _snap(w.db) == before
    for o in w.olds:
        assert w.reg.get(o).verification_status == "VERIFIED"


def test_registry_supersede_by_passed_marks_whole_batch(tmp_path):
    w = _world(tmp_path, n_old=3)
    assert w.reg.supersede_assets(list(w.olds), by=w.new, reason="t", by_review_record=_vok(w)) == w.olds
    assert all(w.reg.get(o).verification_status == VERIFICATION_SUPERSEDED for o in w.olds)


def test_registry_supersede_bad_old_in_batch_rolls_back_all(tmp_path):
    w = _world(tmp_path, n_old=2)
    before = _snap(w.db)
    with pytest.raises(MediaRegistryError):
        w.reg.supersede_assets(list(w.olds) + ["1" * 32], by=w.new, reason="t", by_review_record=_vok(w))
    assert _snap(w.db) == before


# ------------------------------------------------------------------ --reuse-current 绝不 supersede
@pytest.mark.parametrize("n_old", [0, 1, 2])
def test_reuse_current_never_supersedes(tmp_path, n_old):
    import test_p5_d060_reuse_current as rc
    w = rc._world(tmp_path, n_old=n_old)
    spy = _SpyReg(w.reg)
    w.svc.registry = spy
    res = rc._run(w)
    assert res["ok"] is True and w.q.get_task(w.tid).status == READY
    assert spy.supersede_calls == 0 and res["image_generation_calls"] == 0
    for o in w.olds:
        assert not sp.is_superseded(w.reg.get(o))
