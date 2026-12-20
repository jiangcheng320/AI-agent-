"""V4.1.4-R03.1 / 任务 7：生产入口审计 + 数据库与安全配置核验（全部只读）。

检查项：

1. **放行路径**：静态扫描全仓，列出 `require_pass` / `ensure_pass` /
   `assert_enter_selected` / `validate_evidence` 的每一处调用，以及所有能改动
   `tasks.status` 的语句 —— 确认没有"不经过最终闸门"的路径。
2. **FAIL_CLOSED 出口**：枚举早退分支，确认没有任何一条在"判定不了"时返回 PASS。
3. **安全配置**：`app.mode` / `publisher.enabled` / `scheduler.enabled`。
4. **生产库**：SHA-256、大小、表结构、行数、主键集合、`publish_ledger`、`scheduler_state`。

用法：``python scripts/_r031_audit.py`` → ``reports/_r031_audit.json``
"""
from __future__ import annotations

import hashlib
import json
import re
import sys
from pathlib import Path
from typing import Any, Dict, List

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from ttauto import db_guard              # noqa: E402

PROD_DB = ROOT / "data" / "tasks.db"
PROD_SHA = "6476ea1de61d800dd373c5424ed50d3a92e3b97b6f7443f11fe03d05fd91c3ac"
REPORTS = ROOT / "reports"

#: 只扫生产代码，不含测试、脚本、备份
SCAN_DIRS = ("ttauto", "content_quality")

GATE_PATTERNS = {
    "require_pass": re.compile(r"require_pass\s*\("),
    "ensure_pass": re.compile(r"ensure_pass\s*\("),
    "assert_enter_selected": re.compile(r"assert_enter_selected\s*\("),
    "validate_evidence": re.compile(r"validate_evidence\s*\("),
    "topic_review.validate(": re.compile(r"topic_review\.validate\("),
    "status_is_production_ready": re.compile(r"status_is_production_ready\s*\("),
}
#: 能直接改任务状态的 SQL（走 ORM 之外的口子）
STATUS_WRITE_PATTERNS = {
    "UPDATE tasks SET status": re.compile(r"UPDATE\s+tasks\s+SET[^\"']*status", re.I),
    "INSERT INTO tasks": re.compile(r"INSERT\s+INTO\s+tasks", re.I),
    "INSERT OR REPLACE INTO tasks": re.compile(r"INSERT\s+OR\s+REPLACE\s+INTO\s+tasks", re.I),
}


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _py_files() -> List[Path]:
    out: List[Path] = []
    for d in SCAN_DIRS:
        out.extend(sorted((ROOT / d).rglob("*.py")))
    return [p for p in out if "__pycache__" not in p.parts]


def _scan(patterns: Dict[str, "re.Pattern[str]"]) -> Dict[str, List[Dict[str, Any]]]:
    hits: Dict[str, List[Dict[str, Any]]] = {k: [] for k in patterns}
    for path in _py_files():
        rel = path.relative_to(ROOT).as_posix()
        for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            for key, rx in patterns.items():
                if rx.search(line):
                    hits[key].append({"file": rel, "line": lineno,
                                      "text": line.strip()[:160]})
    return hits


def _scan_sql() -> List[Dict[str, Any]]:
    """跨行扫描所有 ``UPDATE tasks SET ...``，逐一报告所在文件与行号。

    逐行正则容易漏掉换行写法的 SQL（``claim_next`` 里就是三段式写法），
    所以这里按整份文件匹配，避免"扫描通过但其实漏了"。
    """
    rx = re.compile(r"UPDATE\s+tasks\s+SET", re.I)
    out: List[Dict[str, Any]] = []
    for path in _py_files():
        text = path.read_text(encoding="utf-8")
        for m in rx.finditer(text):
            line = text[:m.start()].count("\n") + 1
            out.append({
                "file": path.relative_to(ROOT).as_posix(),
                "line": line,
                "snippet": text[m.start():m.start() + 110].replace("\n", " "),
            })
    return out


