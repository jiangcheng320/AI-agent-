"""D-059 第 2 项：被替换的旧 AI 图标 superseded；复审/闸门/晋级跳过 superseded，但逐张核对稿件当前引用的素材；
media-supersede CLI 默认只报告、--apply 才写库且幂等、生产角色拒绝；发布路径永不使用 superseded 素材。

全部离线：不联网、不调模型；素材用本地 PNG；库为 tmp_path 下的测试库。
"""
from __future__ import annotations

import hashlib
import io
import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image

from content_quality import AuditRecorder, ReleaseGate
from content_quality import media_checker
from content_quality.config import ReviewConfig
from content_quality.license_policy import structured_publish_candidate
from content_quality.models import ReviewContext, compute_content_hash, draft_from_dict
from ttauto import cli, db_guard
from ttauto.media import supersede as sp
from ttauto.media.ai_illustration import IllustrationService
from ttauto.media.illustrate_promote import evaluate_media, promote_task
from ttauto.media.registry import (MediaRegistry, MediaRegistryError, VERIFICATION_SUPERSEDED)
from ttauto.publisher import DryRunPublisher, PublishBlockedError, ToutiaoPublisher
from ttauto.queue import TaskQueue
from ttauto.queue.status import QUALITY_PASSED, READY
from ttauto.writer import ARTICLE, ContentDraft


# ------------------------------------------------------------------ 工具
def _png(color) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (1280, 720), color).save(buf, format="PNG")
    return buf.getvalue()


class _Gen:
    """离线图像生成替身：每次给不同颜色，保证两张图哈希不同。"""

    def __init__(self, start=0):
        self.calls = start

    def generate(self, prompt, *, context):
        from ttauto.media.ai_illustration import GenerationRaw
        self.calls += 1
        return GenerationRaw(ok=True, data=_png((40 * self.calls % 255, 120, 180)),
                             # D-059f：夹具模型改为证明「模型」封闭白名单值（ark_image_generator.DEFAULT_MODEL），
                             # 原为 "test-fake-v1"（不在白名单 → 证明按到期处理）；断言不变。
                             model="doubao-seedream-5-0-flash-260915", prompt_used=prompt)


def _service(db: Path, tmp_path: Path):
    from ttauto.media import MediaService
    reg = MediaRegistry(db, timezone="Asia/Shanghai")
    reg.init_db()
    return reg, MediaService(reg, media_dir=tmp_path / "media",
                             require_media_for=["article", "video"])


def _draft():
    return ContentDraft(ARTICLE, title="滑雪赛事雪道滑行示意", body="雪场开放，游客有序滑行。\n\n本文由AI生成。")


def _world(tmp_path, *, n_old=1):
    """同一库：一篇稿件 + n_old 张旧 AI 图 + 一张新 AI 图（稿件 extra 指向新图）。"""
    db = tmp_path / "w.db"
    q = TaskQueue(db, timezone="Asia/Shanghai")
    q.init_db()
    task, _ = q.create_task(task_type="hotspot", dedup_key="k-d059", title="滑雪赛事",
                            content_type="article", payload={}, status=QUALITY_PASSED)
    tid = task.task_id
    reg, svc = _service(db, tmp_path)
    ill = IllustrationService(_Gen())
    olds = []
    draft = _draft()
    for _ in range(n_old):
        out = ill.ensure_for_topic(svc, {"title": "滑雪赛事"}, draft=draft, bind_id=tid)
        assert out.ok, out.reason
        olds.append(out.asset_id)
    out = ill.ensure_for_topic(svc, {"title": "滑雪赛事"}, draft=draft, bind_id=tid)
    assert out.ok, out.reason
    new = out.asset_id
    assert draft.extra.get("ai_illustration_asset_id") == new
    q.update_status(tid, QUALITY_PASSED, payload={"content": draft.to_dict()})
    return SimpleNamespace(db=db, q=q, reg=reg, svc=svc, tid=tid, olds=olds, new=new, draft=draft)


