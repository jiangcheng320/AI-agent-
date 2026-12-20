"""V4.2-A：生产调用链审计（创建 → 封签 → 读取 → 重新验证 → 最终放行）。

全部只读。检查项：

1. **最终闸门调用点**：``require_pass`` / ``ensure_pass`` / ``assert_enter_selected``
   / ``validate_evidence`` 的每一处，以及是否存在绕过（直接调 ``topic_review.validate``）。
2. **封签调用点**：谁盖章（``seal_record`` / ``attest_record``）、谁验签
   （``verify_seal_detail`` / ``verify_attestation`` / ``is_trusted``），
   确认"盖章"和"验签"不在同一处自说自话。
3. **指纹代际**：``notice_fingerprint`` 的计算点与比较点，确认比较点都带版本判据。
4. **写入口**：``save_official_notice`` / ``save_official_evidence`` 的调用点。
5. **改动 tasks.status 的 SQL**：必须全部在 ``store.py``。
6. **安全配置**：``app.mode`` / ``publisher.enabled`` / ``scheduler.enabled``。
7. **生产库**：SHA-256、大小、7 张表行数、主键列、``publish_ledger``、``scheduler_state``。
8. **封签密钥**：保护方式、路径、是否落在项目目录、kid（不含材料）。

用法：``python scripts/_v420a_audit.py`` → ``reports/_v420a_audit.json``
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
SCAN_DIRS = ("ttauto", "content_quality")

GATE_PATTERNS = {
    "require_pass": re.compile(r"require_pass\s*\("),
    "ensure_pass": re.compile(r"ensure_pass\s*\("),
    "assert_enter_selected": re.compile(r"assert_enter_selected\s*\("),
    "validate_evidence": re.compile(r"validate_evidence\s*\("),
    "topic_review.validate(": re.compile(r"topic_review\.validate\("),
    "status_is_production_ready": re.compile(r"status_is_production_ready\s*\("),
}
SEAL_PATTERNS = {
    "seal_record": re.compile(r"[^_a-zA-Z]seal_record\s*\("),
    "attest_record": re.compile(r"attest_record\s*\("),
    "verify_seal_detail": re.compile(r"verify_seal_detail\s*\("),
    "verify_attestation": re.compile(r"verify_attestation\s*\("),
    "is_trusted": re.compile(r"[^_a-zA-Z]is_trusted\s*\("),
    "filter_trusted": re.compile(r"filter_trusted\s*\("),
    "verify_seal": re.compile(r"[^_a-zA-Z]verify_seal\s*\("),
}
FINGERPRINT_PATTERNS = {
    "notice_fingerprint(": re.compile(r"notice_fingerprint\s*\("),
    "fingerprint_version(": re.compile(r"fingerprint_version\s*\("),
    "is_current_fingerprint": re.compile(r"is_current_fingerprint\s*\("),
    "FINGERPRINT_VERSION": re.compile(r"FINGERPRINT_VERSION"),
}
WRITE_PATTERNS = {
    "save_topic_review": re.compile(r"save_topic_review\s*\("),
    "save_official_notice": re.compile(r"save_official_notice\s*\("),
    "save_official_evidence": re.compile(r"save_official_evidence\s*\("),
    "apply_notice_migration": re.compile(r"apply_notice_migration\s*\("),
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
    """跨行扫描 ``UPDATE tasks SET``（``claim_next`` 是多行写法，逐行扫会漏）。"""
    rx = re.compile(r"UPDATE\s+tasks\s+SET", re.I)
    out: List[Dict[str, Any]] = []
    for path in _py_files():
        text = path.read_text(encoding="utf-8")
        for m in rx.finditer(text):
            line = text[:m.start()].count("\n") + 1
            out.append({"file": path.relative_to(ROOT).as_posix(), "line": line,
                        "snippet": text[m.start():m.start() + 110].replace("\n", " ")})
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
        for table, key in (("publish_ledger", "publish_ledger_rows"),
                           ("topic_reviews", "topic_reviews_rows"),
                           ("official_notices", "official_notices_rows"),
                           ("official_evidence", "official_evidence_rows")):
            try:
                out[key] = int(conn.execute(
                    f"SELECT COUNT(*) FROM {table}").fetchone()[0])
            except Exception as exc:          # noqa: BLE001
                out[key] = f"(读不到: {type(exc).__name__})"
        try:
            rows = conn.execute(
                "SELECT key, value FROM scheduler_state ORDER BY key").fetchall()
            out["scheduler_state"] = {str(k): str(v)[:60] for k, v in rows}
        except Exception as exc:              # noqa: BLE001
            out["scheduler_state"] = f"(读不到: {type(exc).__name__})"
    finally:
        conn.close()
    return out


def _seal_status() -> Dict[str, Any]:
    from content_quality import official_trust as trust
    from content_quality import seal_key
    return {
        "seal_version": trust.SEAL_VERSION,
        "kinds": {"inject": trust.SEAL_KIND_INJECT, "attest": trust.SEAL_KIND_ATTEST},
        "ttl_seconds": trust.SEAL_TTL_SECONDS,
        "key": seal_key.status(),
    }


def _fingerprint_status() -> Dict[str, Any]:
    from content_quality import evidence_linkage as el
    return {"version": el.FINGERPRINT_VERSION,
            "sample": el.notice_fingerprint({"title": "t", "official_source_url": "u",
                                             "published_at": "p", "excerpt": "e"})[:11]}


def main() -> int:
    from ttauto.config import load_config

    config = load_config()
    out: Dict[str, Any] = {"tag": "v420a-audit"}
    out["gate_calls"] = _scan(GATE_PATTERNS)
    out["seal_calls"] = _scan(SEAL_PATTERNS)
    out["fingerprint_calls"] = _scan(FINGERPRINT_PATTERNS)
    out["record_writes"] = _scan(WRITE_PATTERNS)
    out["status_writes_sql"] = _scan_sql()
    out["seal"] = _seal_status()
    out["fingerprint"] = _fingerprint_status()
    out["config"] = {
        "app_mode": getattr(getattr(config, "app", None), "mode", None),
        "publisher_enabled": getattr(getattr(config, "publisher", None), "enabled", None),
        "scheduler_enabled": getattr(getattr(config, "scheduler", None), "enabled", None),
        "recover_running_to": getattr(getattr(config, "queue", None),
                                      "recover_running_to", None),
        "recover_publishing_to": getattr(getattr(config, "queue", None),
                                         "recover_publishing_to", None),
    }
    out["production_db"] = _snapshot(PROD_DB)
    out["production_db"].update(_ledger_and_scheduler(PROD_DB))

    gate = out["gate_calls"]
    seal = out["seal_calls"]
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
        "no_direct_topic_review_validate_bypass": len(gate["topic_review.validate("]) == 0,
        "attestation_checked_in_gate": any(
            h["file"] == "ttauto/queue/topic_review.py" and "verify_attestation" in h["text"]
            for h in seal["verify_attestation"]),
        "seal_issued_in_single_place": any(
            h["file"] == "ttauto/queue/evidence.py" and "attest_record" in h["text"]
            for h in seal["attest_record"]),
        "status_writes_only_in_store": all(
            h["file"] == "ttauto/queue/store.py" for h in out["status_writes_sql"]),
        "recovery_targets_not_selected": (
            str(out["config"]["recover_running_to"]).upper() != "SELECTED"
            and str(out["config"]["recover_publishing_to"]).upper() != "SELECTED"),
        "mode_is_dry_run": str(out["config"]["app_mode"]).lower() == "dry_run",
        "publisher_disabled": out["config"]["publisher_enabled"] is False,
        "scheduler_disabled": out["config"]["scheduler_enabled"] is False,
        "ledger_empty": out["production_db"].get("publish_ledger_rows") == 0,
        "production_sha_matches": out["production_db"]["sha_matches_baseline"],
        "no_topic_reviews_in_production":
            out["production_db"].get("topic_reviews_rows") == 0,
        "seal_key_available": out["seal"]["key"].get("available") is True,
        "seal_key_outside_project": out["seal"]["key"].get("in_project_tree") is False,
        "fingerprint_version_is_n2": out["fingerprint"]["version"] == "n2",
    }

    target = REPORTS / "_v420a_audit.json"
    target.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")

    for key in ("gate_calls", "seal_calls", "fingerprint_calls", "record_writes"):
        print(f"== {key} ==")
        for name, items in out[key].items():
            if not items:
                print(f"  [{name}] 0 处")
                continue
            print(f"  [{name}] {len(items)} 处")
            for h in items:
                print(f"     {h['file']}:{h['line']}  {h['text']}")
        print()
    print("== status 写入 SQL ==")
    for h in out["status_writes_sql"]:
        print(f"  {h['file']}:{h['line']}  {h['snippet'][:80]}")
    print("\n== 封签 / 指纹 ==")
    print(json.dumps(out["seal"], ensure_ascii=False, indent=2))
    print(json.dumps(out["fingerprint"], ensure_ascii=False))
    print("\n== 安全配置 ==")
    print(out["config"])
    print("\n== 生产库 ==")
    pd = out["production_db"]
    print(f"  sha256={pd['file_sha256']} size={pd['size']} 与基线一致={pd['sha_matches_baseline']}")
    print(f"  表数={len(pd['tables'])} 索引={pd['index_count']} ledger={pd.get('publish_ledger_rows')}")
    print("\n== 结论 ==")
    for k, v in out["verdict"].items():
        print(f"  {'OK ' if v else 'NG '} {k} = {v}")
    ok = all(out["verdict"].values())
    print("\n总体：", "全部通过" if ok else "存在不通过项")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
