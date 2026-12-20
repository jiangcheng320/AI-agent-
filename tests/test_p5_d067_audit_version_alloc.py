"""D-067（负责人 12-04 16:20，方案 b）：公共写审核记录处（AuditRecorder.write）分配版本号 =
同一内容哈希已有最大版本 + 1；独占占号防并发/重复写撞号；绝不覆盖、不删除旧记录；
读不到旧版本 / 文件名解析不了 → 失败关闭（不写，编排器转 BLOCKED）。全部本地文件，无网络。
"""
from __future__ import annotations

import hashlib
import json
import threading
from pathlib import Path

import pytest

from content_quality.audit_recorder import AuditRecorder, AuditVersionError
from content_quality.models import ReviewRecord

H1 = "6dd1606d2aff31e9afca13f150c590f2ea3343abdaae1e306cb108bfa9269858"
H2 = "6a9e9a2e5c5e2b27deb30caacdfc02838ed6d5ba3d1ea49cee06ba4432435b79"
H3 = "6dd160ffffffffffffffffffffffffffffffffffffffffffffffffffffffffff"   # 与 H1 前 6 位相同
CID = "78a79d8d197f4894945d7a7ddf5fcb34"


def _rec(sha=H1, version=1, decision="PASS", rnd=0, t="2026-12-04T16:20:00+08:00"):
    return ReviewRecord(content_id=CID, content_type="article", version=version, content_sha256=sha,
                        review_time=t, final_decision=decision, completed=True, revision_round=rnd,
                        blocking_reasons=[] if decision == "PASS" else ["MEDIA_IMAGE_MISSING@assets: x"])