def _vision_record(audit_dir: Path, tid: str, content: dict, assets) -> None:
    sha = compute_content_hash(draft_from_dict(content))
    from content_quality.models import ReviewRecord
    results = [{"asset_id": a.asset_id, "ok": ok, "code": "VISION_OK" if ok else "VISION_OFF_TOPIC",
                "file_sha256": a.sha256} for a, ok in assets]
    AuditRecorder(audit_dir, timezone="Asia/Shanghai").write(ReviewRecord(
        content_id=tid, content_type="article", version=1, content_sha256=sha,
        review_time="2026-12-04T12:00:00+08:00",
        media_results={"vision": {"configured": True, "results": results}}))


def _vok(w, ids=None):
    """D-060 第 4 项：本库素材（默认全部）在当前正文哈希下视觉 VISION_OK 的审核记录。"""
    ids = ids or [r.asset_id for r in w.reg.list_by_trend(w.tid)]
    return {"content_sha256": compute_content_hash(w.draft),
            "media_results": {"vision": {"configured": True, "results": [
                {"asset_id": a, "ok": True, "code": "VISION_OK", "file_sha256": w.reg.get(a).sha256}
                for a in ids]}}}


class _VisionStub:
    """D-060 第 4 项（负责人 02:55 定序）：补图晋级先对新图单独做视觉审核。离线视觉替身：记录调用顺序，
    按 ``ok`` 返回 VISION_OK / VISION_OFF_TOPIC，file_sha256 取文件实际哈希（不联网、不调模型）。"""

    def __init__(self, ok=True, log=None):
        self.ok, self.calls, self.log = ok, [], log if log is not None else []

    def check_image(self, path, *, topic_text=""):
        self.calls.append(str(path))
        self.log.append(("vision", str(path)))
        sha = hashlib.sha256(Path(path).read_bytes()).hexdigest()
        d = {"ok": self.ok, "code": "VISION_OK" if self.ok else "VISION_OFF_TOPIC", "reason": "",
             "file_sha256": sha, "called": True}
        return SimpleNamespace(to_dict=lambda: dict(d))


def _cfg(db: Path, audit_dir: Path):
    return SimpleNamespace(
        db_path=str(db),
        app=SimpleNamespace(timezone="Asia/Shanghai", log_level="WARNING", mode="dry_run"),
        database=SimpleNamespace(busy_timeout_ms=2000, journal_mode="WAL"),
        quality=SimpleNamespace(audit_dir=str(audit_dir), to_review_config=lambda: ReviewConfig()),
    )


def _sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def _rec(aid, *, status="VERIFIED", ai=True, candidate=True):
    return SimpleNamespace(
        asset_id=aid, media_type="image", verification_status=status,
        source_platform="ai_illustration" if ai else "manual",
        source_url="ai-illustration://local/x" if ai else "https://example.org/x.png",
        publish_candidate=candidate and status in ("VERIFIED", "DEFERRED"),
        rights_status="owned", file_present=True, sha256="")


# ------------------------------------------------------------------ 引用口径
def test_referenced_ids_union_of_four_fields_dedup():
    p = {"content": {"extra": {"ai_illustration_asset_id": "a"}}, "illustration": {"asset_id": "b"},
         "asset_ids": ["c", "a"], "media": {"asset_ids": ["d"]}}
    assert sp.referenced_asset_ids(p) == ["a", "b", "c", "d"]
    assert sp.referenced_asset_ids(None) == []
    assert sp.referenced_asset_ids({"content": "x", "illustration": "y", "media": [1]}) == []


def test_select_skips_superseded_when_reference_valid():
    recs = [_rec("old", status=VERIFICATION_SUPERSEDED), _rec("new")]
    active, problems = sp.select_assets(recs, {"illustration": {"asset_id": "new"}})
    assert [r.asset_id for r in active] == ["new"] and problems == []


