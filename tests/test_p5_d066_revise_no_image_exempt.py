"""D-066（负责人 12-04 16:10，方案 A）：任务没有任何已登记图片时，revise 复审只豁免
MEDIA_IMAGE_MISSING / MEDIA_REQUIRED_MISSING / LICENSE_NO_ASSET 三码；豁免成功只写回删句后正文、
停在 QUALITY_PASSED，绝不进 READY；有图时行为不变；判定不了按「有图」处理（不豁免）。全部 mock，无网络。
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

import ttauto.media.illustrate_promote as ip
import ttauto.writer.speculation_revise as sr
from content_quality.config import SCORE_LABELS, SCORE_WEIGHTS
from content_quality.models import CheckResult, Finding, QualityScore, ReviewDecision, ScoreItem
from ttauto.queue import QUALITY_PASSED, READY
from ttauto.writer.model_client import MockModelClient

from test_p5_d052_revise import FakeQueue, ReviewSpy, _task
from test_p5_d065_prompt_revise_requeue_cfg import QS, C3Spy, _body, _fq

THREE = ("MEDIA_IMAGE_MISSING", "MEDIA_REQUIRED_MISSING", "LICENSE_NO_ASSET")


def _bf(code, checker, loc="assets"):
    return Finding(code=code, message=code, severity="blocking", location=loc, checker=checker)


def _review(*, extra_blocking=(), media_codes=("MEDIA_IMAGE_MISSING", "MEDIA_REQUIRED_MISSING"),
            license_codes=("LICENSE_NO_ASSET",), completed=True, high_risk=False, base_scores=None,
            extra_checks=None):
    """真实 CheckResult/QualityScore/ReviewDecision 组成的复审结论（与编排器同结构）。"""
    checks = {
        "fact_checker": CheckResult(checker="fact_checker", status="PASS"),
        "policy_checker": CheckResult(checker="policy_checker", status="PASS", data={"high_risk": high_risk}),
        "media_checker": CheckResult(checker="media_checker", status="FAIL" if media_codes else "PASS",
                                     findings=[_bf(c, "media_checker") for c in media_codes]),
        "license_checker": CheckResult(checker="license_checker", status="FAIL" if license_codes else "PASS",
                                       findings=[_bf(c, "license_checker") for c in license_codes]),
    }
    for name, code in extra_blocking:
        checks.setdefault(name, CheckResult(checker=name, status="FAIL")).findings.append(_bf(code, name, "body#1"))
        checks[name].status = "FAIL"
    checks.update(extra_checks or {})
    scores = dict(base_scores or {k: w for k, w in SCORE_WEIGHTS.items()})
    scores["media"] = 0.0
    items = [ScoreItem(k, SCORE_LABELS[k], SCORE_WEIGHTS[k], scores[k], "b") for k in SCORE_WEIGHTS]
    blocking = [f for c in checks.values() for f in c.blocking_findings]
    codes = sorted({f.code for f in blocking})
    score = QualityScore(items=items, vetoed_by=list(codes))
    dec = ReviewDecision("REJECT", reasons=[f"{f.code}@{f.location}: {f.message}" for f in blocking],
                         blocking_codes=codes, revision_round=1)
    rec = SimpleNamespace(completed=completed,
                          blocking_reasons=[f"{f.code}@{f.location}: {f.message}" for f in blocking])
    return SimpleNamespace(releases=False, decision=dec, record=rec, checks=checks, score=score)


def _first():
    return SimpleNamespace(releases=False,
                           decision=SimpleNamespace(decision="REJECT", reasons=["x"]),
                           record=SimpleNamespace(blocking_reasons=["x"]),
                           checks={"fact_checker": SimpleNamespace(findings=[_fq(location="body#2")])})


class Reg:
    def __init__(self, records=(), exc=None):
        self.records, self.exc, self.keys = list(records), exc, []

    def list_by_trend(self, key):
        self.keys.append(key)
        if self.exc:
            raise self.exc
        return list(self.records)


def _run(monkeypatch, second, *, registry=None, pass_min=90, media_ok=True):
    media_calls = []
    monkeypatch.setattr(ip, "evaluate_media", lambda r, k, payload=None: media_calls.append(k) or {
        "media_ok": media_ok, "license_ok": True, "reasons": []})
    body = _body()
    task = _task(body=body)
    q = FakeQueue()
    client = MockModelClient([])
    review = ReviewSpy([_first(), second])
    c3 = C3Spy()
    out = sr.revise_task(task=task, queue=q, client=client, review_fn=review,
                         media_registry=registry if registry is not None else Reg(),
                         c3_fn=c3, no_image_pass_min=pass_min)
    assert client.calls == []
    assert all(u[1] != READY for u in q.updates) or out.get("promoted") is True
    return out, q, body, media_calls


def _keep(out, q):
    assert out["ok"] is False and out["status"] == QUALITY_PASSED and q.updates == []


# ---------------- 正例：无图、仅三码 → 写回正文、停在 QUALITY_PASSED ----------------
def test_no_image_three_codes_exempt_writes_body_stays_quality_passed(monkeypatch):
    out, q, body, media_calls = _run(monkeypatch, _review())
    assert out["ok"] is True and out["status"] == QUALITY_PASSED and out["promoted"] is False
    assert len(q.updates) == 1
    tid, status, payload = q.updates[0]
    assert status == QUALITY_PASSED and status != READY
    assert payload["content"]["body"] == body.replace(QS, "", 1)
    assert "ready_via" not in payload
    assert sorted(payload["revision"]["no_image_exempt_codes"]) == sorted(THREE)
    assert media_calls == []          # 豁免分支不走 evaluate_media，也不会进 READY


@pytest.mark.parametrize("subset", [("MEDIA_IMAGE_MISSING",), ("LICENSE_NO_ASSET",)])
def test_no_image_subset_of_three_exempt(monkeypatch, subset):
    m = tuple(c for c in subset if c.startswith("MEDIA"))
    lic = tuple(c for c in subset if c.startswith("LICENSE"))
    out, q, _, _ = _run(monkeypatch, _review(media_codes=m, license_codes=lic))
    assert out["ok"] is True and q.updates[0][1] == QUALITY_PASSED


def test_no_image_never_ready(monkeypatch):
    for second in (_review(), _review(media_codes=("MEDIA_IMAGE_MISSING",))):
        out, q, _, _ = _run(monkeypatch, second)
        assert out["status"] != READY and all(u[1] == QUALITY_PASSED for u in q.updates)


# ---------------- 无图时其它码仍拦 ----------------
@pytest.mark.parametrize("extra", [
    (("fact_checker", "FACT_FAKE_QUOTE"),),
    (("fact_checker", "FACT_SPECULATION_AS_FACT"),),
    (("media_checker", "MEDIA_VISION_REJECTED"),),
    (("license_checker", "LICENSE_AUTH_INVALID"),),
    (("policy_checker", "POLICY_BANNED"),),
], ids=["fake_quote", "speculation", "vision", "license_other", "policy"])
def test_no_image_other_codes_still_block(monkeypatch, extra):
    out, q, _, _ = _run(monkeypatch, _review(extra_blocking=extra))
    _keep(out, q)
    assert "其它否决码" in out["no_image_exempt_reason"]


def test_no_image_low_score_still_blocks(monkeypatch):
    base = {k: w for k, w in SCORE_WEIGHTS.items()}
    base["value"] = 0.0                           # 去掉三码后 85 < 90
    out, q, _, _ = _run(monkeypatch, _review(base_scores=base))
    _keep(out, q)
    assert "复判为" in out["no_image_exempt_reason"]


def test_no_image_high_risk_still_blocks(monkeypatch):
    out, q, _, _ = _run(monkeypatch, _review(high_risk=True))
    _keep(out, q)


def test_no_image_checker_error_still_blocks(monkeypatch):
    err = CheckResult(checker="originality_checker", status="ERROR", error="boom")
    out, q, _, _ = _run(monkeypatch, _review(extra_checks={"originality_checker": err}))
    _keep(out, q)


def test_no_image_major_finding_still_blocks(monkeypatch):
    maj = CheckResult(checker="title_checker", status="FAIL",
                      findings=[Finding(code="TITLE_MISMATCH", message="m", severity="major")])
    out, q, _, _ = _run(monkeypatch, _review(extra_checks={"title_checker": maj}))
    _keep(out, q)


def test_no_image_incomplete_review_blocks(monkeypatch):
    out, q, _, _ = _run(monkeypatch, _review(completed=False))
    _keep(out, q)


def test_no_pass_min_no_exempt(monkeypatch):
    out, q, _, _ = _run(monkeypatch, _review(), pass_min=None)
    _keep(out, q)


def test_pass_min_higher_still_applies(monkeypatch):
    base = {k: w for k, w in SCORE_WEIGHTS.items()}
    base["genre"] = 0.0                           # 去掉三码后 95
    out, q, _, _ = _run(monkeypatch, _review(base_scores=base), pass_min=96)
    _keep(out, q)


# ---------------- 有图时三码仍拦（行为不变） ----------------
@pytest.mark.parametrize("status", ["VERIFIED", "superseded", "REJECTED", "unknown"])
def test_has_image_three_codes_still_block(monkeypatch, status):
    reg = Reg([SimpleNamespace(kind="image", status=status)])
    out, q, _, _ = _run(monkeypatch, _review(), registry=reg)
    _keep(out, q)
    assert "已有登记图片" in out["no_image_exempt_reason"]


def test_video_only_counts_as_no_image(monkeypatch):
    out, q, _, _ = _run(monkeypatch, _review(), registry=Reg([SimpleNamespace(kind="video")]))
    assert out["ok"] is True and q.updates[0][1] == QUALITY_PASSED


# ---------------- 判定异常 / 判定不了 → 按有图处理，不豁免 ----------------
@pytest.mark.parametrize("registry", [
    Reg(exc=RuntimeError("db locked")),
    object(),                                     # 没有 list_by_trend
    Reg([SimpleNamespace(status="VERIFIED")]),    # 记录缺 kind
    Reg([SimpleNamespace(kind="")]),
    Reg([SimpleNamespace(kind=None)]),
], ids=["raises", "no_method", "no_kind", "empty_kind", "none_kind"])
def test_registry_undeterminable_no_exempt(monkeypatch, registry):
    out, q, _, _ = _run(monkeypatch, _review(), registry=registry)
    _keep(out, q)


def test_registry_none_no_exempt(monkeypatch):
    assert sr.task_has_registered_image(None, _task()) is True


def test_empty_key_no_exempt():
    t = SimpleNamespace(trend_id="", task_id="")
    assert sr.task_has_registered_image(Reg(), t) is True


def test_registry_uses_media_key():
    reg = Reg()
    t = _task(trend_id="trend-1")
    assert sr.task_has_registered_image(reg, t) is False and reg.keys == ["trend-1"]


def test_exempt_check_rejects_non_reject_decision():
    r = _review()
    r.decision = ReviewDecision("BLOCKED", reasons=["x"], blocking_codes=["MEDIA_IMAGE_MISSING"])
    ok, why = sr.no_image_exempt_check(r, pass_min=90)
    assert ok is False and "BLOCKED" in why


def test_exempt_check_rejects_stub_types():
    r = _review()
    r.score = SimpleNamespace(items=[], vetoed_by=[])
    assert sr.no_image_exempt_check(r, pass_min=90)[0] is False


def test_exempt_check_does_not_mutate_review():
    r = _review()
    before = ([i.score for i in r.score.items], list(r.score.vetoed_by),
              {k: len(c.findings) for k, c in r.checks.items()})
    assert sr.no_image_exempt_check(r, pass_min=90)[0] is True
    after = ([i.score for i in r.score.items], list(r.score.vetoed_by),
             {k: len(c.findings) for k, c in r.checks.items()})
    assert before == after


def test_second_review_pass_with_image_still_ready(monkeypatch):
    """有图且复审放行：行为不变，仍走 evaluate_media 后进 READY。"""
    ok = SimpleNamespace(releases=True, decision=SimpleNamespace(decision="PASS", reasons=[]),
                         record=SimpleNamespace(blocking_reasons=[]), checks={})
    out, q, _, media_calls = _run(monkeypatch, ok, registry=Reg([SimpleNamespace(kind="image")]))
    assert out["ok"] is True and out["status"] == READY and q.updates[0][1] == READY and media_calls


def test_cli_passes_no_image_pass_min(monkeypatch, tmp_path, capsys):
    import content_quality
    import ttauto.cli as cli
    import ttauto.paths as paths
    import ttauto.writer.model_client as mcmod

    task = _task()
    q = FakeQueue()
    q.get_task = lambda tid: task
    q.init_db = lambda: None
    q.close = lambda: None
    seen = {}

    def fake_revise(**kw):
        seen.update(kw)
        return {"task_id": task.task_id, "ok": False, "status": QUALITY_PASSED, "reason": "x"}

    cfg = SimpleNamespace(app=SimpleNamespace(log_level="INFO", timezone="Asia/Shanghai", mode="dry_run"),
                          quality=None, collector=SimpleNamespace(sources=[]))
    monkeypatch.setattr(sr, "revise_task", fake_revise)
    monkeypatch.setattr(cli, "load_config", lambda *_a, **_k: cfg)
    monkeypatch.setattr(cli, "_assert_queue_write_allowed", lambda c, what="": None)
    monkeypatch.setattr(cli, "setup_logging", lambda *a, **k: None)
    monkeypatch.setattr(cli, "_build_queue", lambda c: q)
    monkeypatch.setattr(cli, "_build_media_service", lambda c: (
        SimpleNamespace(list_by_trend=lambda k: [], close=lambda: None), None))
    monkeypatch.setattr(cli, "_cq_review_topic", lambda t, a=None: {"title": "t"})
    monkeypatch.setattr(cli, "adapter_key_by_name", lambda c: {})
    monkeypatch.setattr(content_quality, "ReviewOrchestrator",
                        lambda **kw: SimpleNamespace(config=SimpleNamespace(score_pass_min=95)))
    monkeypatch.setattr(content_quality, "AuditRecorder", lambda *a, **k: SimpleNamespace())
    monkeypatch.setattr(paths, "resolve_project_path", lambda p: tmp_path / "review")
    monkeypatch.setattr(mcmod, "build_model_client", lambda c: MockModelClient([]))
    cli.cmd_revise(SimpleNamespace(config=None, task_ids=[task.task_id], json=True))
    capsys.readouterr()
    assert seen["no_image_pass_min"] == 95


# ---------------- 登记库真实记录用 media_type（MediaAssetRecord）；kind 仅作后备 ----------------
@pytest.mark.parametrize("status", ["VERIFIED", "superseded"])
def test_has_image_media_type_field_blocks(monkeypatch, status):
    reg = Reg([SimpleNamespace(media_type="image", verification_status=status)])
    out, q, _, _ = _run(monkeypatch, _review(), registry=reg)
    _keep(out, q)
    assert "已有登记图片" in out["no_image_exempt_reason"]


def test_media_type_video_only_counts_as_no_image(monkeypatch):
    out, q, _, _ = _run(monkeypatch, _review(), registry=Reg([SimpleNamespace(media_type="video")]))
    assert out["ok"] is True and q.updates[0][1] == QUALITY_PASSED


def test_media_type_image_case_insensitive():
    assert sr.task_has_registered_image(Reg([SimpleNamespace(media_type=" IMAGE ")]), _task()) is True


def test_real_media_asset_record_has_media_type():
    from dataclasses import fields

    from ttauto.media.registry import MediaAssetRecord
    assert "media_type" in {f.name for f in fields(MediaAssetRecord)}
