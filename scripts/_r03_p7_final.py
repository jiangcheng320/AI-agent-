"""V4.1.4-R03 / Phase 7：证据归档 + 清理 + 生产库完整性终检。

顺序（严格按指令第八节）：
1. 归档测试库到独立报告目录，并校验归档副本可读、行数一致；
2. 归档确认后才删除工作临时库；
3. 重读生产库 SHA256 与 Phase 1 基线比对；
4. 逐项核对表 / 索引 / 行数 / 主键集合；
5. 确认 publish_ledger=0、scheduler 未启动、publisher 仍关闭。

产出 ``reports/_r03_final.json``。
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

TEMP_DB = ROOT / ".workbuddy" / "r03" / "r03-test.db"
MARKER = TEMP_DB.with_name(TEMP_DB.name + ".ttauto-test")
ARCHIVE_DIR = ROOT / "reports" / "r03_evidence"
ARCHIVE_DB = ARCHIVE_DIR / "r03-test-archive.db"
REPORTS = ROOT / "reports"

os.environ["TTAUTO_DB_ROLE"] = "test"
os.environ.pop("TTAUTO_DB_ALLOW_PRODUCTION", None)

from content_quality import official_trust as trust        # noqa: E402
from ttauto import db_guard                                # noqa: E402
from ttauto.config import load_config                      # noqa: E402
from ttauto.queue import TaskQueue                          # noqa: E402


def _sha256(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _counts(db: Path) -> dict:
    q = TaskQueue(db)
    try:
        return {
            "official_notices": len(q.list_official_notices(limit=1000)),
            "official_evidence": len(q.list_official_evidence(limit=1000)),
            "tasks": q.conn.execute("SELECT count(*) FROM tasks").fetchone()[0],
            "topic_reviews": q.conn.execute(
                "SELECT count(*) FROM topic_reviews").fetchone()[0],
        }
    finally:
        q.close()


def main() -> int:
    REPORTS.mkdir(exist_ok=True)
    out: dict = {}
    problems: list = []

    # ---------------------------------------------------------- 1) 归档
    ARCHIVE_DIR.mkdir(parents=True, exist_ok=True)
    if not TEMP_DB.exists():
        print(f"[WARN] 工作临时库不存在：{TEMP_DB}")
        out["archive"] = {"skipped": True}
    else:
        if ARCHIVE_DB.exists():
            ARCHIVE_DB.unlink()
        shutil.copy2(TEMP_DB, ARCHIVE_DB)
        src_rows = _counts(TEMP_DB)
        dst_rows = _counts(ARCHIVE_DB)
        ok = (src_rows == dst_rows)
        print(f"[1] 归档：{ARCHIVE_DB.name}  sha256={_sha256(ARCHIVE_DB)[:16]}")
        print(f"    源行数 {src_rows}")
        print(f"    归档行数 {dst_rows}  一致={ok}")
        out["archive"] = {
            "archive_path": str(ARCHIVE_DB),
            "archive_sha256": _sha256(ARCHIVE_DB),
            "source_counts": src_rows,
            "archive_counts": dst_rows,
            "consistent": ok,
        }
        if not ok:
            problems.append("归档副本行数与原库不一致")

        # 归档里的封签记录在**本进程**仍能验证（说明归档保留了完整证据）
        qa = TaskQueue(ARCHIVE_DB)
        rows = qa.list_official_notices(limit=10)
        qa.close()
        sealed_ok = 0
        for r in rows:
            if trust.is_trusted(trust.seal_record(r))[0]:
                sealed_ok += 1
        print(f"    归档中重新盖章可通过：{sealed_ok}/{len(rows)}")
        out["archive"]["reseal_ok"] = f"{sealed_ok}/{len(rows)}"
        if sealed_ok != len(rows):
            problems.append("归档记录重新盖章验证未全部通过")

    # ---------------------------------------------------------- 2) 删除工作临时库
    removed = []
    if ARCHIVE_DB.exists() and out.get("archive", {}).get("consistent"):
        if TEMP_DB.exists():
            TEMP_DB.unlink()
            removed.append(str(TEMP_DB))
        if MARKER.exists():
            MARKER.unlink()
            removed.append(str(MARKER))
        print(f"[2] 已删除工作临时库与标记文件：{len(removed)} 个")
    else:
        print("[2] 归档未确认，保留工作临时库")
        problems.append("工作临时库未删除（归档未确认）")
    out["removed"] = removed

    # ---------------------------------------------------------- 3) 生产库 SHA256
    prod = db_guard.PRODUCTION_DB
    baseline = json.loads((REPORTS / "_r03_baseline.json").read_text(encoding="utf-8"))
    now_sha = _sha256(prod)
    now_size = prod.stat().st_size
    same_sha = (now_sha == baseline["file_sha256"])
    same_size = (now_size == baseline["size"])
    print(f"[3] 生产库 SHA256 基线={baseline['file_sha256'][:16]} "
          f"现在={now_sha[:16]} 一致={same_sha}")
    print(f"    大小 基线={baseline['size']} 现在={now_size} 一致={same_size}")
    out["production"] = {
        "path": str(prod),
        "baseline_sha256": baseline["file_sha256"],
        "current_sha256": now_sha,
        "sha256_same": same_sha,
        "baseline_size": baseline["size"],
        "current_size": now_size,
        "size_same": same_size,
    }
    if not (same_sha and same_size):
        problems.append("生产库文件发生变化")

    # ---------------------------------------------------------- 4) 结构逐项比对
    now_ident = db_guard.identity(prod)
    fp_now = db_guard.fingerprint(prod)
    diffs = []
    base_tables = baseline["tables"]
    if set(base_tables) != set(fp_now):
        diffs.append(f"表集合变化：{sorted(base_tables)} → {sorted(fp_now)}")
    for t in sorted(set(base_tables) & set(fp_now)):
        b, n = base_tables[t], fp_now[t]
        if b["rows"] != n["rows"]:
            diffs.append(f"{t}.rows {b['rows']} → {n['rows']}")
        if b["pk"] != n["pk"]:
            diffs.append(f"{t}.pk {b['pk']} → {n['pk']}")
        if b["columns"] != n["columns"]:
            diffs.append(f"{t}.columns 变化")
    # 索引
    conn = db_guard.open_readonly(prod)
    try:
        idx = sorted(r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index' "
            "AND name NOT LIKE 'sqlite_%' ORDER BY name"))
        rows = {t: v["rows"] for t, v in fp_now.items()}
        ledger = conn.execute("SELECT count(*) FROM publish_ledger").fetchone()[0]
        sched = dict(conn.execute(
            "SELECT key,value FROM scheduler_state").fetchall())
    finally:
        conn.close()

    print(f"[4] 生产库表：{sorted(fp_now)}")
    print(f"    行数：{json.dumps(rows, ensure_ascii=False)}")
    print(f"    索引数：{len(idx)}")
    print(f"    结构差异：{diffs or '无'}")
    out["production"].update({
        "role": now_ident.role,
        "tables": sorted(fp_now),
        "row_counts": rows,
        "indexes": idx,
        "index_count": len(idx),
        "structural_diffs": diffs,
    })
    if diffs:
        problems.append(f"生产库结构差异：{diffs}")

    # ---------------------------------------------------------- 5) 安全开关
    config = load_config()
    safety = {
        "app_mode": config.app.mode,
        "dry_run": config.app.mode == "dry_run",
        "publisher_enabled": bool(getattr(config.publisher, "enabled", False)),
        "scheduler_enabled": bool(getattr(config.scheduler, "enabled", False)),
        "publish_ledger_rows": ledger,
        "scheduler_status": sched.get("status", ""),
        "scheduler_pid": sched.get("pid", ""),
        "scheduler_heartbeat_at": sched.get("heartbeat_at", ""),
    }
    safety["ok"] = (
        safety["dry_run"]
        and not safety["publisher_enabled"]
        and not safety["scheduler_enabled"]
        and ledger == 0
        and safety["scheduler_status"] != "RUNNING"
        and not safety["scheduler_pid"]
    )
    print(f"[5] app.mode={safety['app_mode']} publisher.enabled={safety['publisher_enabled']} "
          f"scheduler.enabled={safety['scheduler_enabled']}")
    print(f"    publish_ledger={ledger} scheduler.status={safety['scheduler_status']} "
          f"pid={safety['scheduler_pid']!r}  安全={safety['ok']}")
    out["safety"] = safety
    if not safety["ok"]:
        problems.append("安全开关不符合要求")

    out["problems"] = problems
    out["verdict"] = "UNCHANGED" if not problems else "PROBLEM"
    (REPORTS / "_r03_final.json").write_text(
        json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    print("\n写入 reports/_r03_final.json")

    if problems:
        print("[FAIL] " + "; ".join(problems))
        return 1
    print("[PASS] Phase 7：生产库与执行前完全一致，安全开关全部正确")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