@pytest.mark.parametrize("payload,needle", [
    ({"illustration": {"asset_id": "old"}}, "已被替换"),
    ({"content": {"extra": {"ai_illustration_asset_id": "old"}}}, "已被替换"),
    ({"asset_ids": ["new", "old"]}, "已被替换"),
    ({"media": {"asset_ids": ["old"]}}, "已被替换"),
    ({"illustration": {"asset_id": "ghost"}}, "不存在"),
    ({"asset_ids": ["new", "ghost"]}, "不存在"),
    ({}, "没有引用任何素材"),
    (None, "没有引用任何素材"),
])
def test_select_fails_closed_on_bad_reference(payload, needle):
    recs = [_rec("old", status=VERIFICATION_SUPERSEDED), _rec("new")]
    _, problems = sp.select_assets(recs, payload)
    assert problems and any(needle in p for p in problems)


def test_select_unchanged_for_old_dbs_without_superseded():
    """旧库没有 superseded 行、稿件也没写引用：与改前一致（全部参与、无问题）。"""
    recs = [_rec("a"), _rec("b", candidate=False)]
    active, problems = sp.select_assets(recs, {})
    assert active == recs and problems == []


def test_candidates_only_unreferenced_ai_not_superseded():
    recs = [_rec("ref"), _rec("old"), _rec("human", ai=False),
            _rec("gone", status=VERIFICATION_SUPERSEDED)]
    c = sp.supersede_candidates(recs, {"illustration": {"asset_id": "ref"}})
    assert [r.asset_id for r in c] == ["old"]


# ------------------------------------------------------------------ 素材库单事务
def test_registry_supersede_marks_and_records_replacement(tmp_path):
    w = _world(tmp_path)
    old = w.olds[0]
    assert w.reg.get(old).publish_candidate is True
    # D-060 第 4 项（D-045 调整）：supersede_assets 现须给出新图审核记录（VISION_OK），补传 by_review_record
    changed = w.reg.supersede_assets([old], by=w.new, reason="换图", by_review_record=_vok(w))
    assert changed == [old]
    rec = w.reg.get(old)
    assert rec.verification_status == VERIFICATION_SUPERSEDED
    assert rec.verification_notes == f"superseded_by={w.new}"
    assert rec.payload["superseded"]["by"] == w.new
    assert rec.payload["superseded"]["previous_verification_status"] == "VERIFIED"
    assert rec.publish_candidate is False
    # 不动版权：rights_status 与授权列不变
    assert rec.rights_status == "owned"
    assert structured_publish_candidate(w.reg.get(w.new)).ok is True
    # 幂等
    assert w.reg.supersede_assets([old], by=w.new, reason="换图", by_review_record=_vok(w)) == []


def test_registry_supersede_whole_batch_rolls_back(tmp_path):
    w = _world(tmp_path, n_old=2)
    with pytest.raises(MediaRegistryError):
        w.reg.supersede_assets([w.olds[0], "does-not-exist"], by=w.new, reason="换图")
    assert w.reg.get(w.olds[0]).verification_status == "VERIFIED"


@pytest.mark.parametrize("case", ["missing_new", "self", "new_superseded", "other_trend", "non_ai",
                                  "empty_reason"])
def test_registry_supersede_refusals(tmp_path, case):
    w = _world(tmp_path, n_old=2)
    a, b = w.olds
    if case == "missing_new":
        args = ([a], "nope", "r")
    elif case == "self":
        args = ([w.new], w.new, "r")
    elif case == "new_superseded":
        # D-060 第 4 项（D-045 调整）：supersede_assets 现须给出新图审核记录（VISION_OK），补传 by_review_record
        w.reg.supersede_assets([b], by=w.new, reason="r", by_review_record=_vok(w))
        args = ([a], b, "r")
    elif case == "other_trend":
        w.reg.conn.execute("UPDATE media_assets SET trend_id='other' WHERE asset_id=?", (a,))
        w.reg.conn.commit()
        args = ([a], w.new, "r")
    elif case == "non_ai":
        w.reg.conn.execute("UPDATE media_assets SET source_platform='manual' WHERE asset_id=?", (a,))
        w.reg.conn.commit()
        args = ([a], w.new, "r")
    else:
        args = ([a], w.new, "")
    # D-060 第 4 项（D-045 调整）：supersede_assets 现须给出新图审核记录（VISION_OK），补传 by_review_record
    with pytest.raises(MediaRegistryError):
        w.reg.supersede_assets(args[0], by=args[1], reason=args[2], by_review_record=_vok(w))
    assert w.reg.get(a).verification_status == "VERIFIED"