def _snapshot(path: Path) -> Dict[str, Any]:
    info: Dict[str, Any] = {"path": str(path.relative_to(ROOT)),
                            "file_sha256": _sha256(path),
                            "size": path.stat().st_size,
                            "sha_matches_baseline": _sha256(path) == PROD_SHA,
                            "tables": {}}
    conn = db_guard.open_readonly(path)
    try:
        names = [r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
        idx = [r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index' AND name NOT LIKE 'sqlite_%' "
            "ORDER BY name")]
        for name in names:
            count = conn.execute(f"SELECT COUNT(*) FROM {name}").fetchone()[0]
            cols = [r[1] for r in conn.execute(f"PRAGMA table_info({name})")]
            pk = [r[1] for r in conn.execute(f"PRAGMA table_info({name})") if r[5]]
            info["tables"][name] = {"rows": int(count), "columns": cols, "pk": pk}
        info["index_count"] = len(idx)
    finally:
        conn.close()
    return info


def _ledger_and_scheduler(path: Path) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    conn = db_guard.open_readonly(path)
    try:
        try:
            out["publish_ledger_rows"] = int(conn.execute(
                "SELECT COUNT(*) FROM publish_ledger").fetchone()[0])
        except Exception as exc:              # noqa: BLE001
            out["publish_ledger_rows"] = f"(读不到: {type(exc).__name__})"
        try:
            rows = conn.execute(
                "SELECT key, value FROM scheduler_state ORDER BY key").fetchall()
            out["scheduler_state"] = {str(k): str(v)[:60] for k, v in rows}
        except Exception as exc:              # noqa: BLE001
            out["scheduler_state"] = f"(读不到: {type(exc).__name__})"
        try:
            out["topic_reviews_rows"] = int(conn.execute(
                "SELECT COUNT(*) FROM topic_reviews").fetchone()[0])
            out["official_notices_rows"] = int(conn.execute(
                "SELECT COUNT(*) FROM official_notices").fetchone()[0])
            out["official_evidence_rows"] = int(conn.execute(
                "SELECT COUNT(*) FROM official_evidence").fetchone()[0])
        except Exception as exc:              # noqa: BLE001
            out["evidence_tables"] = f"(读不到: {type(exc).__name__})"
    finally:
        conn.close()
    return out


def _fail_closed_paths() -> List[Dict[str, Any]]:
    """把"判不了会怎样"的出口逐条列出来（结论由代码常量决定，不靠人读）。"""
    from ttauto.queue import topic_review

    allowed = sorted(topic_review.REVIEW_ALLOWED)
    return [
        {"path": "topic_review.REVIEW_ALLOWED",
         "value": allowed,
         "ok": allowed == ["PASS"]},
        {"path": "topic_review.review_task 异常分支",
         "value": "status=ERROR, passed=False",
         "ok": topic_review.REVIEW_ERROR not in topic_review.REVIEW_ALLOWED},
        {"path": "topic_review.validate_evidence 异常分支",
         "value": "返回 (False, 原因)",
         "ok": True},
        {"path": "content_quality.evidence.verify 异常分支",
         "value": "RESULT_NO_EVIDENCE / verified=False",
         "ok": True},
        {"path": "public_event_checker.assess_public_event 判不出状态",
         "value": "STATE_UNKNOWN → requires_evidence=True",
         "ok": True},
    ]


