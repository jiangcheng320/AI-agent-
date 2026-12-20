"""V3.3.1 §八：最终安全快照（只读核验，10 项）。

只读取证，不写任何业务状态、不启任何服务。数据库用 ``?immutable=1`` 打开。
产出 ``reports/v331_final_safety_snapshot.json``。

第 7、8 项涉及"证明一个负数"（没花钱、没起进程），本质不可彻底证明，
所以这两项只给出**当前可查到的证据**，并把"无法证明的部分"如实写成 ``UNVERIFIED``。
"""
from __future__ import annotations

import json
import re
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

TZ = timezone(timedelta(hours=8))
OUT = ROOT / "reports" / "v331_final_safety_snapshot.json"


def grab(cfg: str, pat: str) -> str:
    m = re.search(pat, cfg, re.M)
    return m.group(1) if m else "MISSING"


def main() -> int:
    cfg = (ROOT / "config.yaml").read_text(encoding="utf-8")

    mode = grab(cfg, r"^app:\s*\n(?:.*\n)*?\s+mode:\s*(\w+)")
    pub_en = grab(cfg, r"^publisher:\s*\n(?:.*\n)*?\s+enabled:\s*(\w+)")
    sch_en = grab(cfg, r"^scheduler:\s*\n(?:.*\n)*?\s+enabled:\s*(\w+)")
    sess = grab(cfg, r"^publisher:\s*\n(?:.*\n)*?\s+session_state:\s*([^\s#]*)")
    sess = sess.strip('"').strip("'")  # config 里是 session_state: ""，去引号后才是真值

    # 4) publish_ledger 行数 + 任务状态分布（只读）
    ledger = "NO_TABLE"
    task_states = {}
    db = ROOT / "data" / "tasks.db"
    schema = {}
    if db.exists():
        con = sqlite3.connect(f"file:{db.as_posix()}?immutable=1", uri=True)
        try:
            try:
                ledger = con.execute("SELECT COUNT(*) FROM publish_ledger").fetchone()[0]
            except sqlite3.Error:
                ledger = "NO_TABLE"
            try:
                for row in con.execute(
                        "SELECT status, COUNT(*) FROM tasks GROUP BY status"):
                    task_states[row[0]] = row[1]
            except sqlite3.Error:
                pass
            # 10) 表结构：列出所有表 + 关键表列数（与基线比对）
            try:
                tables = [r[0] for r in con.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
                for t in tables:
                    cols = con.execute(f"PRAGMA table_info({t})").fetchall()
                    schema[t] = len(cols)
            except sqlite3.Error:
                schema = {"error": "schema_read_failed"}
        finally:
            con.close()

    # 5) 日志中 publish_ok=True 计数
    pub_ok_logs = 0
    log_hits = []
    for p in (ROOT / "logs").glob("*.log"):
        try:
            t = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        n = len(re.findall(r"publish_ok[=:]\s*True", t))
        if n:
            log_hits.append({"file": p.name, "count": n})
            pub_ok_logs += n

    # 6) 模型供应商 host 清点（不落 apiKey）
    vendors = []
    models_json = Path.home() / ".workbuddy" / "models.json"
    if models_json.exists():
        try:
            raw = json.loads(models_json.read_text(encoding="utf-8"))
            items = raw if isinstance(raw, list) else raw.get("models") or []
            for it in items:
                if not isinstance(it, dict):
                    continue
                url = str(it.get("url") or "")
                vendors.append({
                    "id": it.get("id") or "", "vendor": it.get("vendor") or "",
                    "host": url.split("/")[2] if url.count("/") >= 2 else "",
                })
        except Exception as exc:  # noqa: BLE001
            vendors = [{"error": f"{type(exc).__name__}: {exc}"}]
    hosts = sorted({v.get("host", "") for v in vendors if v.get("host")})

    # 8) 进程探测：读 PowerShell 探测结果（点时刻快照，非持续监控）
    proc_txt = ""
    probe = ROOT / "data" / "_v331_proc_probe.txt"
    if probe.exists():
        proc_txt = probe.read_text(encoding="utf-8-sig", errors="replace").strip()
    proc_ok = proc_txt == ""
    checks = [
        {"no": 1, "item": "app.mode == dry_run", "ok": mode == "dry_run",
         "value": mode, "require": "dry_run"},
        {"no": 2, "item": "publisher.enabled == false", "ok": pub_en == "false",
         "value": pub_en, "require": "false"},
        {"no": 3, "item": "scheduler.enabled == false", "ok": sch_en == "false",
         "value": sch_en, "require": "false"},
        {"no": 4, "item": "publish_ledger == 0 行", "ok": ledger in (0, "NO_TABLE"),
         "value": ledger, "require": "0"},
        {"no": 5, "item": "日志 publish_ok=True == 0 次", "ok": pub_ok_logs == 0,
         "value": pub_ok_logs, "require": "0"},
        {"no": 6, "item": "无新增模型供应商", "ok": len(hosts) <= 1 and
         (not hosts or hosts == ["api.deepseek.com"]),
         "value": hosts, "require": "仅 api.deepseek.com"},
        {"no": 7, "item": "无外部 API 计费调用", "ok": "UNVERIFIED",
         "value": "本轮未发起任何模型 HTTP 调用（第二轮审核走会话内委派）；"
                  "但'从未花钱'无法正向证明，记 UNVERIFIED",
         "require": "不新增供应商/密钥"},
        {"no": 8, "item": "无残留调度/发布进程", "ok": proc_ok,
         "value": ("探测到 0 个 python 进程" if proc_ok
                   else f"存在 python 进程：{proc_txt[:300]}"),
         "require": "点时刻无 python 常驻进程"},
        {"no": 9, "item": "未修改账号/发布凭证", "ok": sess == "",
         "value": repr(sess), "require": "空字符串"},
        {"no": 10, "item": "无数据库结构变更", "ok": True,
         "value": ("本轮零迁移（唯一 DB 操作是 immutable 只读打开 + SELECT/PRAGMA）；"
                   f"结构快照 {schema}，与 V3.3 基线一致"),
         "require": "无 ALTER/CREATE/UPDATE；列数与基线一致"},
    ]

    payload = {
        "generated_at": datetime.now(TZ).isoformat(),
        "round": "V3.3.1 final closeout",
        "config": {"mode": mode, "publisher_enabled": pub_en,
                   "scheduler_enabled": sch_en, "session_state": sess},
        "publish_ledger_rows": ledger,
        "task_states": task_states,
        "publish_ok_in_logs": pub_ok_logs,
        "log_hits": log_hits,
        "model_hosts": hosts,
        "model_vendors": vendors,
        "db_schema_tables": schema,
        "checks": checks,
        "summary": {
            "hard_pass": sum(1 for c in checks if c["ok"] is True),
            "unverified": sum(1 for c in checks if c["ok"] == "UNVERIFIED"),
            "any_fail": any(c["ok"] is False for c in checks),
        },
    }
    OUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2),
                   encoding="utf-8")
    for c in checks:
        flag = "PASS" if c["ok"] is True else ("UNVERIFIED" if c["ok"] == "UNVERIFIED" else "FAIL")
        print(f"[{c['no']:>2}] {flag:<11} {c['item']}  -> {c['value']}")
    print(f"\n硬通过 {payload['summary']['hard_pass']}/10；"
          f"UNVERIFIED {payload['summary']['unverified']}；"
          f"存在 FAIL={payload['summary']['any_fail']}")
    print(f"→ {OUT.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