# ------------------------------------------------------------------ 闸门
class _Q:
    def __init__(self, task):
        self.t = task

    def get_task(self, tid):
        return self.t if tid == self.t.task_id else None


class _Reg:
    def __init__(self, recs):
        self.recs = recs

    def list_by_trend(self, key):
        return list(self.recs)


def _gate_task(payload):
    payload = {"content": {"content_type": "article"}, **payload}
    return SimpleNamespace(task_id="t-d059", status="READY", content_type="article", trend_id="t-d059",
                           title="滑雪赛事", payload=payload)


def _gate(tmp_path, payload, recs):
    task = _gate_task(payload)
    rec = AuditRecorder(tmp_path / "review", timezone="Asia/Shanghai")
    return ReleaseGate(rec, timezone="Asia/Shanghai", task_queue=_Q(task),
                       media_registry=_Reg(recs)).check_by_task_id("t-d059")


def _failed(res):
    return {c.name for c in res.checks if not c.ok}


def test_gate_skips_superseded_asset_from_asset_list(tmp_path):
    recs = [_rec("old", status=VERIFICATION_SUPERSEDED), _rec("new")]
    res = _gate(tmp_path, {"illustration": {"asset_id": "new"}}, recs)
    assert [a["asset_id"] for a in res.assets] == ["new"]
    assert sp.REFERENCE_PROBLEM_CODE not in _failed(res)


@pytest.mark.parametrize("payload", [
    {"illustration": {"asset_id": "old"}},
    {"illustration": {"asset_id": "ghost"}},
    {"content": {"extra": {"ai_illustration_asset_id": "ghost"}}},
    {},
])
def test_gate_fails_closed_on_bad_reference(tmp_path, payload):
    recs = [_rec("old", status=VERIFICATION_SUPERSEDED), _rec("new")]
    res = _gate(tmp_path, payload, recs)
    assert res.ok is False
    assert sp.REFERENCE_PROBLEM_CODE in _failed(res)
    assert all(a["asset_id"] != "old" for a in res.assets)


def test_gate_missing_reference_fails_even_without_superseded(tmp_path):
    res = _gate(tmp_path, {"illustration": {"asset_id": "ghost"}}, [_rec("new")])
    assert res.ok is False and sp.REFERENCE_PROBLEM_CODE in _failed(res)


def test_gate_old_db_without_superseded_has_no_reference_check(tmp_path):
    res = _gate(tmp_path, {}, [_rec("a")])
    assert sp.REFERENCE_PROBLEM_CODE not in _failed(res)


# ------------------------------------------------------------------ 复审（media_checker）
def _ctx(assets, problems, *, required=True):
    return ReviewContext(content_id="t", content_type="article" if required else "micro_post",
                         version=1, draft=_draft(), assets=assets, media_required=required,
                         requires_image=required, extra={"media_reference_problems": problems}
                         if problems else {})


@pytest.mark.parametrize("required", [True, False])
def test_media_checker_reference_problem_is_blocking_not_downgraded(required):
    res = media_checker.check(_ctx([], ["稿件引用的素材 x 已被替换（superseded），不得使用"],
                                   required=required))
    codes = {(f.code, f.severity) for f in res.findings}
    assert ("MEDIA_REFERENCE_INVALID", media_checker.SEVERITY_BLOCKING) in codes
    assert res.status == media_checker.CHECK_FAIL


def test_media_checker_unchanged_without_problems():
    res = media_checker.check(_ctx([], [], required=False))
    assert res.status == media_checker.CHECK_NOT_APPLICABLE