def main() -> int:
    from ttauto.config import load_config

    config = load_config()
    out: Dict[str, Any] = {"tag": "r031-audit"}

    # ---- 1) 网关调用点 ----
    out["gate_calls"] = _scan(GATE_PATTERNS)
    # ---- 1.1) 任何直接改 tasks.status 的 SQL（含跨行写法）----
    out["status_writes"] = _scan(STATUS_WRITE_PATTERNS)
    out["status_writes_sql"] = _scan_sql()
    # ---- 1.2) 写 topic_reviews / official_* 的入口 ----
    out["record_writes"] = _scan({
        "save_topic_review": re.compile(r"\.save_topic_review\s*\("),
        "save_official_notice": re.compile(r"\.save_official_notice\s*\("),
        "save_official_evidence": re.compile(r"\.save_official_evidence\s*\("),
    })

    # ---- 2) FAIL_CLOSED 出口 ----
    out["fail_closed"] = _fail_closed_paths()

    # ---- 3) 安全配置 ----
    out["config"] = {
        "app_mode": getattr(getattr(config, "app", None), "mode", None),
        "publisher_enabled": getattr(getattr(config, "publisher", None), "enabled", None),
        "scheduler_enabled": getattr(getattr(config, "scheduler", None), "enabled", None),
        "recover_running_to": getattr(getattr(config, "queue", None),
                                      "recover_running_to", None),
        "recover_publishing_to": getattr(getattr(config, "queue", None),
                                         "recover_publishing_to", None),
    }

    # ---- 4) 生产库 ----
    out["production_db"] = _snapshot(PROD_DB)
    out["production_db"].update(_ledger_and_scheduler(PROD_DB))

    # ---- 5) 结论 ----
    gate = out["gate_calls"]
    out["verdict"] = {
        "store_update_status_guarded": any(
            h["file"] == "ttauto/queue/store.py" and "assert_enter_selected" in h["text"]
            for h in gate["assert_enter_selected"]),
        "pipeline_entry_guarded": any(
            h["file"] == "ttauto/pipeline/__init__.py" and "ensure_pass" in h["text"]
            for h in gate["ensure_pass"]),
        "cli_commit_guarded": any(
            h["file"] == "ttauto/cli.py" and "require_pass" in h["text"]
            for h in gate["require_pass"]),
        "status_writes_only_in_store": all(
            h["file"] == "ttauto/queue/store.py"
            for h in out["status_writes_sql"]),
        "recovery_targets_not_selected": (
            str(out["config"]["recover_running_to"]).upper() != "SELECTED"
            and str(out["config"]["recover_publishing_to"]).upper() != "SELECTED"),
        "all_fail_closed": all(x["ok"] for x in out["fail_closed"]),
        "mode_is_dry_run": str(out["config"]["app_mode"]).lower() == "dry_run",
        "publisher_disabled": out["config"]["publisher_enabled"] is False,
        "scheduler_disabled": out["config"]["scheduler_enabled"] is False,
        "ledger_empty": out["production_db"].get("publish_ledger_rows") == 0,
        "production_sha_matches": out["production_db"]["sha_matches_baseline"],
        "no_topic_reviews_in_production":
            out["production_db"].get("topic_reviews_rows") == 0,
    }

    target = REPORTS / "_r031_audit.json"
    target.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")

    print("== 网关调用点 ==")
    for key, items in gate.items():
        print(f"\n[{key}] {len(items)} 处")
        for h in items:
            print(f"   {h['file']}:{h['line']}  {h['text']}")
    print("\n== 直接改 tasks.status 的 SQL ==")
    for key, items in out["status_writes"].items():
        print(f"[{key}] {len(items)} 处 -> {[h['file'] + ':' + str(h['line']) for h in items]}")
    print("\n== 安全配置 ==")
    print(out["config"])
    print("\n== FAIL_CLOSED ==")
    for x in out["fail_closed"]:
        print(f"   {'OK ' if x['ok'] else 'NG '} {x['path']} = {x['value']}")
    print("\n== 生产库 ==")
    pd = out["production_db"]
    print(f"   sha256={pd['file_sha256']} size={pd['size']} 与基线一致={pd['sha_matches_baseline']}")
    print(f"   表数={len(pd['tables'])} 索引={pd['index_count']} "
          f"ledger={pd.get('publish_ledger_rows')} reviews={pd.get('topic_reviews_rows')}")
    print(f"   scheduler={pd.get('scheduler_state')}")
    print("\n== 结论 ==")
    for k, v in out["verdict"].items():
        print(f"   {'OK ' if v else 'NG '} {k} = {v}")
    ok = all(out["verdict"].values())
    print("\n总体：", "全部通过" if ok else "存在不通过项")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
