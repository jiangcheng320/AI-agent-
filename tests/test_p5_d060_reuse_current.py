"""D-060 第 1、2 项（负责人 01:50 授权）。

① ``illustrate-promote --reuse-current``：不出图；稿件当前引用的每张素材达 D-059「已通过」，C3 通过，
   复审 PASS 且放行、所审内容哈希等于库中正文、本轮视觉 VISION_OK、显式 AI 标识、字数下限、
   evaluate_media 通过，才 QUALITY_PASSED→READY。任一不满足保持原状态、不写库、给原因码。
② revise 晋级时向 evaluate_media 传稿件 payload。
全部离线：库、素材、审核目录都在 tmp_path；图像生成用计数替身。
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

import ttauto.media.illustrate_promote as ip
from content_quality.models import compute_content_hash, draft_from_dict
from ttauto import cli
from ttauto.media.ai_illustration import IllustrationService
from ttauto.media.illustrate_promote import REUSE_CODES, promote_reuse_current
from ttauto.queue import TaskQueue
from ttauto.queue.status import QUALITY_PASSED, READY
from ttauto.writer import ARTICLE, ContentDraft

from test_p5_d059_supersede import _Gen, _cfg, _service

BODY = ("雪场今日开放，游客在工作人员引导下有序滑行。" * 16) + "\n\n本文由AI生成。"


def _draft(body=BODY):
    return ContentDraft(ARTICLE, title="雪道滑行示意与安全提示", body=body)


def _world(tmp_path, *, n_old=1, body=BODY, supersede_old=False):
    db = tmp_path / "w.db"
    q = TaskQueue(db, timezone="Asia/Shanghai")
    q.init_db()
    task, _ = q.create_task(task_type="hotspot", dedup_key="k-d060", title="滑雪赛事",
                            content_type="article", payload={}, status=QUALITY_PASSED)
    tid = task.task_id
    reg, svc = _service(db, tmp_path)
    gen = _Gen()
    ill = IllustrationService(gen)
    draft = _draft(body)
    olds = []
    for _ in range(n_old):
        out = ill.ensure_for_topic(svc, {"title": "滑雪赛事"}, draft=draft, bind_id=tid)
        assert out.ok, out.reason
        olds.append(out.asset_id)
    out = ill.ensure_for_topic(svc, {"title": "滑雪赛事"}, draft=draft, bind_id=tid)
    assert out.ok, out.reason
    new = out.asset_id
    q.update_status(tid, QUALITY_PASSED, payload={"content": draft.to_dict()})
    if supersede_old and olds:
        rec = _vision(reg, draft, [(new, True)])
        reg.supersede_assets(olds, by=new, reason="test", **_sup_kwargs(rec))
    gen_calls = gen.calls
    return SimpleNamespace(db=db, q=q, reg=reg, svc=svc, tid=tid, olds=olds, new=new, draft=draft,
                           gen=gen, gen_calls=gen_calls)


def _sup_kwargs(rec):
    # D-060 第 4 项起 supersede_assets 须给出新图的审核记录；本文件在第 4 项之前提交时该参数不存在
    import inspect
    from ttauto.media.registry import MediaRegistry
    return {"by_review_record": rec} if "by_review_record" in inspect.signature(
        MediaRegistry.supersede_assets).parameters else {}


def _vision(reg, draft, pairs, *, sha_override=None):
    results = []
    for aid, ok in pairs:
        a = reg.get(aid)
        results.append({"asset_id": aid, "ok": ok, "code": "VISION_OK" if ok else "VISION_OFF_TOPIC",
                        "file_sha256": sha_override or a.sha256})
    return {"content_sha256": compute_content_hash(draft),
            "media_results": {"vision": {"configured": True, "results": results}}}


class _Review:
    def __init__(self, w, *, decision="PASS", releases=True, vision=None, draft=None, raise_exc=None):
        self.w, self.decision, self.releases = w, decision, releases
        self.vision, self.draft, self.raise_exc = vision, draft, raise_exc
        self.calls = 0

    def __call__(self, *, task_id, draft, topic, task):
        self.calls += 1
        if self.raise_exc:
            raise self.raise_exc
        rec = self.vision if self.vision is not None else _vision(self.w.reg, draft, [(self.w.new, True)])
        return SimpleNamespace(
            decision=SimpleNamespace(decision=self.decision, reasons=[]), releases=self.releases,
            draft=self.draft if self.draft is not None else draft,
            record=SimpleNamespace(media_results=rec["media_results"], blocking_reasons=["x"]))


def _state(db):
    c = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        t = c.execute("SELECT status, payload_json, updated_at FROM tasks").fetchall()
        m = c.execute("SELECT asset_id, verification_status, verification_notes, updated_at, payload_json "
                      "FROM media_assets ORDER BY asset_id").fetchall()
    finally:
        c.close()
    return hashlib.sha256(json.dumps([t, m], ensure_ascii=False).encode()).hexdigest()


def _run(w, review=None, validate=lambda **k: [], task=None):
    return promote_reuse_current(task=task or w.q.get_task(w.tid), queue=w.q, media_service=w.svc,
                                 review_fn=review if review is not None else _Review(w),
                                 topic={"title": "滑雪赛事"}, validate_fn=validate)


# ------------------------------------------------------------------ 正例
@pytest.mark.parametrize("n_old,supersede_old", [(0, False), (1, True), (2, True)])
def test_reuse_current_promotes_without_image_generation(tmp_path, n_old, supersede_old):
    w = _world(tmp_path, n_old=n_old, supersede_old=supersede_old)
    sha = compute_content_hash(w.draft)
    res = _run(w)
    assert res["ok"] is True and res["promoted"] is True and res["reason_code"] == "REUSE_PROMOTED"
    assert res["image_generation_calls"] == 0 and w.gen.calls == w.gen_calls
    t = w.q.get_task(w.tid)
    assert t.status == READY
    assert compute_content_hash(draft_from_dict(t.payload["content"])) == sha          # 正文未改
    assert t.payload["ready_via"] == "illustrate_promote_reuse"
    assert t.payload["reuse_current"] == {"asset_ids": [w.new], "content_sha256": sha}


def test_reuse_current_unreferenced_old_still_checked_by_evaluate_media(tmp_path):
    # 旧图未被替换：仍参与 evaluate_media（与闸门同口径），旧图授权合格时可晋级
    w = _world(tmp_path, n_old=1, supersede_old=False)
    res = _run(w)
    assert res["ok"] is True and res["media"]["asset_count"] == 2


# ------------------------------------------------------------------ 反例：一律保持原状态、不写库
def _assert_kept(w, res, code, before):
    assert res["ok"] is False and res["promoted"] is False and res["reason_code"] == code
    assert res["reason"].endswith("保持原状态") and res["image_generation_calls"] == 0
    assert w.q.get_task(w.tid).status == QUALITY_PASSED and _state(w.db) == before
    assert w.gen.calls == w.gen_calls


def test_not_quality_passed(tmp_path):
    w = _world(tmp_path)
    t = w.q.get_task(w.tid)
    res = _run(w, task=SimpleNamespace(**{**t.__dict__, "status": READY}) if hasattr(t, "__dict__")
               else t)
    assert res["reason_code"] == "REUSE_NOT_QUALITY_PASSED" and res["ok"] is False


def test_no_content(tmp_path):
    w = _world(tmp_path)
    before = _state(w.db)
    t = SimpleNamespace(task_id=w.tid, status=QUALITY_PASSED, payload={}, trend_id="", content_type="article")
    _assert_kept(w, _run(w, task=t), "REUSE_NO_CONTENT", before)


def test_no_reference(tmp_path):
    w = _world(tmp_path)
    before = _state(w.db)
    t = w.q.get_task(w.tid)
    p = json.loads(json.dumps(t.payload))
    p["content"].setdefault("extra", {}).pop("ai_illustration_asset_id", None)
    _assert_kept(w, _run(w, task=SimpleNamespace(task_id=w.tid, status=QUALITY_PASSED, payload=p,
                                                trend_id="", content_type="article")),
                 "REUSE_NO_REFERENCE", before)


@pytest.mark.parametrize("variant", ["missing", "superseded", "hash", "license_expired", "not_candidate"])
def test_referenced_asset_not_passed(tmp_path, variant):
    w = _world(tmp_path, n_old=1)
    t = w.q.get_task(w.tid)
    p = json.loads(json.dumps(t.payload))
    if variant == "missing":
        p["content"]["extra"]["ai_illustration_asset_id"] = "f" * 32
    elif variant == "superseded":
        # 让新图引用旧图：旧图被新图替换后再引用旧图
        w.reg.supersede_assets(w.olds, by=w.new, reason="t", **_sup_kwargs(_vision(w.reg, w.draft, [(w.new, True)])))
        p["content"]["extra"]["ai_illustration_asset_id"] = w.olds[0]
    elif variant == "hash":
        Path(w.reg.get(w.new).local_path).write_bytes(b"tampered")
    else:
        c = sqlite3.connect(str(w.db))
        if variant == "license_expired":
            c.execute("UPDATE media_assets SET license_valid_until='2020-01-01' WHERE asset_id=?", (w.new,))
        else:
            c.execute("UPDATE media_assets SET verification_status='DISQUALIFIED' WHERE asset_id=?", (w.new,))
        c.commit(); c.close()
    before = _state(w.db)
    task = SimpleNamespace(task_id=w.tid, status=QUALITY_PASSED, payload=p, trend_id="", content_type="article")
    rev = _Review(w)
    _assert_kept(w, _run(w, review=rev, task=task), "REUSE_ASSET_NOT_PASSED", before)
    assert rev.calls == 0


@pytest.mark.parametrize("validate,code", [
    (lambda **k: ["FACT_X: 不通过"], "REUSE_C3_FAILED"),
    (lambda **k: (_ for _ in ()).throw(RuntimeError("boom")), "REUSE_C3_FAILED"),
    (None, "REUSE_C3_FAILED"),
])
def test_c3_failures(tmp_path, validate, code):
    w = _world(tmp_path)
    before = _state(w.db)
    rev = _Review(w)
    _assert_kept(w, _run(w, review=rev, validate=validate), code, before)
    assert rev.calls == 0


def test_review_unavailable(tmp_path):
    w = _world(tmp_path)
    before = _state(w.db)
    res = promote_reuse_current(task=w.q.get_task(w.tid), queue=w.q, media_service=w.svc, review_fn=None,
                                topic={}, validate_fn=lambda **k: [])
    _assert_kept(w, res, "REUSE_REVIEW_UNAVAILABLE", before)


@pytest.mark.parametrize("kw,code", [
    ({"raise_exc": RuntimeError("x")}, "REUSE_REVIEW_ERROR"),
    ({"decision": "REJECT", "releases": False}, "REUSE_REVIEW_NOT_PASS"),
    ({"decision": "FAIL_CLOSED", "releases": False}, "REUSE_REVIEW_NOT_PASS"),
    ({"decision": "PASS", "releases": False}, "REUSE_REVIEW_NOT_PASS"),
    ({"decision": "", "releases": True}, "REUSE_REVIEW_NOT_PASS"),
])
def test_review_not_pass(tmp_path, kw, code):
    w = _world(tmp_path)
    before = _state(w.db)
    _assert_kept(w, _run(w, review=_Review(w, **kw)), code, before)


def test_reviewed_content_differs(tmp_path):
    w = _world(tmp_path)
    before = _state(w.db)
    other = _draft(BODY.replace("有序", "依次"))
    _assert_kept(w, _run(w, review=_Review(w, draft=other)), "REUSE_CONTENT_CHANGED", before)


@pytest.mark.parametrize("variant", ["missing", "off_topic", "sha_mismatch"])
def test_vision_not_ok(tmp_path, variant):
    w = _world(tmp_path)
    before = _state(w.db)
    if variant == "missing":
        rec = {"media_results": {"vision": {"results": []}}}
    elif variant == "off_topic":
        rec = _vision(w.reg, w.draft, [(w.new, False)])
    else:
        rec = _vision(w.reg, w.draft, [(w.new, True)], sha_override="0" * 64)
    _assert_kept(w, _run(w, review=_Review(w, vision=rec)), "REUSE_VISION_NOT_OK", before)


def test_ai_label_missing(tmp_path):
    w = _world(tmp_path, body=BODY.replace("\n\n本文由AI生成。", ""))
    before = _state(w.db)
    _assert_kept(w, _run(w), "REUSE_AI_LABEL_FAILED", before)


def test_body_too_short(tmp_path):
    w = _world(tmp_path, body="雪场今日开放。\n\n本文由AI生成。")
    before = _state(w.db)
    _assert_kept(w, _run(w), "REUSE_BODY_TOO_SHORT", before)


def test_evaluate_media_not_ok(tmp_path, monkeypatch):
    w = _world(tmp_path)
    before = _state(w.db)
    monkeypatch.setattr(ip, "evaluate_media", lambda r, k, payload=None: {
        "media_ok": False, "license_ok": True, "reasons": ["x"]})
    _assert_kept(w, _run(w), "REUSE_MEDIA_NOT_OK", before)


@pytest.mark.parametrize("change", ["status", "content", "refs", "gone"])
def test_content_or_state_changed_before_write(tmp_path, monkeypatch, change):
    w = _world(tmp_path)
    task = w.q.get_task(w.tid)
    real_get = w.q.get_task

    def fake_get(tid):
        t = real_get(tid)
        if change == "gone":
            return None
        p = json.loads(json.dumps(t.payload))
        st = t.status
        if change == "status":
            st = READY
        elif change == "content":
            p["content"]["body"] = p["content"]["body"].replace("有序", "依次")
        else:
            p["asset_ids"] = ["e" * 32]
        return SimpleNamespace(task_id=t.task_id, status=st, payload=p)
    before = _state(w.db)
    monkeypatch.setattr(w.q, "get_task", fake_get)
    res = _run(w, task=task)
    monkeypatch.undo()
    _assert_kept(w, res, "REUSE_CONTENT_CHANGED", before)


def test_write_failure(tmp_path, monkeypatch):
    w = _world(tmp_path)
    before = _state(w.db)

    def boom(*a, **k):
        raise RuntimeError("disk")
    monkeypatch.setattr(w.q, "update_status", boom)
    res = _run(w)
    monkeypatch.undo()
    _assert_kept(w, res, "REUSE_WRITE_FAILED", before)


def test_reason_codes_are_closed_set():
    assert len(REUSE_CODES) == len(set(REUSE_CODES)) == 16 and "REUSE_PROMOTED" in REUSE_CODES


# ------------------------------------------------------------------ CLI
def test_cli_reuse_current_never_builds_image_backend_and_fails_closed(tmp_path, monkeypatch,
                                                                                     capsys):
    w = _world(tmp_path)
    w.reg.close(); w.q.close()
    before = _state(w.db)
    import ttauto.media.ark_image_generator as ag

    class NoGen:
        def __init__(self, *a, **k):
            raise AssertionError("--reuse-current 不得构造图像生成后端")
    monkeypatch.setattr(ag, "ArkImageGenerator", NoGen)
    for k in ("TTAUTO_VISION_MODEL", "TTAUTO_IMAGE_API_KEY", "TTAUTO_LLM_API_KEY"):
        monkeypatch.delenv(k, raising=False)
    cfg = _real_cfg(tmp_path, w.db)
    monkeypatch.setattr(cli, "load_config", lambda *_a, **_k: cfg)
    rc = cli.main(["illustrate-promote", w.tid, "--reuse-current", "--json"])
    out = capsys.readouterr().out
    assert rc != 0
    data = json.loads(out)
    item = (data.get("results") or data.get("reports") or [data])[0] if isinstance(data, dict) else data[0]
    assert item["promoted"] is False and item["image_generation_calls"] == 0
    assert item["reason_code"] in REUSE_CODES and item["reason_code"] != "REUSE_PROMOTED"
    assert _state(w.db) == before


def _real_cfg(tmp_path, db):
    """临时 yaml（库、素材目录、审核目录都在 tmp_path），不读仓库 config.yaml、不走 .env。"""
    from ttauto.config import load_config
    text = f"""