def test_cli_review_selection_uses_draft_reference():
    task = SimpleNamespace(payload={"illustration": {"asset_id": "new"}})
    recs = [_rec("old", status=VERIFICATION_SUPERSEDED), _rec("new")]
    draft = ContentDraft(ARTICLE, title="t", body="b")
    draft.extra["ai_illustration_asset_id"] = "old"
    assets, problems = cli._cq_select_assets(recs, task, draft)
    assert [a.asset_id for a in assets] == ["new"] and problems
    draft.extra["ai_illustration_asset_id"] = "new"
    assets, problems = cli._cq_select_assets(recs, task, draft)
    assert [a.asset_id for a in assets] == ["new"] and problems == []
    assert cli._cq_extra_with_refs({"a": 1}, []) == {"a": 1}
    assert cli._cq_extra_with_refs({"a": 1}, ["p"]) == {"a": 1, "media_reference_problems": ["p"]}


# ------------------------------------------------------------------ 晋级 evaluate_media
def test_evaluate_media_without_payload_fails_closed_when_superseded_present(tmp_path):
    w = _world(tmp_path)
    # D-060 第 4 项（D-045 调整）：supersede_assets 现须给出新图审核记录（VISION_OK），补传 by_review_record
    w.reg.supersede_assets(w.olds, by=w.new, reason="r", by_review_record=_vok(w))
    out = evaluate_media(w.reg, w.tid)
    assert out["media_ok"] is False and out["license_ok"] is False
    assert any("没有引用任何素材" in r for r in out["reasons"])


def test_evaluate_media_with_payload_skips_superseded(tmp_path):
    w = _world(tmp_path)
    before = evaluate_media(w.reg, w.tid, payload={"content": w.draft.to_dict()})
    # D-060 第 4 项（D-045 调整）：supersede_assets 现须给出新图审核记录（VISION_OK），补传 by_review_record
    w.reg.supersede_assets(w.olds, by=w.new, reason="r", by_review_record=_vok(w))
    out = evaluate_media(w.reg, w.tid, payload={"content": w.draft.to_dict()})
    assert [a["asset_id"] for a in out["assets"]] == [w.new]
    assert out["media_ok"] is True and out["license_ok"] is True
    assert len(before["assets"]) == 2
    bad = evaluate_media(w.reg, w.tid, payload={"illustration": {"asset_id": w.olds[0]}})
    assert bad["license_ok"] is False and any("已被替换" in r for r in bad["reasons"])


# D-060 第 4 项反转（D-045 方式）。最初原名 ``test_swap_marks_old_in_registry_transaction``（原断言：不给审核记录
# 也能标记）；d55e4f4 改名为 ``test_d060_inverted_swap_requires_review_record_else_rolls_back``。负责人 02:55 定序
# （生成新图 → 新图通过证明校验与视觉审核 → 同一事务标旧图 → 合规链路）后再改名为本名：断言不变且与定序一致——
# 没有新图视觉记录 → 素材库整批回滚、抛错、旧图不动；给出新图 VISION_OK 记录 → 标记，再调幂等返回 []。
def test_d060_ordered_swap_needs_new_image_vision_record_else_rolls_back(tmp_path):
    w = _world(tmp_path, n_old=2)
    payload = {"content": w.draft.to_dict()}
    with pytest.raises(MediaRegistryError):
        sp.supersede_after_swap(w.reg, w.tid, payload, w.new)
    for o in w.olds:
        assert w.reg.get(o).verification_status == "VERIFIED"
    assert sp.supersede_after_swap(w.reg, w.tid, payload, w.new, review_record=_vok(w)) == w.olds
    for o in w.olds:
        assert w.reg.get(o).verification_notes == f"superseded_by={w.new}"
    assert sp.supersede_after_swap(w.reg, w.tid, payload, w.new, review_record=_vok(w)) == []


