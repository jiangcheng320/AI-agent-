"""V4.1.4 / Phase 7：真实数据库只读终检。

## 这个脚本只做三件事

1. 断言自己操作的是**生产库路径**（不是"以为"）；
2. 用 ``mode=ro`` 只读连接采集指纹（行数 / 主键哈希 / 列清单 / 索引 / 表清单）；
3. 与 Phase 1 基线逐项比对，输出 JSON + 人类可读结论。

**不写库、不建表、不迁移、不 checkpoint。** 连 ``PRAGMA journal_mode`` 都不碰，
因为那在 WAL 库上可能触发 checkpoint（属于写操作）。

用法::

    python scripts/_v414_final_db_audit.py
"""
from __future__ import annotations

import hashlib
import json
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from ttauto import db_guard  # noqa: E402

BASELINE = ROOT / "reports" / "_v414_db_baseline.json"
OUT = ROOT / "reports" / "_v414_final_db_audit.json"

#: 表结构清单（顺序无关）。基线里有这些表，现在必须一模一样 —— 多一张少一张都算被改。
EXPECTED_TABLES = {
    "media_assets", "official_evidence", "official_notices",
    "publish_ledger", "scheduler_state", "tasks", "topic_reviews",
}


def file_sha256(path: pathlib.Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def collect(db: pathlib.Path) -> dict:
    """只读采集。任何一条 SQL 都是 SELECT / PRAGMA 读取。"""
    conn = db_guard.open_readonly(db)
    try:
        tables = sorted(r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name NOT LIKE 'sqlite_%' ORDER BY name"))
        indexes = sorted(r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index' "
            "AND name NOT LIKE 'sqlite_%' ORDER BY name"))
        detail = {}
        for t in tables:
            cols = [r["name"] for r in conn.execute(f"PRAGMA table_info({t})")]
            ids = sorted(str(r[0]) for r in conn.execute(f"SELECT {cols[0]} FROM {t}"))
            detail[t] = {
                "rows": len(ids),
                "pk": hashlib.sha256("|".join(ids).encode()).hexdigest()[:16],
                "columns": cols,
            }
        return {"tables": tables, "indexes": indexes, "detail": detail}
    finally:
        conn.close()


def main() -> int:
    real = db_guard.PRODUCTION_DB
    if not real.is_file():
        print(f"[FAIL] 生产库不存在：{real}")
        return 2
    # ① 路径自证：必须就是生产库，且判定为 production 角色
    ident = db_guard.identity(real)
    if not ident.is_production or ident.path != real:
        print(f"[FAIL] 路径判定异常：{ident.to_dict()}")
        return 2

    before_hash = file_sha256(real)
    now = collect(real)
    after_hash = file_sha256(real)

    baseline = json.loads(BASELINE.read_text(encoding="utf-8"))
    base_tables = baseline["tables"]

    diffs: list = []
    if before_hash != after_hash:
        diffs.append(f"采集期间文件被改动：{before_hash[:16]} → {after_hash[:16]}")
    if before_hash != baseline["file_sha256"]:
        diffs.append(f"文件哈希与基线不同：{before_hash} vs {baseline['file_sha256']}")
    if int(real.stat().st_size) != int(baseline["size"]):
        diffs.append(f"文件大小变化：{real.stat().st_size} vs {baseline['size']}")

    if set(now["tables"]) != EXPECTED_TABLES:
        diffs.append(f"表清单变化：{sorted(now['tables'])} vs {sorted(EXPECTED_TABLES)}")

    for t, base in base_tables.items():
        cur = now["detail"].get(t)
        if cur is None:
            diffs.append(f"表 {t} 消失")
            continue
        if cur["rows"] != base["rows"]:
            diffs.append(f"{t}.rows：{base['rows']} → {cur['rows']}")
        if cur["pk"] != base["pk"]:
            diffs.append(f"{t}.pk：{base['pk']} → {cur['pk']}")
        if cur["columns"] != base["columns"]:
            diffs.append(f"{t}.columns 变化：{cur['columns']} vs {base['columns']}")

    report = {
        "real_db": str(real),
        "role": ident.role,
        "read_only_open": True,
        "baseline_file_sha256": baseline["file_sha256"],
        "current_file_sha256": before_hash,
        "baseline_size": baseline["size"],
        "current_size": real.stat().st_size,
        "tables": now["tables"],
        "indexes": now["indexes"],
        "row_counts": {t: v["rows"] for t, v in now["detail"].items()},
        "diffs": diffs,
        "verdict": "UNCHANGED" if not diffs else "MODIFIED",
    }
    OUT.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"生产库：{real}")
    print(f"角色判定：{ident.role}（只读打开）")
    print(f"file_sha256：{before_hash}")
    print(f"大小：{report['current_size']} B")
    print(f"表：{', '.join(now['tables'])}")
    print(f"行数：{json.dumps(report['row_counts'], ensure_ascii=False)}")
    print(f"索引数：{len(now['indexes'])}")
    if diffs:
        print("\n[MODIFIED] 与基线存在差异：")
        for d in diffs:
            print("  -", d)
        return 1
    print("\n[OK] 与 Phase 1 基线完全一致：未新增表/列/行，文件字节未变。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