def _legacy(folder, name, sha, version, decision="REJECT"):
    """旧式（D-067 之前）记录：没有占号文件，直接按 round 推出的版本落盘。"""
    p = folder / name
    p.write_text(json.dumps({"content_id": CID, "content_sha256": sha, "version": version,
                             "final_decision": decision, "completed": True,
                             "blocking_reasons": [] if decision == "PASS" else ["X@y: z"]},
                            ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return p


def _sha(p):
    return hashlib.sha256(p.read_bytes()).hexdigest()


@pytest.fixture
def rec(tmp_path):
    r = AuditRecorder(tmp_path / "review")
    (r.root / CID).mkdir(parents=True, exist_ok=True)
    return r


def _folder(r):
    return r.root / CID


def _versions(r, sha=H1):
    return sorted(json.loads(p.read_text(encoding="utf-8"))["version"]
                  for p in _folder(r).glob("v*.json")
                  if json.loads(p.read_text(encoding="utf-8"))["content_sha256"] == sha)


# ---------------- 已有 v001/v002 → 任一路径写出 v003 ----------------
@pytest.mark.parametrize("requested,rnd", [(1, 0), (2, 1), (7, 6)], ids=["promote_round0", "revise_round1", "other"])
def test_existing_v1_v2_any_path_writes_v3(rec, requested, rnd):
    a = _legacy(_folder(rec), "v001-20261204T160000-6dd160.json", H1, 1)
    b = _legacy(_folder(rec), "v002-20261204T160100-6dd160.json", H1, 2)
    before = {a.name: _sha(a), b.name: _sha(b)}
    e = rec.write(_rec(version=requested, rnd=rnd))
    assert e.version == 3 and e.path.endswith(".json") and Path(e.path).name.startswith("v003-")
    data = json.loads(open(e.path, encoding="utf-8").read())
    assert data["version"] == 3 and data["_audit"]["requested_version"] == requested
    assert data["revision_round"] == rnd
    assert {a.name: _sha(a), b.name: _sha(b)} == before       # 旧记录字节不变
    assert rec.index_entries()[-1]["version"] == 3


def test_other_hash_versions_not_counted(rec):
    _legacy(_folder(rec), "v002-20261204T160000-6a9e9a.json", H2, 2)
    assert rec.write(_rec(sha=H1, version=5)).version == 1


def test_same_prefix_other_hash_not_counted(rec):
    _legacy(_folder(rec), "v004-20261204T160000-6dd160.json", H3, 4)
    assert rec.write(_rec(sha=H1)).version == 1
    assert rec.write(_rec(sha=H3)).version == 5


def test_legacy_name_without_hash_is_read(rec):
    _legacy(_folder(rec), "v001-test.json", H1, 1)
    _legacy(_folder(rec), "v003-20261204T160000-6dd160-1.json", H1, 3)   # 旧式去重后缀
    assert rec.write(_rec()).version == 4


# ---------------- 重复写 / 并发写不撞号、不覆盖 ----------------
def test_repeated_identical_writes_monotonic_no_suffix(rec):
    paths = [rec.write(_rec()).path for _ in range(5)]
    assert [json.loads(open(p, encoding="utf-8").read())["version"] for p in paths] == [1, 2, 3, 4, 5]
    assert len(set(paths)) == 5 and not any(p.endswith("-1.json") for p in paths)
    assert len(list(_folder(rec).glob(".v*.claim"))) == 5


def test_concurrent_threads_no_collision(rec):
    n, errs, out = 24, [], []
    barrier = threading.Barrier(n)

    def go(i):
        try:
            barrier.wait()
            out.append(rec.write(_rec(t=f"2026-12-04T16:20:{i:02d}+08:00")).version)
        except Exception as exc:  # noqa: BLE001
            errs.append(exc)
    ts = [threading.Thread(target=go, args=(i,)) for i in range(n)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert errs == []
    assert sorted(out) == list(range(1, n + 1))
    assert _versions(rec) == list(range(1, n + 1))


def test_stale_view_race_retries_not_overwrites(rec, monkeypatch):
    """模拟并发：别人已占 v001，本写入第一次读到的仍是旧视图 → O_EXCL 冲突 → 重取到 v002。"""
    first = rec.write(_rec())
    before = _sha(type(_folder(rec))(first.path))
    real = AuditRecorder._existing_versions
    calls = []

    def stale(self, folder, sha):
        calls.append(1)
        return [] if len(calls) == 1 else real(self, folder, sha)
    monkeypatch.setattr(AuditRecorder, "_existing_versions", stale)
    e = rec.write(_rec(decision="REJECT"))
    assert e.version == 2 and len(calls) == 2
    assert _sha(type(_folder(rec))(first.path)) == before


def test_claim_exhaustion_fails_closed(rec, monkeypatch):
    monkeypatch.setattr(AuditRecorder, "_existing_versions", lambda self, f, s: [])
    (_folder(rec) / f".v001-{H1}.claim").write_text("")
    n_before = len(list(_folder(rec).iterdir()))
    with pytest.raises(AuditVersionError, match="占号冲突"):
        rec.write(_rec())
    assert len(list(_folder(rec).iterdir())) == n_before and rec.index_entries() == []


# ---------------- 读不到旧版本 / 解析异常 → 失败关闭（不写） ----------------
@pytest.mark.parametrize("name,body", [
    ("vXYZ-bad.json", "{}"),
    ("v.json", "{}"),
    ("v001-20261204T160000-6dd160.json", "{not json"),
    ("v002-20261204T160000-6dd160.json", "[1, 2]"),
], ids=["bad_name", "no_version", "corrupt_json", "not_object"])
def test_unparsable_existing_fails_closed(rec, name, body):
    (_folder(rec) / name).write_text(body, encoding="utf-8")
    before = sorted(p.name for p in _folder(rec).iterdir())
    with pytest.raises(AuditVersionError):
        rec.write(_rec())
    assert sorted(p.name for p in _folder(rec).iterdir()) == before and rec.index_entries() == []


def test_dir_read_error_fails_closed(rec, monkeypatch):
    import pathlib

    def boom(self):
        raise PermissionError("denied")
    monkeypatch.setattr(pathlib.Path, "iterdir", boom)
    with pytest.raises(AuditVersionError, match="读取审核记录目录失败"):
        rec.write(_rec())


def test_bad_sha_fails_closed(rec):
    with pytest.raises(AuditVersionError):
        rec.write(_rec(sha="../../etc"))


def test_non_record_files_ignored(rec):
    (_folder(rec) / "notes.txt").write_text("x")
    (_folder(rec) / ".DS_Store").write_text("x")
    assert rec.write(_rec()).version == 1


def test_orchestrator_blocks_when_version_unreadable(recorder_cq):
    from test_content_quality import make_ctx, micro_draft
    from content_quality import ReviewOrchestrator
    from content_quality.config import ReviewConfig
    ctx = make_ctx(micro_draft())
    folder = recorder_cq.root / ctx.content_id
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "vBAD.json").write_text("{}")
    out = ReviewOrchestrator(config=ReviewConfig(), recorder=recorder_cq, timezone="Asia/Shanghai").review(ctx)
    assert out.releases is False and out.decision.decision == "BLOCKED"
    assert any("AUDIT_WRITE_FAILED" in r and "AuditVersionError" in r for r in out.record.blocking_reasons)


@pytest.fixture
def recorder_cq(tmp_path):
    return AuditRecorder(tmp_path / "cqreview")


def test_orchestrator_rereview_same_content_increments(recorder_cq):
    from test_content_quality import make_ctx, micro_draft
    from content_quality import ReviewOrchestrator
    from content_quality.config import ReviewConfig
    ctx = make_ctx(micro_draft())
    o = ReviewOrchestrator(config=ReviewConfig(), recorder=recorder_cq, timezone="Asia/Shanghai")
    a = o.review(ctx)
    b = o.review(ctx)
    names = sorted(p.name for p in (recorder_cq.root / ctx.content_id).glob("v*.json"))
    assert [n[:4] for n in names] == ["v001", "v002"]
    assert a.record.version == 1 and b.record.version == 2


# ---------------- revise → illustrate-promote：最新记录是 promote 的 PASS ----------------
def test_revise_then_promote_latest_is_promote_pass(rec):
    """78a79d8d 同构：revise 初审旧正文(H2, round0)、删句后复审新正文(H1, round1→原 v002 REJECT)，
    随后 illustrate-promote 复审新正文(H1, round0 PASS)。gate 取 latest_matching(H1) 必须是 PASS。"""
    rec.write(_rec(sha=H2, version=1, decision="REJECT", rnd=0))
    rv = rec.write(_rec(sha=H1, version=2, decision="REJECT", rnd=1))
    pr = rec.write(_rec(sha=H1, version=1, decision="PASS", rnd=0, t="2026-12-04T16:21:00+08:00"))
    assert pr.version > rv.version
    latest = rec.latest_matching(CID, H1)
    assert latest["final_decision"] == "PASS" and latest["version"] == pr.version


def test_revise_then_promote_with_legacy_v002_present(rec):
    """上一轮（D-066 验证）遗留的旧式 v002 REJECT 也会被计入：promote 写成 v003，gate 取到 PASS。"""
    _legacy(_folder(rec), "v001-20261204T162000-6a9e9a.json", H2, 1)
    _legacy(_folder(rec), "v002-20261204T162000-6dd160.json", H1, 2, "REJECT")
    pr = rec.write(_rec(sha=H1, version=1, decision="PASS"))
    assert pr.version == 3
    assert rec.latest_matching(CID, H1)["final_decision"] == "PASS"


def test_lexical_order_matches_numeric_up_to_999():
    names = [f"v{n:03d}-20261204T162000-6dd160.json" for n in range(1, 1000)]
    assert sorted(names) == names


def test_lexical_order_breaks_at_1000_documented_residual():
    """残留（不改 gate）：v1000 起字典序与数值不一致；记入 DECISIONS D-067。"""
    assert sorted(["v999-t-6dd160.json", "v1000-t-6dd160.json"])[-1] == "v999-t-6dd160.json"