@pytest.mark.parametrize("case", ["not_referenced", "new_not_candidate", "no_method"])
def test_swap_does_not_mark_when_new_image_not_established(tmp_path, case):
    w = _world(tmp_path)
    payload = {"content": w.draft.to_dict()}
    reg = w.reg
    if case == "not_referenced":
        payload = {"illustration": {"asset_id": w.olds[0]}}
    elif case == "new_not_candidate":
        w.reg.conn.execute("UPDATE media_assets SET verification_status='UNVERIFIED' WHERE asset_id=?",
                           (w.new,))
        w.reg.conn.commit()
    else:
        reg = _Reg(list(w.reg.list_by_trend(w.tid)))
    assert sp.supersede_after_swap(reg, w.tid, payload, w.new) == []
    assert w.reg.get(w.olds[0]).verification_status == "VERIFIED"


# D-060 第 4 项（D-045 方式，负责人 02:55 定序后重新定断言）。最初原名
# ``test_promote_flow_supersedes_old_after_successful_swap``（原断言：换图后、复审前标旧图并晋级 READY）；
# d55e4f4 改名为 ``test_d060_inverted_promote_flow_with_old_image_fails_closed_at_supersede``（断言：标记时新图
# 无审核记录 → 整批回滚、未进复审、旧图不动、不进 READY）。现定序为：生成新图 → 新图单独通过证明校验与视觉
# 审核 → 素材库单事务标旧图 superseded → 写回稿件进入合规链路 → READY。新断言：视觉只看新图且先于复审；
# 旧图（含此前的 w.new）都标为被新图替换；复审时稿件已引用新图；晋级 READY。
def test_d060_ordered_promote_new_image_vetted_then_supersede_then_compliance_ready(tmp_path):
    w = _world(tmp_path)
    # 晋级前：稿件仍指向旧图（模拟换图前状态）
    content = w.draft.to_dict()
    content["extra"] = dict(content.get("extra") or {}, ai_illustration_asset_id=w.olds[0])
    w.q.update_status(w.tid, QUALITY_PASSED, payload={"content": content})
    log = []
    vision = _VisionStub(log=log)

    def review_fn(*, task_id, draft, topic, task):
        log.append(("review", tuple(sp.referenced_asset_ids(task.payload)),
                    tuple(r.asset_id for r in w.reg.list_by_trend(w.tid) if sp.is_superseded(r))))
        return SimpleNamespace(releases=True)

    res = promote_task(task=w.q.get_task(w.tid), queue=w.q, media_service=w.svc,
                       illustrator=IllustrationService(_Gen(start=5)), review_fn=review_fn,
                       vision=vision)
    new2 = res["illustration"]["asset_id"]
    assert res["illustration"]["ok"] is True and new2 not in (w.new, w.olds[0])
    assert res["new_image_check"]["passed"] is True and res["new_image_check"]["vision_ok"] is True
    assert vision.calls == [w.reg.get(new2).local_path]                  # 视觉只看新图
    assert [x[0] for x in log] == ["vision", "review"]                   # 新图视觉先于复审
    assert log[1][1] == (new2,) and set(log[1][2]) == {w.olds[0], w.new}  # 复审时已引用新图、旧图已标
    assert sorted(res["superseded"]) == sorted([w.olds[0], w.new])
    for o in (w.olds[0], w.new):
        r = w.reg.get(o)
        assert r.verification_status == VERIFICATION_SUPERSEDED and r.verification_notes == f"superseded_by={new2}"
    assert w.reg.get(new2).verification_status == "VERIFIED"
    assert res["promoted"] is True and w.q.get_task(w.tid).status == READY


def test_promote_flow_keeps_state_when_supersede_fails(tmp_path, monkeypatch):
    w = _world(tmp_path)

    def boom(*a, **k):
        raise MediaRegistryError("forced")

    monkeypatch.setattr(w.reg, "supersede_assets", boom)
    # D-045：D-060 第 4 项定序后新图须先过视觉，替身补传离线视觉（断言不变）
    res = promote_task(task=w.q.get_task(w.tid), queue=w.q, media_service=w.svc,
                       illustrator=IllustrationService(_Gen()),
                       review_fn=lambda **k: SimpleNamespace(releases=True), vision=_VisionStub())
    assert res["promoted"] is False and "标记被替换旧图失败" in res["reason"]
    assert w.q.get_task(w.tid).status == QUALITY_PASSED