app:
  mode: dry_run
  timezone: Asia/Shanghai
  log_level: WARNING
database:
  path: "{Path(db).as_posix()}"
  busy_timeout_ms: 3000
  journal_mode: WAL
queue:
  max_attempts: 3
media:
  dir: "{(tmp_path / 'media').as_posix()}"
  download_enabled: false
  default_license: unknown
quality:
  audit_dir: "{(tmp_path / 'review').as_posix()}"
publisher:
  enabled: false
"""
    path = tmp_path / "cfg_d060.yaml"
    path.write_text(text, encoding="utf-8")
    return load_config(path, use_env=False)


def test_cli_parser_has_reuse_current_flag():
    ns = cli.build_parser().parse_args(["illustrate-promote", "abc", "--reuse-current"])
    assert ns.reuse_current is True and ns.func is cli.cmd_illustrate_promote
    assert cli.build_parser().parse_args(["illustrate-promote", "abc"]).reuse_current is False


# ------------------------------------------------------------------ ② revise 传 payload
def test_revise_passes_task_payload_to_evaluate_media(monkeypatch):
    import ttauto.writer.speculation_revise as sr_mod
    from test_p5_d052_revise import FakeQueue, ReviewSpy, _finding, _outcome, _task
    from ttauto.writer.model_client import MockModelClient
    seen = []

    def capture(registry, key, payload=None):
        seen.append((key, payload))
        return {"media_ok": True, "license_ok": True, "reasons": []}
    monkeypatch.setattr(ip, "evaluate_media", capture)
    task = _task(trend_id="tr-9")
    task.payload["asset_ids"] = ["abc"]
    sr_mod.revise_task(task=task, queue=FakeQueue(), client=MockModelClient([]),
                       review_fn=ReviewSpy([_outcome(releases=False, findings=[_finding()]),
                                            _outcome(releases=True)]),
                       media_registry=object())
    assert len(seen) == 1 and seen[0][0] == "tr-9"
    assert seen[0][1] == task.payload and seen[0][1] is not task.payload     # 传副本，不改原 payload


def test_evaluate_media_with_payload_skips_superseded_without_payload_fails(tmp_path):
    # ② 的实际效果：同键下已有 superseded 旧图时，不传 payload 失败关闭，传当前 payload 按引用放行
    w = _world(tmp_path, n_old=1, supersede_old=True)
    t = w.q.get_task(w.tid)
    without = ip.evaluate_media(w.reg, w.tid)
    with_p = ip.evaluate_media(w.reg, w.tid, payload=t.payload)
    assert not (without["media_ok"] and without["license_ok"])
    assert with_p["media_ok"] and with_p["license_ok"]
