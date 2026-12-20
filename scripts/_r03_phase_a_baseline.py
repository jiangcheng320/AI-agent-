"""V4.1.4-R03 / Phase A：生产库基线 + 独立临时库隔离断言。

**只读**生产库（`mode=ro`），只写临时库。任何一项隔离断言失败即 `SystemExit`。

用法：
    python scripts/_r03_phase_a_baseline.py
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

# ---------------------------------------------------------------------------
# 环境必须在 import 项目模块之前定好：config.loader 在 import 期就会 load_dotenv，
# 晚于这里的赋值就来不及（V4.1.4 Phase 2 踩过这个坑）。
# ---------------------------------------------------------------------------
TMP_DIR = PROJECT_ROOT / ".workbuddy" / "tmp" / "v414_r03"
TMP_DB = TMP_DIR / "tasks-r03-temp.db"
os.environ["TTAUTO_DB_ROLE"] = "test"
os.environ.pop("TTAUTO_DB_ALLOW_PRODUCTION", None)
os.environ.pop("TTAUTO_DB_ALLOW_UNMARKED", None)
os.environ["TTAUTO_DB_PATH"] = str(TMP_DB)

from ttauto import db_guard                                   # noqa: E402
from ttauto.queue.store import TaskQueue                      # noqa: E402

REPORT_DIR = PROJECT_ROOT / "reports"
OUT_JSON = REPORT_DIR / "_r03_phase_a_baseline.json"


def sha256_of(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def snapshot(path: Path) -> dict:
    """只读快照：表 / 索引 / 每表行数 / 主键列 / 主键值集合指纹。"""
    conn = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA query_only = ON")
        tables = [r["name"] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name NOT LIKE 'sqlite_%' ORDER BY name")]
        indexes = [r["name"] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index' "
            "AND name NOT LIKE 'sqlite_%' ORDER BY name")]
        detail = {}
        for t in tables:
            cols = [r["name"] for r in conn.execute(f"PRAGMA table_info('{t}')")]
            pk_cols = [r["name"] for r in conn.execute(f"PRAGMA table_info('{t}')")
                       if r["pk"]]
            rows = conn.execute(f"SELECT COUNT(*) AS n FROM '{t}'").fetchone()["n"]
            pk_values: list = []
            if pk_cols and rows:
                sql = f"SELECT {','.join(pk_cols)} AS pk FROM '{t}' ORDER BY 1"
                pk_values = [str(r["pk"]) for r in conn.execute(sql)]
            detail[t] = {
                "rows": rows,
                "columns": cols,
                "pk_columns": pk_cols,
                "pk_count": len(pk_values),
                "pk_set_sha256": hashlib.sha256(
                    "\n".join(pk_values).encode("utf-8")).hexdigest() if pk_values else "",
                "pk_sample": pk_values[:3],
            }
        return {"file_sha256": sha256_of(path), "size": path.stat().st_size,
                "tables": tables, "indexes": indexes, "table_detail": detail}
    finally:
        conn.close()


def main() -> int:
    checks: list = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        checks.append({"check": name, "ok": bool(ok), "detail": detail})
        print(f"[{'OK ' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))
        if not ok:
            raise SystemExit(f"隔离断言失败，立即停止：{name}")

    # ---- 1. 生产库绝对路径 ------------------------------------------------
    real = db_guard.resolve_db_path(db_guard.PRODUCTION_DB)
    check("生产库绝对路径可解析", real.is_absolute() and real.exists(), str(real))

    # ---- 2. 生产库 SHA256 与基线 -----------------------------------------
    prod_sha = sha256_of(real)
    prod_size = real.stat().st_size
    check("生产库 SHA256 可读", len(prod_sha) == 64, prod_sha)

    baseline_json = REPORT_DIR / "_v414_db_baseline.json"
    if baseline_json.exists():
        baseline = json.loads(baseline_json.read_text(encoding="utf-8"))
        same = baseline["file_sha256"] == prod_sha
        check("生产库与 V4.1.4 Phase1 基线一致", same,
              f"{prod_sha[:16]}… vs {baseline['file_sha256'][:16]}…")
    else:
        baseline = None

    # ---- 3. 表 / 索引 / 行数 / 主键集合 ----------------------------------
    prod_snap = snapshot(real)
    print(f"       表：{prod_snap['tables']}")
    print(f"       索引数：{len(prod_snap['indexes'])}")
    print(f"       行数：{ {t: d['rows'] for t, d in prod_snap['table_detail'].items()} }")

    # ---- 4. 创建独立临时库 ------------------------------------------------
    TMP_DIR.mkdir(parents=True, exist_ok=True)
    if TMP_DB.exists():
        TMP_DB.unlink()
    marker = db_guard.mark_as_test(TMP_DB)
    print(f"       临时库：{TMP_DB}")
    print(f"       测试标记：{marker}（存在={marker.exists()}）")

    # ---- 5. 路径不同（规范化比较）----------------------------------------
    real_key = db_guard._cmp_key(real)
    tmp_key = db_guard._cmp_key(TMP_DB)
    check("临时库路径 != 生产库路径（规范化后）", real_key != tmp_key,
          f"{real_key} != {tmp_key}")
    check("临时库不在 data/ 目录下",
          db_guard._cmp_key(real.parent) != db_guard._cmp_key(TMP_DB.parent),
          str(TMP_DB.parent))
    check("临时库 role == test", db_guard.role_of(TMP_DB) == db_guard.ROLE_TEST,
          db_guard.role_of(TMP_DB))

    # ---- 6. db_guard 拒绝生产库写入 --------------------------------------
    allowed, reason = db_guard.write_policy(real)
    check("write_policy(生产库) 拒绝写", allowed is False, reason)

    refused = False
    try:
        db_guard.assert_write_allowed(real, what="R03-隔离自检")
    except db_guard.DatabaseWriteRefused as exc:
        refused = True
        print(f"       assert_write_allowed(生产库) → DatabaseWriteRefused: {exc}")
    check("assert_write_allowed(生产库) 抛拒绝", refused)

    ddl_refused = False
    try:
        db_guard.assert_ddl_allowed(real)
    except db_guard.DatabaseWriteRefused as exc:
        ddl_refused = True
        print(f"       assert_ddl_allowed(生产库) → DatabaseWriteRefused: {exc}")
    check("assert_ddl_allowed(生产库) 抛拒绝", ddl_refused)

    # ---- 7. 临时库可写，且用它建结构 --------------------------------------
    allowed_tmp, reason_tmp = db_guard.write_policy(TMP_DB)
    check("write_policy(临时库) 允许写", allowed_tmp is True, reason_tmp)

    q = TaskQueue(TMP_DB)
    try:
        check("TaskQueue(临时库).read_only == False", q.read_only is False)
        q.init_db()
        # 生产库的 7 张表来自 4 个模块各自的 init_db（V4.1.4 P0-5 已全部接入结构探测）。
        # 这里把 4 个都跑一遍，让临时库结构与生产库**逐表对齐**，后续可直接比对。
        from ttauto.media.registry import MediaRegistry
        from ttauto.scheduler.runtime import SchedulerState
        from ttauto.publisher.gate import PublishQuotaGate

        MediaRegistry(TMP_DB).init_db().close()
        SchedulerState(q).init_db()
        PublishQuotaGate(q).init_db()

        tables = [r["name"] for r in q.conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name NOT LIKE 'sqlite_%' ORDER BY name")]
        check("临时库结构已建立（7 张表）", len(tables) == 7, str(tables))
        check("临时库表清单与生产库一致",
              tables == sorted(prod_snap["tables"]),
              f"{tables} vs {sorted(prod_snap['tables'])}")
    finally:
        q.close()

    # ---- 8. 生产库未被本次操作改动 ---------------------------------------
    prod_sha_after = sha256_of(real)
    check("生产库 SHA256 本次操作前后一致", prod_sha_after == prod_sha,
          prod_sha_after[:16] + "…")

    result = {
        "phase": "A",
        "captured_at": __import__("datetime").datetime.now().astimezone().isoformat(),
        "production": {
            "path": str(real),
            "file_sha256": prod_sha,
            "size": prod_size,
            "tables": prod_snap["tables"],
            "index_count": len(prod_snap["indexes"]),
            "indexes": prod_snap["indexes"],
            "row_counts": {t: d["rows"] for t, d in prod_snap["table_detail"].items()},
            "table_detail": prod_snap["table_detail"],
            "baseline_match": (baseline["file_sha256"] == prod_sha) if baseline else None,
        },
        "temp": {
            "path": str(TMP_DB),
            "marker": str(marker),
            "marker_exists": marker.exists(),
            "role": db_guard.role_of(TMP_DB),
            "write_allowed": allowed_tmp,
            "same_as_production": real_key == tmp_key,
        },
        "checks": checks,
        "verdict": "PASS",
    }
    OUT_JSON.write_text(json.dumps(result, ensure_ascii=False, indent=2),
                        encoding="utf-8")
    print(f"\n[PHASE A PASS] 基线已写入 {OUT_JSON}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