# ------------------------------------------------------------------ CLI media-supersede
def _cli_world(tmp_path, *, vision_new=True, ref_old=False):
    w = _world(tmp_path)
    audit = tmp_path / "review"
    content = w.draft.to_dict()
    _vision_record(audit, w.tid, content, [(w.reg.get(w.new), vision_new),
                                          (w.reg.get(w.olds[0]), False)])
    if ref_old:
        w.q.update_status(w.tid, QUALITY_PASSED, payload={"asset_ids": [w.olds[0]]})
    w.reg.close()
    w.q.close()
    return w, audit


def _run(monkeypatch, capsys, cfg, *argv):
    monkeypatch.setattr(cli, "load_config", lambda *_a, **_k: cfg)
    rc = cli.main(["media-supersede", *argv, "--json"])
    out = capsys.readouterr()
    data = json.loads(out.out) if out.out.strip().startswith("{") else None
    return rc, data, out.err


def _status(db, aid):
    c = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        return c.execute("SELECT verification_status, verification_notes FROM media_assets "
                         "WHERE asset_id=?", (aid,)).fetchone()
    finally:
        c.close()


def test_cli_dry_run_reports_without_touching_db(tmp_path, monkeypatch, capsys):
    w, audit = _cli_world(tmp_path)
    before = _sha(w.db)
    rc, data, _ = _run(monkeypatch, capsys, _cfg(w.db, audit), w.tid)
    assert rc == 0 and data["apply"] is False
    r = data["results"][0]
    assert r["eligible"] is True and r["candidates"] == [w.olds[0]] and r["by"] == w.new
    assert "changed" not in r
    assert _sha(w.db) == before
    assert _status(w.db, w.olds[0])[0] == "VERIFIED"


def test_cli_apply_then_apply_again_is_idempotent(tmp_path, monkeypatch, capsys):
    w, audit = _cli_world(tmp_path)
    cfg = _cfg(w.db, audit)
    rc, data, _ = _run(monkeypatch, capsys, cfg, w.tid, "--apply")
    assert rc == 0 and data["results"][0]["changed"] == [w.olds[0]]
    assert _status(w.db, w.olds[0]) == (VERIFICATION_SUPERSEDED, f"superseded_by={w.new}")
    assert _status(w.db, w.new)[0] == "VERIFIED"
    rc2, data2, _ = _run(monkeypatch, capsys, cfg, w.tid, "--apply")
    assert rc2 == 0 and data2["results"][0]["changed"] == [] and data2["results"][0]["candidates"] == []
    assert data2["results"][0]["already_superseded"] == [w.olds[0]]


@pytest.mark.parametrize("variant", ["vision_missing", "ref_old", "unknown_task"])
def test_cli_does_not_mark_when_current_reference_not_passed(tmp_path, monkeypatch, capsys, variant):
    w, audit = _cli_world(tmp_path, vision_new=(variant != "vision_missing"),
                          ref_old=(variant == "ref_old"))
    before = _sha(w.db)
    tid = "no-such-task" if variant == "unknown_task" else w.tid
    rc, data, _ = _run(monkeypatch, capsys, _cfg(w.db, audit), tid, "--apply")
    r = data["results"][0]
    assert r["eligible"] is False and r.get("changed", []) == [] and r["candidates"] == []
    assert _status(w.db, w.olds[0])[0] == "VERIFIED"
    if variant != "ref_old":
        assert _sha(w.db) == before


def test_cli_vision_hash_must_match_file(tmp_path, monkeypatch, capsys):
    w, audit = _cli_world(tmp_path)
    rec_path = next((audit / w.tid).glob("v*.json"))
    d = json.loads(rec_path.read_text(encoding="utf-8"))
    for r in d["media_results"]["vision"]["results"]:
        r["file_sha256"] = "0" * 64
    rec_path.write_text(json.dumps(d), encoding="utf-8")
    rc, data, _ = _run(monkeypatch, capsys, _cfg(w.db, audit), w.tid)
    assert data["results"][0]["eligible"] is False


