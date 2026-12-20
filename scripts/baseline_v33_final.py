"""V3.3 最终收尾：建立当前真实基线 + 文件级回滚点。

不改任何业务数据，只做三件事：
    1. 只读盘点（配置 / DB / 审核记录 / 台账 / 素材 / 模型 / 日志 / 报告）；
    2. 在 ``data/_rollback/v33_final-<ts>/`` 建快照（config + DB + 审核记录）；
    3. 对"代码 + 配置 + 报告"生成 SHA256 清单，供事后核对有没有被改过。

用法：
    python scripts/baseline_v33_final.py [--snapshot]
    python scripts/baseline_v33_final.py --snapshot --label v331 \
        --out reports/v331_baseline.json        # V3.3.1 复用同一套盘点逻辑

``--label`` / ``--out`` 是可选项，默认值与 V3.3 完全一致——
加参数是为了让后续轮次复用同一套只读盘点，而不是各写一份。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

TZ = timezone(timedelta(hours=8))
DB = ROOT / "data" / "tasks.db"
OUT_JSON = ROOT / "reports" / "v33_final_baseline.json"

#: 纳入哈希清单的目录（代码 + 配置 + 报告）
CODE_DIRS = ["content_quality", "ttauto", "tests", "scripts"]
CODE_FILES = ["main.py", "config.yaml", "pytest.ini", "conftest.py",
              "requirements.txt", "README.md", "RUNBOOK.md",
              "PROJECT_STATUS.md", "TASKS.md", "DECISIONS.md", "CHANGELOG.md"]


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def code_manifest() -> dict:
    files = []
    for d in CODE_DIRS:
        for p in sorted((ROOT / d).rglob("*")):
            if p.is_file() and p.suffix in (".py", ".md", ".json", ".yaml"):
                files.append(p)
    for f in CODE_FILES:
        p = ROOT / f
        if p.is_file():
            files.append(p)
    return {str(p.relative_to(ROOT)).replace("\\", "/"): sha256(p)
            for p in files}


def db_facts() -> dict:
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()

    tables = {}
    # 必须先 fetchall()：在同一个 cursor 上嵌套 execute 会重置外层迭代，
    # 结果是"只统计到第一张表"。这个坑本轮实测踩到过。
    names = [r[0] for r in cur.execute(
        "select name from sqlite_master where type='table' order by name").fetchall()]
    for name in names:
        tables[name] = cur.execute(f'select count(*) from "{name}"').fetchone()[0]

    status = {r[0]: r[1] for r in cur.execute(
        "select status, count(*) from tasks group by status order by 2 desc")}
    ctype = {str(r[0]): r[1] for r in cur.execute(
        "select content_type, count(*) from tasks group by content_type")}
    rights = {str(r[0]): r[1] for r in cur.execute(
        "select rights_status, count(*) from media_assets group by rights_status")}

    ready = [dict(r) for r in cur.execute(
        "select * from tasks where status='READY'")]
    media_cols = [d[1] for d in cur.execute("PRAGMA table_info(media_assets)")]

    ledger = cur.execute("select count(*) from publish_ledger").fetchone()[0]
    sched = {r[0]: r[1] for r in cur.execute("select key, value from scheduler_state")}
    conn.close()
    return {
        "db_path": str(DB.relative_to(ROOT)),
        "db_sha256": sha256(DB),
        "db_size_bytes": DB.stat().st_size,
        "tables": tables,
        "task_status": status,
        "task_content_type": ctype,
        "media_rights_status": rights,
        "media_assets_columns": media_cols,
        "publish_ledger_rows": ledger,
        "scheduler_state": sched,
        "ready_tasks": [{k: r.get(k) for k in
                         ("task_id", "trend_id", "status", "content_type",
                          "content_id", "content_hash", "title", "updated_at")}
                        for r in ready],
    }


def review_facts() -> dict:
    d = ROOT / "data" / "review"
    files = sorted(d.rglob("v*.json")) if d.exists() else []
    recs = []
    for f in files:
        try:
            j = json.loads(f.read_text(encoding="utf-8"))
        except Exception as exc:
            recs.append({"file": str(f.relative_to(ROOT)), "error": str(exc)})
            continue
        recs.append({
            "file": str(f.relative_to(ROOT)),
            "content_id": j.get("content_id"),
            "content_type": j.get("content_type"),
            "content_sha256": (j.get("content_sha256") or "")[:16],
            "final_decision": j.get("final_decision"),
            "review_time": j.get("review_time"),
            "elapsed_ms": j.get("elapsed_ms"),
            "revision_round": j.get("revision_round"),
            "version": j.get("version"),
            "blocking": list(j.get("blocking_reasons") or []),
        })
    return {"dir": str(d.relative_to(ROOT)), "count": len(files), "records": recs}


def model_facts() -> dict:
    mp = Path.home() / ".workbuddy" / "models.json"
    out = {"models_json": str(mp), "exists": mp.exists(), "models": []}
    if not mp.exists():
        return out
    for m in json.loads(mp.read_text(encoding="utf-8")):
        out["models"].append({
            "id": m.get("id"), "name": m.get("name"), "vendor": m.get("vendor"),
            "url_host": (m.get("url") or "").split("/")[2] if m.get("url") else "",
            "has_api_key": bool(m.get("apiKey")),
            "supportsToolCall": m.get("supportsToolCall"),
            "supportsImages": m.get("supportsImages"),
            "supportsReasoning": m.get("supportsReasoning"),
        })
    return out


def config_facts() -> dict:
    import yaml
    cfg = yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8"))
    keys = ["app", "publisher", "scheduler", "quality", "limits", "llm"]
    return {k: cfg.get(k) for k in keys}


def log_facts() -> dict:
    logs = sorted((ROOT / "logs").glob("*.log"))
    out = []
    for p in logs:
        txt = p.read_text(encoding="utf-8", errors="replace")
        lines = txt.splitlines()
        out.append({
            "file": p.name, "lines": len(lines),
            "bytes": p.stat().st_size,
            "dry_run_block_lines": sum(1 for ln in lines if "拦截发布请求" in ln),
            "publish_refused_lines": sum(1 for ln in lines if "拒绝发布" in ln),
            "publish_ok_lines": sum(1 for ln in lines if "发布成功" in ln or "PUBLISH_OK" in ln),
            "pytest_temp_paths": sum(1 for ln in lines if "pytest-of-" in ln),
        })
    return {"dir": "logs", "files": out}


def snapshot(manifest: dict, label: str = "v33_final") -> str:
    ts = datetime.now(TZ).strftime("%Y%m%d-%H%M%S")
    dst = ROOT / "data" / "_rollback" / f"{label}-{ts}"
    dst.mkdir(parents=True, exist_ok=False)
    shutil.copy2(ROOT / "config.yaml", dst / "config.yaml")
    shutil.copy2(DB, dst / "tasks.db")
    src_rev = ROOT / "data" / "review"
    if src_rev.exists():
        shutil.copytree(src_rev, dst / "review")
    (dst / "MANIFEST.sha256").write_text(
        "\n".join(f"{h}  {p}" for p, h in sorted(manifest.items())) + "\n",
        encoding="utf-8")
    (dst / "README.txt").write_text(
        f"{label} 回滚点\n建立时间：{datetime.now(TZ).isoformat()}\n"
        "内容：config.yaml / data/tasks.db / data/review/ / MANIFEST.sha256（代码与报告哈希）\n"
        "恢复方式：把 config.yaml 与 tasks.db 拷回原路径；代码按 MANIFEST 校验。\n"
        "注意：本目录只做取证，不代表允许覆盖历史审计记录。\n"
        "注意：只读校验请用 sqlite3 ?immutable=1 —— 用 ?mode=ro 仍会在此目录生成\n"
        "      tasks.db-wal / tasks.db-shm，等于污染取证现场（D-034）。\n",
        encoding="utf-8")
    return str(dst.relative_to(ROOT))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--snapshot", action="store_true", help="同时建立回滚快照")
    ap.add_argument("--label", default="v33_final",
                    help="快照目录名前缀（默认 v33_final，V3.3.1 用 v331）")
    ap.add_argument("--out", default=None,
                    help="基线 JSON 输出路径（默认 reports/v33_final_baseline.json）")
    args = ap.parse_args()
    out_json = ROOT / args.out if args.out else OUT_JSON

    manifest = code_manifest()
    data = {
        "checked_at": datetime.now(TZ).isoformat(),
        "cwd": str(ROOT),
        "python": sys.version.split()[0],
        "config": config_facts(),
        "db": db_facts(),
        "review": review_facts(),
        "models": model_facts(),
        "logs": log_facts(),
        "code_files_hashed": len(manifest),
        "code_manifest_sha256": hashlib.sha256(
            json.dumps(manifest, sort_keys=True).encode()).hexdigest(),
    }
    if args.snapshot:
        data["rollback_dir"] = snapshot(manifest, args.label)
        data["rollback_label"] = args.label
    out_json.parent.mkdir(parents=True, exist_ok=True)
    out_json.write_text(json.dumps(data, ensure_ascii=False, indent=2),
                        encoding="utf-8")

    print(f"检查时间 {data['checked_at']}")
    print(f"DB {data['db']['db_path']} sha256={data['db']['db_sha256'][:16]}… "
          f"size={data['db']['db_size_bytes']}")
    print(f"表: {data['db']['tables']}")
    print(f"任务状态: {data['db']['task_status']}")
    print(f"素材授权: {data['db']['media_rights_status']}")
    print(f"发布台账: {data['db']['publish_ledger_rows']} 行")
    print(f"审核记录: {data['review']['count']} 份")
    print(f"模型: {[m['id'] for m in data['models']['models']]}")
    print(f"app.mode={data['config']['app']['mode']} "
          f"publisher.enabled={data['config']['publisher']['enabled']} "
          f"scheduler.enabled={data['config']['scheduler']['enabled']}")
    print(f"代码哈希文件数: {data['code_files_hashed']}")
    if args.snapshot:
        print(f"回滚点: {data['rollback_dir']}")
    print(f"→ {out_json.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
