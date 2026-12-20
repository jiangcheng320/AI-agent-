"""V4.2-A：五条**真实**官方通报在指纹换版后的回归（只读归档 + 临时副本）。

## 这份脚本要证明的两件事

1. **旧指纹不会自动获得新资格**：R03 归档里的 5 条真实通报使用的是 V4.1.4 的
   ``n1`` 指纹（不含正文摘录）。修复后直接用它们跑，必须**全部被拒绝**，
   并给出可执行的处置原因（"版本过期，须迁移/重新采集"）。
2. **迁移之后仍然能正常通过**：执行 ``apply_notice_migration`` 后重新核实，
   5/5 必须是 ``VERIFIED`` + ``PASS`` + 最终闸门放行。

第 1 条防"修过头变误杀"，第 2 条防"迁移变成永久拒绝"。两条同时成立才算修好。

## 数据边界

* 语料：``reports/r03_evidence/r03-test-archive.db``（R03 归档的**只读副本**），
  先校验 SHA-256，再复制到 ``reports/v420a_work/`` 操作，归档本身零改动。
* 生产库 ``data/tasks.db`` 只读，前后各取 SHA-256 与行数快照，必须完全一致。
* 所有写入都在带测试标记的临时副本上（``db_guard.mark_as_test``）。

用法：``python scripts/_v420a_real_regression.py`` → ``reports/_v420a_real.json``
"""
from __future__ import annotations

import hashlib
import json
import shutil
import sys
from pathlib import Path
from typing import Any, Dict, List

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from content_quality import evidence_linkage as el          # noqa: E402
from content_quality import official_trust as trust        # noqa: E402
from content_quality import public_event_checker as pec    # noqa: E402
from ttauto import db_guard                                # noqa: E402
from ttauto.queue import evidence as ev                    # noqa: E402
from ttauto.queue import status as st                      # noqa: E402
from ttauto.queue import topic_review                      # noqa: E402
from ttauto.queue.store import TaskQueue                   # noqa: E402