def test_cli_apply_refused_for_production_role(tmp_path, monkeypatch, capsys):
    w, audit = _cli_world(tmp_path)
    before = _sha(w.db)
    monkeypatch.setattr(db_guard, "PRODUCTION_DB", Path(w.db).resolve())
    for declared in ("", "production"):
        monkeypatch.setenv("TTAUTO_DB_ROLE", declared)
        rc, data, err = _run(monkeypatch, capsys, _cfg(w.db, audit), w.tid, "--apply")
        assert rc != 0 and data is None
        assert "数据库安全守卫拒绝执行" in err
    assert _sha(w.db) == before
    assert _status(w.db, w.olds[0])[0] == "VERIFIED"


def test_cli_apply_refused_for_unknown_role(tmp_path, monkeypatch, capsys):
    w, audit = _cli_world(tmp_path)
    monkeypatch.delenv("TTAUTO_DB_ROLE", raising=False)
    monkeypatch.delenv("TTAUTO_DB_ALLOW_UNMARKED", raising=False)
    rc, data, err = _run(monkeypatch, capsys, _cfg(w.db, audit), w.tid, "--apply")
    assert rc != 0 and "数据库安全守卫拒绝执行" in err
    assert _status(w.db, w.olds[0])[0] == "VERIFIED"


def test_cli_parser_registers_media_supersede_without_touching_other_entries():
    parser = cli.build_parser() if hasattr(cli, "build_parser") else None
    if parser is None:
        pytest.skip("无 build_parser")
    ns = parser.parse_args(["media-supersede", "abc"])
    assert ns.func is cli.cmd_media_supersede and ns.apply is False
    ns2 = parser.parse_args(["illustrate-promote", "abc"])
    assert ns2.func is cli.cmd_illustrate_promote


# ------------------------------------------------------------------ 发布路径
def test_superseded_record_is_never_publish_candidate(tmp_path):
    w = _world(tmp_path)
    # D-060 第 4 项（D-045 调整）：supersede_assets 现须给出新图审核记录（VISION_OK），补传 by_review_record
    w.reg.supersede_assets(w.olds, by=w.new, reason="r", by_review_record=_vok(w))
    assert w.reg.get(w.olds[0]).publish_candidate is False


def test_publish_path_never_uses_superseded_asset(tmp_path):
    """发布器只认闸门：引用 superseded 素材的稿件被拒；放行判断里的素材永远不含 superseded。
    只用 DryRun 与未接真实客户端的 ToutiaoPublisher（不外发），real_publish 恒为 False。"""
    recs = [_rec("old", status=VERIFICATION_SUPERSEDED), _rec("new")]
    task = _gate_task({"illustration": {"asset_id": "old"}})
    gate = ReleaseGate(AuditRecorder(tmp_path / "review", timezone="Asia/Shanghai"),
                       timezone="Asia/Shanghai", task_queue=_Q(task), media_registry=_Reg(recs))
    dry = DryRunPublisher(gate=gate, task_queue=_Q(task))
    out = dry.publish("article", {"task_id": "t-d059"})
    assert getattr(out, "ok", None) is not True or out.status != "PUBLISHED"
    pub = ToutiaoPublisher.__new__(ToutiaoPublisher)
    pub.gate = gate
    pub.task_queue = _Q(task)
    with pytest.raises(PublishBlockedError) as ei:
        pub._enforce_release_gate("article", {"task_id": "t-d059"})
    assert sp.REFERENCE_PROBLEM_CODE in str(ei.value)
    ok_task = _gate_task({"illustration": {"asset_id": "new"}})
    res = ReleaseGate(None, timezone="Asia/Shanghai", task_queue=_Q(ok_task),
                      media_registry=_Reg(recs)).check_by_task_id("t-d059")
    assert "old" not in [a["asset_id"] for a in res.assets]
    import ttauto.publisher as pubmod
    assert "real_publish" not in vars(dry) or dry.real_publish is False
    assert getattr(pubmod, "REAL_PUBLISH", False) is False