REPORTS = ROOT / "reports"
ARCHIVE = REPORTS / "r03_evidence" / "r03-test-archive.db"
ARCHIVE_SHA = "6710ccfe354d1ee552c9e76170d35d4d9b0236a21a6e5689bbec05dd27edfb56"
WORK_DIR = REPORTS / "v420a_work"
WORK_DB = WORK_DIR / "v420a-real.db"
PROD_DB = ROOT / "data" / "tasks.db"
PROD_SHA = "6476ea1de61d800dd373c5424ed50d3a92e3b97b6f7443f11fe03d05fd91c3ac"


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _snapshot(path: Path) -> Dict[str, Any]:
    info: Dict[str, Any] = {"path": str(path), "file_sha256": _sha256(path),
                            "size": path.stat().st_size, "tables": {}}
    conn = db_guard.open_readonly(path)
    try:
        names = [r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
        for name in names:
            rows = conn.execute(f"SELECT COUNT(*) FROM {name}").fetchone()[0]
            cols = [r[1] for r in conn.execute(f"PRAGMA table_info({name})")]
            info["tables"][name] = {"rows": int(rows), "columns": cols}
    finally:
        conn.close()
    return info


def _init_full_schema(q: TaskQueue, db: Path) -> List[str]:
    q.init_db()
    for factory in (
        lambda: __import__("ttauto.media.registry", fromlist=["MediaRegistry"])
        .MediaRegistry(db).init_db(),
        lambda: __import__("ttauto.scheduler.runtime", fromlist=["SchedulerState"])
        .SchedulerState(q).init_db(),
        lambda: __import__("ttauto.publisher.gate", fromlist=["PublishQuotaGate"])
        .PublishQuotaGate(q).init_db(),
    ):
        try:
            factory()
        except Exception:                    # pragma: no cover - 临时副本尽力补齐
            pass
    return [r[0] for r in q.conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]


def _analyse(q: TaskQueue, task: Any) -> Dict[str, Any]:
    """从零重算一条任务：识别 → 核验 → 审核 → 最终闸门。"""
    title = str(task.title or "")
    tid = task.task_id
    with q._tx():                            # noqa: SLF001 - 临时副本，清历史结论
        q.conn.execute("DELETE FROM topic_reviews WHERE task_id = ?", (tid,))
        q.conn.execute("DELETE FROM official_evidence WHERE task_id = ?", (tid,))

    assess = pec.assess_public_event(title)
    verdict = ev.verify(q, title, task_id=tid, content_type="topic", record=False)
    record = topic_review.ensure(q, task)
    stored = topic_review.get(q, tid)
    gate_ok, gate_why = topic_review.validate_evidence(q, stored, task)
    try:
        topic_review.require_pass(q, task)
        require_ok, require_why = True, ""
    except topic_review.TopicReviewBlocked as exc:
        require_ok, require_why = False, str(exc)
    return {
        "task_id": tid,
        "title": title,
        "event_state": assess.event_state,
        "requires_evidence": assess.requires_evidence,
        "evidence_result": verdict.get("result"),
        "evidence_rejected": verdict.get("rejected"),
        "review_status": (record or {}).get("status"),
        "evidence_verified": (record or {}).get("evidence_verified"),
        "gate": {"ok": gate_ok, "reason": gate_why},
        "require_pass": {"ok": require_ok, "reason": require_why},
        "pass": bool(require_ok and (record or {}).get("status") == "PASS"),
    }


def main() -> int:
    WORK_DIR.mkdir(parents=True, exist_ok=True)
    out: Dict[str, Any] = {"tag": "v420a-real-regression", "steps": {}}

    # ---- 0) 归档语料只读校验 ----
    if not ARCHIVE.exists():
        print(f"[FAIL] 归档语料不存在：{ARCHIVE}")
        return 2
    sha = _sha256(ARCHIVE)
    out["steps"]["archive"] = {"path": str(ARCHIVE), "sha256": sha,
                               "expected": ARCHIVE_SHA, "unchanged": sha == ARCHIVE_SHA}
    print(f"归档语料 SHA256 = {sha}（{'一致' if sha == ARCHIVE_SHA else '不一致'}）")

    prod_before = _snapshot(PROD_DB)
    out["steps"]["production_before"] = prod_before
    print(f"生产库 SHA256 = {prod_before['file_sha256']} "
          f"（{'与基线一致' if prod_before['file_sha256'] == PROD_SHA else '不一致'}）")

    # ---- 1) 复制到临时副本 ----
    if WORK_DB.exists():
        WORK_DB.unlink()
    shutil.copy2(ARCHIVE, WORK_DB)
    marker = db_guard.mark_as_test(WORK_DB)
    q = TaskQueue(WORK_DB)
    if q.read_only:
        print("[FAIL] 临时副本被判定为只读")
        return 2
    tables = _init_full_schema(q, WORK_DB)
    out["steps"]["workspace"] = {"db": str(WORK_DB),
                                 "role": db_guard.role_of(WORK_DB),
                                 "marker": str(marker), "tables": tables}

    # ---- 2) 迁移前：旧指纹必须被拒绝 ----
    notices = q.list_official_notices(limit=50)
    pre = []
    for n in notices:
        ok, why = trust.validate_notice(n)
        pre.append({"event_id": n["event_id"], "title": n["title"][:44],
                    "fingerprint_version": el.fingerprint_version(n["fingerprint"]),
                    "structure_ok": ok, "structure_reason": why})
    out["steps"]["before_migration_notices"] = pre
    print("\n=== 迁移前：5 条真实通报的指纹代际 ===")
    for p in pre:
        print(f"  v={p['fingerprint_version']:<3} 结构校验={p['structure_ok']} "
              f"{p['structure_reason'][:40]:<42} {p['title'][:30]}")

    rows_before: List[Dict[str, Any]] = []
    print("\n=== 迁移前：直接跑（应全部被拒绝）===")
    for task in q.list_tasks(status=st.COLLECTED, limit=50,
                             order="created_at ASC, rowid ASC"):
        res = _analyse(q, task)
        rows_before.append(res)
        print(f"  {'BLOCK' if not res['pass'] else 'ALLOW'} "
              f"evidence={res['evidence_result']:<14} "
              f"review={res['review_status']:<5} | {res['title'][:34]}")
    out["steps"]["before_migration_runs"] = rows_before
    all_blocked = all(not r["pass"] for r in rows_before)

    # ---- 3) 迁移计划 + 执行 ----
    plan = ev.plan_notice_migration(q)
    out["steps"]["migration_plan"] = plan
    print(f"\n=== 迁移计划：{plan['notices_stale']}/{plan['notices_total']} 条旧指纹，"
          f"涉及 {len(plan['evidence_to_invalidate'])} 条证据 ===")
    applied = ev.apply_notice_migration(q)
    out["steps"]["migration_applied"] = {
        "notices_rewritten": applied["notices_rewritten"],
        "evidence_marked_stale": applied["evidence_marked_stale"],
    }
    print(f"迁移完成：通报重写 {applied['notices_rewritten']} 条，"
          f"证据标记作废 {applied['evidence_marked_stale']} 条")

    # ---- 4) 迁移后：重新核实必须通过 ----
    rows_after: List[Dict[str, Any]] = []
    print("\n=== 迁移后：重新核实（应全部通过）===")
    for task in q.list_tasks(status=st.COLLECTED, limit=50,
                             order="created_at ASC, rowid ASC"):
        res = _analyse(q, task)
        rows_after.append(res)
        print(f"  {'PASS ' if res['pass'] else 'BLOCK'} "
              f"evidence={res['evidence_result']:<14} "
              f"review={res['review_status']:<5} "
              f"gate={'OK' if res['gate']['ok'] else 'NG'} | {res['title'][:30]}")
    out["steps"]["after_migration_runs"] = rows_after
    all_pass = all(r["pass"] and r["gate"]["ok"] for r in rows_after)

    # ---- 5) 迁移后指纹代际复核 ----
    post = []
    for n in q.list_official_notices(limit=50):
        ok, why = trust.validate_notice(n)
        post.append({"event_id": n["event_id"],
                     "fingerprint_version": el.fingerprint_version(n["fingerprint"]),
                     "structure_ok": ok, "structure_reason": why})
    out["steps"]["after_migration_notices"] = post

    q.close()

    # ---- 6) 生产库与归档前后一致 ----
    prod_after = _snapshot(PROD_DB)
    out["steps"]["production_after"] = prod_after
    archive_after = _sha256(ARCHIVE)
    out["verdict"] = {
        "archive_unchanged": archive_after == ARCHIVE_SHA,
        "production_unchanged": (prod_after["file_sha256"] == prod_before["file_sha256"]
                                 == PROD_SHA),
        "old_fingerprints_all_rejected": all_blocked,
        "migration_restores_all_passes": all_pass,
        "notice_count": len(notices),
        "before_pass": sum(1 for r in rows_before if r["pass"]),
        "after_pass": sum(1 for r in rows_after if r["pass"]),
    }
    target = REPORTS / "_v420a_real.json"
    target.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")

    print("\n=== 结论 ===")
    for k, v in out["verdict"].items():
        print(f"  {k} = {v}")
    ok = (out["verdict"]["archive_unchanged"]
          and out["verdict"]["production_unchanged"]
          and out["verdict"]["old_fingerprints_all_rejected"]
          and out["verdict"]["migration_restores_all_passes"])
    print("\n总体：", "全部通过" if ok else "存在不通过项")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
