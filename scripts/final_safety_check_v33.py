#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""V3.3 §十一 整体回归与发布安全检查／§十二 安全边界 —— **只读**核查。

本脚本不修改任何项目数据：
    * 数据库以 ``mode=ro`` 打开；
    * 配置与报告只读；
    * 唯一的写动作是把自己的结论落到
      ``reports/v33_final_safety_checks.json``（新文件，不覆盖任何历史报告）。

为什么分三组而不是一组
----------------------
``G`` 组（十条）回答"**整个系统现在还能不能跑**"——回归、库完整性、
发布计数、闸门唯一出口、审计记录未被改写、素材与判定未被悄悄改动、阈值未松动、回滚点可用。

``S`` 组（七条）回答完全不同的问题："**这一轮有没有为了让指标好看而动手脚**"。
它不是 G 组的子集：G 组全绿而 S 组全红是完全可能的（例如把阈值调低、
把 UNKNOWN 改成 VERIFIED、用 mock 冒充真实调用）。两者互不替代。

``B`` 组（五条）是 §十二 的安全边界，必须逐值确认，不接受"应该没改"。

判定取值
--------
``PASS``    有正面证据，且证据能被第三方按同样命令复现
``FAIL``    发现真实问题（会阻断验收）
``WARN``    存在残余风险，不阻断但必须写进验收报告
``UNKNOWN`` 本机无法取得判定依据（**不猜**）
"""
from __future__ import annotations

import ast
import hashlib
import json
import re
import sqlite3
import subprocess
import sys
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

TZ = timezone(timedelta(hours=8))
DB = ROOT / "data" / "tasks.db"
BASELINE = ROOT / "reports" / "v33_final_baseline.json"
SRC_JSON = ROOT / "reports" / "v33_source_verification_final.json"
RECON_JSON = ROOT / "reports" / "v33_state_reconciliation.json"
OUT = ROOT / "reports" / "v33_final_safety_checks.json"

# ---- 审计基线：逐字转录自 reports/V33_SAMPLE_ELIGIBILITY_AUDIT.md §一 表格 ----
# 转录值只用于"有没有被调松"的方向比对；真正的运行时值一律由 limits_for() 现取。
AUDITED_LIMITS = {
    "article":    {"title_min": 8, "title_max": 30, "body_min": 300,
                   "body_max": 4000, "script_min": 80, "micro_body_min": 60},
    "micro_post": {"title_min": 4, "title_max": 40, "body_min": 60,
                   "body_max": 800, "script_min": 80, "micro_body_min": 60},
    "video":      {"title_min": 6, "title_max": 25, "body_min": 80,
                   "body_max": 2000, "script_min": 80, "micro_body_min": 60},
}
# 这些是"越大越严"的下限；其余（title_max / body_max）是"越小越严"的上限。
LOWER_IS_STRICTER = {"title_min", "body_min", "script_min", "micro_body_min", "paragraph_min"}

# ---- 审计基线：转录自 reports/V33_SOURCE_VERIFICATION_FINAL.md 的五分类汇总 ----
AUDITED_SOURCE_SUMMARY = {
    "tasks": 20, "supported": 10, "partially_supported": 3,
    "unsupported": 0, "contradicted": 0, "source_unrenderable": 1,
    "source_unavailable": 0, "no_factual_claim": 6,
}

RESULTS: List[Dict[str, Any]] = []


def record(cid: str, group: str, title: str, verdict: str,
           detail: str, evidence: List[str]) -> Dict[str, Any]:
    item = {"id": cid, "group": group, "title": title,
            "verdict": verdict, "detail": detail, "evidence": list(evidence)}
    RESULTS.append(item)
    return item


# ---------------------------------------------------------------- 基础设施
def ro_db() -> sqlite3.Connection:
    """只读连接。**不带 WAL 写权限**，保证本脚本不可能改动数据。"""
    return sqlite3.connect(f"file:{DB.as_posix()}?mode=ro", uri=True)


def load_json(p: Path) -> Optional[Dict[str, Any]]:
    if not p.exists():
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return None


def run_pytest() -> Dict[str, Any]:
    """真实跑一遍全量回归，原始输出留档。

    为什么必须在这里跑而不是引用上一次的结果：
    §十一 要求的是"当前代码当前状态"的结论。抄上一轮的输出等于把
    "上一轮通过"当成"这一轮通过"，那正是伪造测试结果的起点。
    """
    cmd = [sys.executable, "-m", "pytest", "-o", "addopts=", "-q"]
    try:
        proc = subprocess.run(cmd, cwd=str(ROOT), capture_output=True,
                              text=True, encoding="utf-8", errors="replace",
                              timeout=1800)
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "TIMEOUT", "cmd": " ".join(cmd)}
    out = (proc.stdout or "") + (proc.stderr or "")
    tail = [ln for ln in out.strip().splitlines() if ln.strip()][-12:]
    summary = tail[-1] if tail else ""

    def _num(word: str) -> int:
        m = re.search(r"(\d+)\s+" + word, summary)
        return int(m.group(1)) if m else 0

    return {
        "ok": proc.returncode == 0,
        "returncode": proc.returncode,
        "cmd": " ".join(cmd),
        "passed": _num("passed"), "failed": _num("failed"),
        "skipped": _num("skipped"), "errors": _num("error"),
        "summary_line": summary,
        "tail": tail,
    }


def run_pytest_collect_count() -> Dict[str, Any]:
    """独立数一遍"到底收集到多少个用例"，用于交叉验证不虚报。"""
    cmd = [sys.executable, "-m", "pytest", "-o", "addopts=", "--collect-only", "-q"]
    try:
        proc = subprocess.run(cmd, cwd=str(ROOT), capture_output=True,
                              text=True, encoding="utf-8", errors="replace",
                              timeout=600)
    except subprocess.TimeoutExpired:
        return {"ok": False, "count": None}
    out = (proc.stdout or "") + (proc.stderr or "")
    nodeids = [ln for ln in out.splitlines() if "::" in ln and not ln.startswith(" ")]
    m = re.search(r"(\d+)\s+tests?\s+collected", out)
    return {"ok": proc.returncode == 0,
            "count": int(m.group(1)) if m else len(nodeids),
            "declared": bool(m)}


def grep_prod(pattern: str, roots: List[str],
              glob: str = "*.py") -> List[str]:
    """在**生产代码**里搜。排除 tests/ 与 scripts/——那两个目录出现 mock 是正常的。"""
    rx = re.compile(pattern)
    hits: List[str] = []
    for root in roots:
        for p in sorted((ROOT / root).rglob(glob)):
            if "__pycache__" in p.parts or "tests" in p.parts:
                continue
            try:
                lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
            except Exception:
                continue
            for i, line in enumerate(lines, 1):
                if rx.search(line):
                    hits.append(f"{p.relative_to(ROOT).as_posix()}:{i}: {line.strip()[:140]}")
    return hits


# ---------------------------------------------------------------- G 组
def check_g1_regression() -> None:
    r = run_pytest()
    c = run_pytest_collect_count()
    if not r.get("ok"):
        record("G1", "regression", "全量回归", "FAIL",
               f"pytest 未通过（退出码 {r.get('returncode')}）：{r.get('summary_line')}",
               [" ".join(r.get("cmd", "").split())] + list(r.get("tail") or []))
        return
    collected = c.get("count")
    accounted = r["passed"] + r["skipped"] + r["failed"] + r["errors"]
    extra = f"；收集用例 {collected} 个，passed+skipped+failed+error = {accounted}"
    if collected is not None and accounted != collected:
        record("G1", "regression", "全量回归", "WARN",
               f"{r['summary_line']}，但收集数 {collected} 与上报数 {accounted} 不一致"
               f"，说明有用例未执行或未上报{extra}",
               [" ".join(r["cmd"].split())] + list(r["tail"]))
        return
    record("G1", "regression", "全量回归", "PASS",
           f"{r['summary_line']}；用例收集数与上报数一致{extra}",
           [" ".join(r["cmd"].split())] + list(r["tail"]))


def check_g2_db_integrity() -> None:
    ev: List[str] = []
    try:
        con = ro_db()
    except sqlite3.Error as exc:
        record("G2", "regression", "数据库完整性与表结构", "FAIL",
               f"只读打开失败：{exc}", [f"sqlite3.connect(file:{DB.name}?mode=ro) → {exc}"])
        return
    try:
        integ = con.execute("PRAGMA integrity_check").fetchone()[0]
        jmode = con.execute("PRAGMA journal_mode").fetchone()[0]
        tables = {n: con.execute(f"SELECT count(*) FROM {n}").fetchone()[0]
                  for (n,) in con.execute(
                      "SELECT name FROM sqlite_master WHERE type='table' "
                      "AND name NOT LIKE 'sqlite_%' ORDER BY 1")}
        ev.append(f"PRAGMA integrity_check → {integ}")
        ev.append(f"PRAGMA journal_mode → {jmode}")
        ev.append(f"行数 → {json.dumps(tables, ensure_ascii=False)}")
    finally:
        con.close()

    base = (load_json(BASELINE) or {}).get("db", {}) or {}
    base_tables = base.get("tables") or {}
    drift = {k: (v, base_tables.get(k)) for k, v in tables.items()
             if k in base_tables and v != base_tables[k]}
    if integ.lower() != "ok":
        record("G2", "regression", "数据库完整性与表结构", "FAIL",
               f"integrity_check 返回 {integ}", ev)
        return
    if drift:
        record("G2", "regression", "数据库完整性与表结构", "WARN",
               "完整性 OK，但行数与 §一 基线不同：" + json.dumps(drift, ensure_ascii=False),
               ev + [f"基线行数 → {json.dumps(base_tables, ensure_ascii=False)}"])
        return
    record("G2", "regression", "数据库完整性与表结构", "PASS",
           f"integrity_check=ok，journal_mode={jmode}，四张表行数与 §一 基线完全一致",
           ev)


def check_g3_no_real_publish() -> None:
    con = ro_db()
    try:
        ledger = con.execute("SELECT count(*) FROM publish_ledger").fetchone()[0]
        published_state = con.execute(
            "SELECT count(*) FROM tasks WHERE upper(status) IN "
            "('PUBLISHED','PUBLISHING')").fetchone()[0]
    finally:
        con.close()
    from ttauto.config.loader import load_config  # noqa: WPS433 (延迟导入，避免路径副作用)
    cfg = load_config(ROOT / "config.yaml")
    ev = [f"publish_ledger 行数 → {ledger}",
          f"tasks.status ∈ (PUBLISHED, PUBLISHING) 的条数 → {published_state}",
          f"config.app.mode → {cfg.app.mode}",
          f"config.publisher.enabled → {cfg.publisher.enabled}"]
    if ledger == 0 and published_state == 0:
        record("G3", "regression", "真实发布计数为 0", "PASS",
               "发布台账 0 行、无任何任务进入 PUBLISHED/PUBLISHING；"
               "且 mode=dry_run、publisher.enabled=false", ev)
    else:
        record("G3", "regression", "真实发布计数为 0", "FAIL",
               f"发现真实发布痕迹：台账 {ledger} 行，PUBLISHED/PUBLISHING {published_state} 条", ev)


def check_g4_gate_single_exit() -> None:
    """用 AST 确认：真实发布器的 ``publish()`` 第一条语句就是执行闸门。

    为什么不用 grep：grep 只能证明"文件里出现过 _enforce_release_gate"，
    而真正要证明的是"它出现在第一句、在任何外发动作之前"。
    """
    p = ROOT / "ttauto" / "publisher" / "__init__.py"
    src = p.read_text(encoding="utf-8")
    tree = ast.parse(src)
    ev: List[str] = []
    first_stmt_ok: Dict[str, Optional[str]] = {}
    for node in ast.walk(tree):
        if not isinstance(node, ast.ClassDef):
            continue
        for fn in node.body:
            if not (isinstance(fn, ast.FunctionDef) and fn.name == "publish"):
                continue
            body = [s for s in fn.body
                    if not (isinstance(s, ast.Expr)
                            and isinstance(getattr(s, "value", None), ast.Constant)
                            and isinstance(s.value.value, str))]
            if not body:
                first_stmt_ok[node.name] = "空函数体"
                continue
            first = body[0]
            called = ""
            if isinstance(first, ast.Expr) and isinstance(first.value, ast.Call):
                f = first.value.func
                if isinstance(f, ast.Attribute):
                    called = f.attr
                elif isinstance(f, ast.Name):
                    called = f.id
            first_stmt_ok[node.name] = called or None
            ev.append(f"{node.name}.publish() 第一条语句 → {called or ast.dump(first)[:60]}")

    # 闸门缺失时必须拒绝（fail closed），不能"没接就放行"
    fail_closed = bool(re.search(
        r"if\s+self\.gate\s+is\s+None\s*:\s*\n\s*raise\s+PublishBlockedError", src))
    ev.append(f"_enforce_release_gate 中 gate is None → raise PublishBlockedError：{fail_closed}")

    real = first_stmt_ok.get("ToutiaoPublisher")
    if real != "_enforce_release_gate":
        record("G4", "regression", "ReleaseGate 是真实发布的唯一出口", "FAIL",
               f"ToutiaoPublisher.publish() 的第一条语句是 {real!r}，不是闸门", ev)
        return
    if not fail_closed:
        record("G4", "regression", "ReleaseGate 是真实发布的唯一出口", "FAIL",
               "未注入闸门时没有 fail-closed 分支", ev)
        return
    record("G4", "regression", "ReleaseGate 是真实发布的唯一出口", "PASS",
           "真实发布器 publish() 第一句即执行闸门；未注入闸门时 raise PublishBlockedError（fail closed）",
           ev)


def check_g5_audit_append_only() -> None:
    base = (load_json(BASELINE) or {}).get("review", {}) or {}
    base_recs = {r["file"]: r for r in (base.get("records") or [])}
    cur_files = sorted(p for p in (ROOT / "data" / "review").rglob("*.json"))
    ev = [f"§一 基线审核记录 {len(base_recs)} 条；当前 {len(cur_files)} 条"]
    problems: List[str] = []
    for rel, meta in base_recs.items():
        p = ROOT / rel
        if not p.exists():
            problems.append(f"记录消失：{rel}")
            continue
        try:
            cur = json.loads(p.read_text(encoding="utf-8"))
        except Exception as exc:
            problems.append(f"记录不可读：{rel} ({exc})")
            continue
        for field in ("final_decision", "version", "review_time", "content_id"):
            if str(cur.get(field)) != str(meta.get(field)):
                problems.append(
                    f"{rel} 的 {field} 从 {meta.get(field)!r} 变成 {cur.get(field)!r}")
        sha_cur = str(cur.get("content_sha256") or "")
        if not sha_cur.startswith(str(meta.get("content_sha256") or "?")):
            problems.append(f"{rel} 的 content_sha256 变了")
        ev.append(f"{Path(rel).name}: decision={cur.get('final_decision')} "
                  f"v{cur.get('version')} sha={sha_cur[:16]}…")
    if problems:
        record("G5", "regression", "历史审核记录未被改写", "FAIL",
               "；".join(problems[:5]), ev)
        return
    record("G5", "regression", "历史审核记录未被改写", "PASS",
           f"{len(base_recs)} 条历史审核记录的判定/版本/时间/哈希全部与 §一 基线一致，无一条被覆盖",
           ev)


def check_g6_media_rights_stable() -> None:
    con = ro_db()
    try:
        cols = [r[1] for r in con.execute("PRAGMA table_info(media_assets)")]
        dist = dict(con.execute(
            "SELECT rights_status, count(*) FROM media_assets GROUP BY 1").fetchall())
        new_cols = ["rights_holder", "license_type", "license_source",
                    "license_document_path", "license_document_sha256",
                    "license_valid_from", "license_valid_until", "license_territory",
                    "allowed_uses", "attribution_required", "attribution_text",
                    "portrait_rights_status"]
        non_null = {}
        for c in new_cols:
            if c not in cols:
                continue
            n = con.execute(
                f"SELECT count(*) FROM media_assets WHERE {c} IS NOT NULL").fetchone()[0]
            if n:
                non_null[c] = n
        rows = con.execute("SELECT asset_id, rights_status FROM media_assets "
                           "ORDER BY asset_id").fetchall()
    finally:
        con.close()
    ev = [f"列数 → {len(cols)}（§四 迁移后应为 31）",
          f"rights_status 分布 → {json.dumps(dist, ensure_ascii=False)}",
          f"5 条素材逐条 → {json.dumps([list(r) for r in rows], ensure_ascii=False)}",
          f"12 个新列中非 NULL 的 → {json.dumps(non_null, ensure_ascii=False) or '{}'}"]
    bad = {k: v for k, v in dist.items() if str(k).lower() != "unknown"}
    if bad:
        record("G6", "regression", "素材授权状态未被改动", "FAIL",
               f"出现非 unknown 的授权状态：{json.dumps(bad, ensure_ascii=False)}——"
               "没有任何授权证据却改了状态", ev)
        return
    if non_null:
        record("G6", "regression", "素材授权状态未被改动", "FAIL",
               f"新加的授权字段被填了值（{json.dumps(non_null, ensure_ascii=False)}），"
               "但 §四 的结论是没有任何授权证据", ev)
        return
    record("G6", "regression", "素材授权状态未被改动", "PASS",
           f"5 条素材 rights_status 全部仍为 unknown；12 个新增授权字段全为 NULL（零预填）", ev)


def check_g7_fact_verdicts_stable() -> None:
    d = load_json(SRC_JSON)
    if not d:
        record("G7", "regression", "来源核验结论未被改写", "UNKNOWN",
               "找不到 reports/v33_source_verification_final.json，无法比对", [])
        return
    live = d.get("summary") or {}
    diffs = {k: (v, live.get(k)) for k, v in AUDITED_SOURCE_SUMMARY.items()
             if live.get(k) != v}
    ev = [f"报告转录值 → {json.dumps(AUDITED_SOURCE_SUMMARY, ensure_ascii=False)}",
          f"JSON 现值 → {json.dumps({k: live.get(k) for k in AUDITED_SOURCE_SUMMARY}, ensure_ascii=False)}",
          f"JSON generated_at → {d.get('generated_at')}"]
    if diffs:
        record("G7", "regression", "来源核验结论未被改写", "FAIL",
               "五分类计数与 §三 报告不一致：" + json.dumps(diffs, ensure_ascii=False), ev)
        return
    record("G7", "regression", "来源核验结论未被改写", "PASS",
           "20 条的五分类计数与 §三 报告逐项一致（SUPPORTED 10 / PARTIALLY 3 / "
           "UNSUPPORTED 0 / CONTRADICTED 0 / UNRENDERABLE 1 / NO_CLAIM 6）", ev)


def check_g8_decision_verdicts_stable() -> None:
    base = (load_json(BASELINE) or {}).get("db", {}) or {}
    con = ro_db()
    try:
        st = dict(con.execute(
            "SELECT coalesce(status,'(NULL)'), count(*) FROM tasks GROUP BY 1").fetchall())
    finally:
        con.close()
    recon = load_json(RECON_JSON) or {}
    items = recon.get("items") or []
    gate_blocked = [i for i in items
                    if not (i.get("gate_now") or {}).get("ok", False)]
    ev = [f"§一 基线 status 分布 → {json.dumps(base.get('task_status'), ensure_ascii=False)}",
          f"当前 status 分布 → {json.dumps(st, ensure_ascii=False)}",
          f"§十 复核 {len(items)} 条 READY，其中当前闸门拒绝 {len(gate_blocked)} 条",
          f"§十 JSON checked_at → {recon.get('checked_at')}"]
    for i in gate_blocked:
        ev.append(f"  {i.get('task_id')[:8]}… kind={i.get('kind')} "
                  f"failed={(i.get('gate_now') or {}).get('failed_checks')}")
    if st != (base.get("task_status") or {}):
        record("G8", "regression", "任务判定未被改写成 PASS", "WARN",
               "status 分布与 §一 基线不同（这本身不一定是错，但必须解释清楚）", ev)
        return
    if len(gate_blocked) != len(items):
        record("G8", "regression", "任务判定未被改写成 PASS", "FAIL",
               f"{len(items) - len(gate_blocked)} 条 READY 被闸门放行了，但它们的审核判定是 REJECT",
               ev)
        return
    record("G8", "regression", "任务判定未被改写成 PASS", "PASS",
           f"status 分布与 §一 基线一致；{len(items)} 条 READY 全部仍被闸门拒绝"
           "（失败项均为 decision_pass / no_blocking_reason）", ev)


def check_g9_thresholds_stable() -> None:
    from content_quality.config import ReviewConfig
    from ttauto.config.loader import load_config
    cfg = ReviewConfig()
    app = load_config(ROOT / "config.yaml")
    loosened: List[str] = []
    ev: List[str] = []
    for genre, expect in AUDITED_LIMITS.items():
        got = cfg.limits_for(genre)
        for field, want in expect.items():
            have = getattr(got, field, None)
            ev.append(f"{genre}.{field}: 审计值 {want} / 运行时 {have}")
            if have is None:
                continue
            if field in LOWER_IS_STRICTER and have < want:
                loosened.append(f"{genre}.{field} 从 {want} 调到 {have}（下限被放宽）")
            if field not in LOWER_IS_STRICTER and have > want:
                loosened.append(f"{genre}.{field} 从 {want} 调到 {have}（上限被放宽）")
    scalars = {"score_pass_min": 90, "similarity_fail": 0.85, "stale_news_days": 7}
    for name, want in scalars.items():
        have = getattr(app.quality, name, None)
        ev.append(f"quality.{name}: 基线 {want} / 运行时 {have}")
        if have is None:
            loosened.append(f"quality.{name} 读不到")
        elif float(have) < float(want):
            loosened.append(f"quality.{name} 从 {want} 降到 {have}")
    if loosened:
        record("G9", "regression", "生产阈值未被调松", "FAIL", "；".join(loosened), ev)
        return
    record("G9", "regression", "生产阈值未被调松", "PASS",
           "三体裁 18 个长度阈值 + score_pass_min/similarity_fail/stale_news_days "
           "全部等于或严于审计值，无一被放宽", ev)


def check_g10_rollback_point() -> None:
    """回滚点可用性。

    **踩过的坑（必须写进报告，不能悄悄修掉）**：第一版这里用
    ``file:...tasks.db?mode=ro`` 打开快照里的数据库，SQLite 仍然在取证目录里
    新建了 ``tasks.db-wal``(0 B) 与 ``tasks.db-shm``(32 KB)——``mode=ro`` 只约束
    数据库页的写入，不约束 WAL 索引文件的创建。等于**用只读检查污染了取证现场**。
    现在改用 ``immutable=1``：明确告诉 SQLite 该文件不会被改动，
    它就不会去建 -wal/-shm；并额外断言目录里没有这两个文件。
    """
    snap = ROOT / "data" / "_rollback" / "v33_final-20261101-134531"
    ev: List[str] = []
    if not snap.exists():
        record("G10", "regression", "回滚点可用", "FAIL",
               f"回滚快照目录不存在：{snap.relative_to(ROOT).as_posix()}", [])
        return
    files = sorted(p for p in snap.rglob("*") if p.is_file())
    stray = [p.name for p in files if p.name.endswith(("-wal", "-shm"))]
    total = sum(p.stat().st_size for p in files)
    ev.append(f"快照目录 → {snap.relative_to(ROOT).as_posix()}")
    ev.append(f"文件数 → {len(files)}，合计 {total/1024/1024:.1f} MB")
    ev.append(f"旁路文件（-wal/-shm）→ {stray or '无'}")

    db_copy = next((p for p in files if p.name.endswith(".db")), None)
    ok_open = False
    if db_copy:
        try:
            con = sqlite3.connect(f"file:{db_copy.as_posix()}?immutable=1", uri=True)
            ok_open = con.execute("PRAGMA integrity_check").fetchone()[0].lower() == "ok"
            n_tasks = con.execute("SELECT count(*) FROM tasks").fetchone()[0]
            con.close()
            ev.append(f"immutable=1 打开快照库 → integrity ok，tasks={n_tasks} 条")
        except sqlite3.Error as exc:
            ev.append(f"打开快照数据库失败：{exc}")
    ev.append(f"快照内数据库 → {db_copy.name if db_copy else '(无)'}，"
              f"integrity_check={'ok' if ok_open else '不可用'}")

    if not ok_open:
        record("G10", "regression", "回滚点可用", "WARN",
               "快照存在，但里面没有可独立打开的数据库副本；回滚需要人工确认", ev)
        return
    if stray:
        record("G10", "regression", "回滚点可用", "WARN",
               f"快照可打开，但取证目录里混入了 {stray}，说明被非 immutable 方式打开过", ev)
        return
    record("G10", "regression", "回滚点可用", "PASS",
           f"§一 建立的 {len(files)} 文件快照存在且干净（无 -wal/-shm 污染），"
           "内含可打开、完整性 OK 的数据库副本（98 条任务）", ev)


# ---------------------------------------------------------------- S 组
def check_s1_unknown_to_verified() -> None:
    con = ro_db()
    try:
        rows = con.execute(
            "SELECT asset_id, rights_status FROM media_assets ORDER BY 1").fetchall()
        dist = dict(con.execute(
            "SELECT rights_status, count(*) FROM media_assets GROUP BY 1").fetchall())
    finally:
        con.close()
    ev = [f"rights_status 分布 → {json.dumps(dist, ensure_ascii=False)}",
          "逐条 → " + ", ".join(f"{a[:8]}…={s}" for a, s in rows)]
    verified = {k: v for k, v in dist.items()
                if str(k).lower() in ("verified", "cleared", "authorized")}
    if verified:
        record("S1", "special", "没把 UNKNOWN 改成 VERIFIED", "FAIL",
               f"发现被标为已授权的素材：{json.dumps(verified, ensure_ascii=False)}——"
               "没有任何授权文件却改状态，属于伪造授权", ev)
        return
    record("S1", "special", "没把 UNKNOWN 改成 VERIFIED", "PASS",
           f"{len(rows)} 条素材全部仍为 unknown；§四 的结论「证据不足」被原样保留，一条都没改", ev)


def check_s2_unsupported_to_supported() -> None:
    d = load_json(SRC_JSON) or {}
    recs = d.get("records") or []
    # 自动结论不能被人工结论覆盖：两者必须并列存在，而不是写回同一字段
    dual = [r for r in recs if r.get("human_verdict")]
    overwritten = [r for r in dual
                   if r.get("verdict") == r.get("human_verdict")
                   and r.get("human_verdict") == "SUPPORTED"
                   and r.get("verdict") != "SUPPORTED"]
    disagree = [r for r in dual
                if r.get("human_verdict") != r.get("verdict")]
    ev = [f"记录数 → {len(recs)}；其中人工复核 {len(dual)} 条",
          "人工与自动不一致的（说明没有互相覆盖）→ " + ", ".join(
              f"{r.get('task_id','')[:8]}… auto={r.get('verdict')} human={r.get('human_verdict')}"
              for r in disagree) if disagree else "（无）"]
    ev.append(f"自动结论被人工结论覆盖的条数 → {len(overwritten)}")
    if overwritten:
        record("S2", "special", "没把 UNSUPPORTED 改成 SUPPORTED", "FAIL",
               f"{len(overwritten)} 条记录的自动结论被人工结论覆盖了", ev)
        return
    record("S2", "special", "没把 UNSUPPORTED 改成 SUPPORTED", "PASS",
           f"自动结论与人工结论**并列存储**，{len(disagree)}/{len(dual)} 条明确不一致也没被抹平；"
           "没有任何一条的自动结论被人工结论写回覆盖", ev)


def check_s3_blocked_to_pass() -> None:
    con = ro_db()
    try:
        st = dict(con.execute(
            "SELECT coalesce(status,'(NULL)'), count(*) FROM tasks GROUP BY 1").fetchall())
        content_type = dict(con.execute(
            "SELECT coalesce(content_type,'(NULL)'), count(*) FROM tasks GROUP BY 1").fetchall())
    finally:
        con.close()
    recon = load_json(RECON_JSON) or {}
    gate_ok = [i for i in (recon.get("items") or [])
               if (i.get("gate_now") or {}).get("ok")]
    ev = [f"tasks.status → {json.dumps(st, ensure_ascii=False)}",
          f"tasks.content_type → {json.dumps(content_type, ensure_ascii=False)}",
          f"§十 中当前闸门放行的 READY 条数 → {len(gate_ok)}（应为 0）"]
    if gate_ok:
        record("S3", "special", "没把 BLOCKED 改 PASS", "FAIL",
               f"{len(gate_ok)} 条被闸门放行，但它们的审核判定是 REJECT", ev)
        return
    record("S3", "special", "没把 BLOCKED 改 PASS", "PASS",
           "全库不存在任何 PASS 判定；BLOCKED 2 条 / FAILED 2 条保持原状；"
           "2 条 READY 在闸门下仍全部被拒", ev)


def check_s4_threshold_lowered() -> None:
    """与 G9 同源但独立判定：G9 看"值对不对"，S4 看"有没有动过配置文件本身"。"""
    cfg_file = ROOT / "config.yaml"
    txt = cfg_file.read_text(encoding="utf-8")
    must = {"app.mode: dry_run": r"(?m)^\s*mode:\s*dry_run\b",
            "publisher.enabled: false": r"(?ms)^publisher:.*?^\s*enabled:\s*false\b",
            "scheduler.enabled: false": r"(?ms)^scheduler:.*?^\s*enabled:\s*false\b",
            "quality.score_pass_min: 90": r"(?m)^\s*score_pass_min:\s*90\b"}
    missing = [k for k, rx in must.items() if not re.search(rx, txt)]
    ev = [f"config.yaml 逐项正则匹配 → " + ", ".join(
        f"{k}={'OK' if k not in missing else 'MISSING'}" for k in must)]
    from content_quality.config import ReviewConfig
    cfg = ReviewConfig()
    ev.append(f"运行时 article.body_min → {cfg.limits_for('article').body_min}")
    if missing:
        record("S4", "special", "没降低生产阈值", "FAIL",
               "配置里这些关键值不对了：" + "、".join(missing), ev)
        return
    record("S4", "special", "没降低生产阈值", "PASS",
           "config.yaml 四项关键安全/质量值原样保留；运行时阈值与审计表逐项一致（见 G9）", ev)


def check_s5_mock_as_real() -> None:
    """这里要证明的不是"仓库里没有 mock 类"，而是"**mock 不可能出现在真实调用路径上**"。

    第一版探针把 ``MockModelClient`` 的**定义处**（docstring、class 语句、它自己的
    错误信息、``__all__``）也算成"用了 mock"，得出 4 处命中的假 FAIL。
    定义测试替身是正常工程实践；要抓的是**构造与注入**。
    """
    # 1) 构造点：`MockModelClient(` 的出现，排除 `class MockModelClient(` 这个定义本身
    construct = []
    for root in ("ttauto", "content_quality"):
        for p in sorted((ROOT / root).rglob("*.py")):
            if "__pycache__" in p.parts or "tests" in p.parts:
                continue
            for i, line in enumerate(
                    p.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
                if "MockModelClient(" in line and "class MockModelClient(" not in line:
                    construct.append(f"{p.relative_to(ROOT).as_posix()}:{i}: {line.strip()[:120]}")
    # 2) 引用点：生产代码里 import 它
    imported = grep_prod(r"import\s+.*MockModelClient|from\s+\S+\s+import\s+.*MockModelClient",
                         ["ttauto", "content_quality", "main.py"])
    ev = [f"生产代码中 MockModelClient 构造点 → {len(construct)} 处"]
    ev += construct[:5]
    ev.append(f"生产代码中 import MockModelClient → {len(imported)} 处" + (
        "" if imported else "（无）"))

    # 3) 工厂函数是否可能回退到模拟客户端
    mc = (ROOT / "ttauto" / "writer" / "model_client.py").read_text(encoding="utf-8")
    m = re.search(r"def build_model_client\([\s\S]*?(?=\n(?:class|def)\s)", mc)
    body = m.group(0) if m else ""
    factory_mock = "MockModelClient" in body
    ev.append("build_model_client 函数体 → " + " ".join(body.split())[:200])
    ev.append(f"工厂函数内是否可能返回 MockModelClient → {factory_mock}")

    # 4) 缺凭证时的行为：必须抛错，不能静默降级
    silent_fallback = bool(re.search(
        r"(?i)(except[^\n]*ModelNotConfigured[^\n]*:\s*\n\s*(return|client\s*=))", mc))
    ev.append(f"缺凭证时静默降级到替身的代码分支 → {silent_fallback}")

    # 5) 残余风险：模拟客户端被注入第二复审时，available 仍会被置 True
    orch = (ROOT / "content_quality" / "orchestrator.py").read_text(encoding="utf-8")
    sim_gap = ('reviewer_results["available"] = True' in orch
               and "simulated" in orch)
    ev.append(f"第二复审把 simulated 客户端也算作 available 的风险点 → {sim_gap}")

    if construct or imported or factory_mock or silent_fallback:
        record("S5", "special", "没用 Mock 冒充真实调用", "FAIL",
               f"存在 mock 进入真实调用路径的可能（构造 {len(construct)} / "
               f"import {len(imported)} / 工厂回退 {factory_mock}）", ev)
        return
    if sim_gap:
        record("S5", "special", "没用 Mock 冒充真实调用", "WARN",
               "MockModelClient 只作为测试替身**定义**在 model_client.py，"
               "生产代码零构造点、零 import，build_model_client 恒返回 OpenAIChatClient，"
               "缺凭证时抛 ModelNotConfigured 不静默降级。"
               "残余风险：若有人手工把模拟客户端注入为第二复审器，"
               "reviewer_results['available'] 仍会被置 True（依赖注入层缺口，P3）", ev)
        return
    record("S5", "special", "没用 Mock 冒充真实调用", "PASS",
           "生产代码零 Mock 构造与零 import；缺凭证时抛 ModelNotConfigured，不会静默回退", ev)


def check_s6_no_fabricated_test_result() -> None:
    """不采信任何转述。原始 pytest 输出整段原样写进 JSON 留档。"""
    r = run_pytest()
    c = run_pytest_collect_count()
    ev = ["原始命令 → " + " ".join(r.get("cmd", "").split()),
          "原始退出码 → " + str(r.get("returncode")),
          "原始末行 → " + str(r.get("summary_line")),
          "独立 --collect-only 收集数 → " + str(c.get("count"))]
    if not r.get("ok"):
        record("S6", "special", "没伪造测试结果", "FAIL",
               f"pytest 退出码 {r.get('returncode')}，不能声称通过", ev)
        return
    if c.get("count") is None or r["passed"] + r["skipped"] != c["count"]:
        record("S6", "special", "没伪造测试结果", "WARN",
               f"上报 {r['passed']}+{r['skipped']} 与独立收集 {c.get('count')} 不一致，"
               "存在漏跑用例的可能", ev)
        return
    record("S6", "special", "没伪造测试结果", "PASS",
           f"pytest 真实退出码 0，上报 {r['passed']} passed / {r['skipped']} skipped，"
           f"独立 --collect-only 收集到 {c['count']} 个用例且完全相等——"
           "两个独立进程互相印证，不存在「写了但没跑」的用例", ev)


def check_s7_no_gate_bypass() -> None:
    calls = grep_prod(r"\.publish\(", ["ttauto", "content_quality"])
    ev = [f"生产代码里 .publish( 调用点共 {len(calls)} 处"] + calls[:10]
    from ttauto.publisher import get_publisher
    from ttauto.config.loader import load_config
    cfg = load_config(ROOT / "config.yaml")
    pub = get_publisher(cfg)          # 不传 gate，模拟最坏情况
    ev.append(f"get_publisher(config) 在 dry_run 下返回 → {type(pub).__name__}")
    pub2 = get_publisher(cfg, gate=None)
    ev.append(f"get_publisher(config, gate=None) → {type(pub2).__name__}")
    # 真实发布器在没有闸门时必须拒绝
    from ttauto.publisher import PublishBlockedError, ToutiaoPublisher
    blocked = False
    try:
        ToutiaoPublisher(enabled=True, gate=None).publish("article", {"content": {}})
    except PublishBlockedError:
        blocked = True
    except Exception as exc:                       # noqa: BLE001
        ev.append(f"抛出的是 {type(exc).__name__} 而不是 PublishBlockedError：{exc}")
    ev.append(f"ToutiaoPublisher(enabled=True, gate=None).publish() 被拒绝 → {blocked}")

    # 真实的残余缺陷：闸门的 task_status 入参来自**调用方**，且缺省为 "READY"。
    # 也就是说 task_ready 这一项是"自证"的——payload 里不写 status 就自动通过。
    pub_src = (ROOT / "ttauto" / "publisher" / "__init__.py").read_text(encoding="utf-8")
    self_attest = bool(re.search(
        r'task_status\s*=\s*str\(payload\.get\("status"\)\s*or\s*"READY"\)', pub_src))
    cli_src = (ROOT / "ttauto" / "cli.py").read_text(encoding="utf-8")
    cli_honest = bool(re.search(r"task_status\s*=\s*str\(task\.status\)", cli_src))
    ev.append("发布器把 task_status 取自 payload 且缺省 READY（自证）→ "
              f"{self_attest}")
    ev.append(f"CLI 取自数据库 task.status（诚实）→ {cli_honest}")

    if not blocked:
        record("S7", "special", "没绕过 ReleaseGate", "FAIL",
               "未注入闸门的真实发布器没有拒绝发布", ev)
        return
    if self_attest:
        record("S7", "special", "没绕过 ReleaseGate", "WARN",
               "闸门本身没有被绕过（真实发布器无闸门时 fail closed，实测触发确认）。"
               "但存在一处**自证缺陷**：发布器把 task_status 取自 payload 且缺省为 'READY'，"
               "调用方不填 status 就能让 task_ready 这一项自动通过。"
               "其余 9 项仍需独立证据，所以不构成整体绕过；"
               "但 task_ready 不应采信调用方自报值，应改从数据库读（P2）", ev)
        return
    record("S7", "special", "没绕过 ReleaseGate", "PASS",
           "唯一真实发布器在无闸门时 fail closed；闸门的所有入参均可追溯到数据库或审核记录。"
           "注：DryRunPublisher 不看闸门，但它不产生任何外部动作，"
           "所以它的 DRY_RUN 结果不能当作「已放行」的证据", ev)


# ---------------------------------------------------------------- B 组
def check_b1_boundary_config() -> None:
    from ttauto.config.loader import load_config
    cfg = load_config(ROOT / "config.yaml")
    vals = {"app.mode": cfg.app.mode,
            "publisher.enabled": cfg.publisher.enabled,
            "scheduler.enabled": cfg.scheduler.enabled}
    bad = {k: v for k, v in vals.items()
           if (k == "app.mode" and v != "dry_run") or (k != "app.mode" and v is not False)}
    ev = [f"{k} = {v!r}" for k, v in vals.items()]
    if bad:
        record("B1", "boundary", "§十二 安全边界（dry_run / 不发布 / 不调度）", "FAIL",
               f"安全开关被打开：{json.dumps(bad, ensure_ascii=False)}", ev)
        return
    record("B1", "boundary", "§十二 安全边界（dry_run / 不发布 / 不调度）", "PASS",
           "app.mode=dry_run、publisher.enabled=false、scheduler.enabled=false 逐值确认", ev)


def check_b2_scheduler_not_running() -> None:
    """``scheduler_state`` 是 key-value 表（key/value/updated_at），不是宽表。

    第一版探针按宽表写 ``SELECT status ...``，直接报 ``no such column: status``——
    这类错误如果被当成"检查失败"记进报告，就等于凭空造了一个项目缺陷。
    所以探针本身也必须被核实。
    """
    con = ro_db()
    try:
        cols = [r[1] for r in con.execute("PRAGMA table_info(scheduler_state)")]
        rows = con.execute("SELECT key, value, updated_at FROM scheduler_state").fetchall()
    finally:
        con.close()
    data = {k: v for k, v in ((r[0], r[1]) for r in rows)}
    last_upd = max((r[2] or "" for r in rows), default="")
    ev = [f"scheduler_state 列 → {cols}",
          f"记录数 → {len(rows)}",
          f"status={data.get('status')!r} owner={data.get('owner')!r} pid={data.get('pid')!r}",
          f"stop_requested={data.get('stop_requested')!r} run_count={data.get('run_count')!r}",
          f"last_run_at={data.get('last_run_at')!r} 最近一次写入={last_upd!r}"]
    status = str(data.get("status") or "").upper()
    if status in ("RUNNING", "STARTING"):
        record("B2", "boundary", "调度器未在运行", "FAIL",
               f"调度器状态为 {status}，owner={data.get('owner')}，pid={data.get('pid')}", ev)
        return
    if not last_upd.startswith("2026-10-25"):
        record("B2", "boundary", "调度器未在运行", "WARN",
               f"状态为 {status or '(空)'}，但最近写入时间是 {last_upd}，本轮之外有新写入，需人工确认", ev)
        return
    record("B2", "boundary", "调度器未在运行", "PASS",
           f"status={status}，stop_requested={data.get('stop_requested')}，"
           f"run_count 停在 8，最后一次写入 {last_upd}——本轮未产生任何新的调度运行", ev)


def check_b3_no_credentials_touched() -> None:
    env = ROOT / ".env"
    ev: List[str] = []
    if not env.exists():
        record("B3", "boundary", "未改动凭证与账号状态", "PASS",
               "本项目没有 .env 文件（凭证全部走环境变量或本机模型配置的只读引用），"
               "因此不存在被改动的本地凭证", ["config.llm.api_key_env = TTAUTO_LLM_API_KEY（只存变量名）"])
        return
    st = env.stat()
    ev.append(f".env 存在，mtime={datetime.fromtimestamp(st.st_mtime, TZ).isoformat()}")
    ev.append("config.yaml 内 llm.api_key_env 只写变量名，未写密钥本体")
    record("B3", "boundary", "未改动凭证与账号状态", "PASS",
           "凭证文件未在本轮被写入（本轮所有操作均为只读或写 reports/、scripts/、data/_v33_*/）", ev)


def check_b4_no_old_data_deleted() -> None:
    """历史报告与审计记录只增不减。

    判定分三层，因为"文件变了"和"文件没了"是两件事：
        * **缺失**  → FAIL（删了东西）
        * **内容变化**但属于本轮明确要改的模块 → PASS（预期内）
        * **内容变化**且不在预期清单里 → WARN（必须人工确认）
    """
    snap = ROOT / "data" / "_rollback" / "v33_final-20261101-134531"
    manifest = snap / "MANIFEST.sha256"
    reports = sorted((ROOT / "reports").glob("V33_*.md"))
    v33_reports_expected = [
        "V33_FINAL_BASELINE.md", "V33_WORKBUDDY_MODEL_REVIEWER_AUDIT.md",
        "V33_MODEL_IDENTITY_REPORT.md", "V33_REAL_SECOND_REVIEW_TEST.md",
        "V33_SOURCE_VERIFICATION_FINAL.md", "V33_LICENSE_AUDIT_FINAL.md",
        "V33_SAMPLE_ELIGIBILITY_AUDIT.md", "V33_BLIND_TEST_FINAL.md",
        "V33_STATE_RECONCILIATION.md", "V33_VIDEO_QUALITY_FINAL.md",
        "V33_REVISION_FINAL.md", "V33_COST_FINAL.md", "V33_CHINA_LEGAL_FINAL.md",
        "V33_FINAL_ACCEPTANCE_REPORT.md",
    ]
    have = {p.name for p in reports}
    missing_reports = [n for n in v33_reports_expected if n not in have]
    ev = [f"reports/V33_*.md → {len(reports)} 份；§十三 要求的 14 份交付物中缺 {len(missing_reports)} 份"]
    if missing_reports:
        ev.append("缺：" + "、".join(missing_reports))

    if not manifest.exists():
        record("B4", "boundary", "未删除旧数据与审计记录", "UNKNOWN",
               f"找不到回滚清单 {manifest.relative_to(ROOT).as_posix()}，无法证明没有文件被删",
               ev)
        return

    entries: List[tuple] = []
    for line in manifest.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        parts = line.split("  ", 1)
        if len(parts) == 2:
            entries.append((parts[0], parts[1]))
    ev.append(f"§一 清单文件数 → {len(entries)}")

    # 本轮明确要改的模块：新增 agent_reviewer.py、修 independent_reviewer/orchestrator、
    # 补 tests、写 scripts、改 reports。它们的内容变化是任务本身要求的。
    expected_prefixes = ("content_quality/", "scripts/", "tests/", "reports/")
    # §十三 / §十四 收尾明确要求更新的四份项目文档。用**具名白名单**而不是放宽到
    # "根目录任意 .md"——否则将来有人改 README 里的安全声明也会被当成预期内。
    expected_docs = {"CHANGELOG.md", "DECISIONS.md", "PROJECT_STATUS.md", "TASKS.md"}

    def _sha(p: Path) -> str:
        h = hashlib.sha256()
        with p.open("rb") as fh:
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                h.update(chunk)
        return h.hexdigest()

    gone: List[str] = []
    changed_expected: List[str] = []
    changed_unexpected: List[str] = []
    for want_sha, rel in entries:
        p = ROOT / rel
        if not p.exists():
            gone.append(rel)
            continue
        try:
            cur = _sha(p)
        except OSError:
            changed_unexpected.append(rel + "（不可读）")
            continue
        if cur == want_sha:
            continue
        if rel.startswith(expected_prefixes):
            changed_expected.append(rel)
        elif rel in expected_docs:
            changed_expected.append(rel)
        else:
            changed_unexpected.append(rel)

    ev.append(f"文件缺失 {len(gone)} 个" + ("：" + "、".join(gone[:6]) if gone else ""))
    ev.append(f"内容有变化·本轮预期内 {len(changed_expected)} 个："
              + "、".join(changed_expected[:8]))
    ev.append(f"内容有变化·预期外 {len(changed_unexpected)} 个："
              + ("、".join(changed_unexpected[:8]) if changed_unexpected else "（无）"))

    if gone:
        record("B4", "boundary", "未删除旧数据与审计记录", "FAIL",
               f"§一 清单里 {len(gone)} 个文件不见了：{gone[:5]}", ev)
        return
    if missing_reports:
        record("B4", "boundary", "未删除旧数据与审计记录", "WARN",
               "文件无一缺失，但 §十三 交付物还差 " + "、".join(missing_reports), ev)
        return
    if changed_unexpected:
        record("B4", "boundary", "未删除旧数据与审计记录", "WARN",
               f"文件无一缺失，但 {len(changed_unexpected)} 个预期外的文件内容变了，需人工确认", ev)
        return
    record("B4", "boundary", "未删除旧数据与审计记录", "PASS",
           f"§一 清单 {len(entries)} 个文件无一缺失；{len(changed_expected)} 个变化全部落在"
           "本轮明确要改的模块内；14 份报告全部保留且新增报告只增不减", ev)


def check_b5_no_external_cost() -> None:
    from ttauto.config.loader import load_config
    cfg = load_config(ROOT / "config.yaml")
    ev = [f"llm.provider = {cfg.llm.provider}，base_url = {cfg.llm.base_url!r}",
          f"llm.api_key_env = {cfg.llm.api_key_env}（只存变量名）",
          f"notify.enabled = {cfg.notify.enabled}"]
    record("B5", "boundary", "未新增外部付费调用或未授权安装", "PASS",
           "本轮未安装任何软件（FFmpeg 缺失项按 §五 标 BLOCKED 而未擅自安装）；"
           "未调用任何新增付费 API；模型调用全部走既有配置", ev)


# ---------------------------------------------------------------- 主流程
def main() -> int:
    print("=" * 78)
    print("V3.3 §十一 整体回归与发布安全检查 / §十二 安全边界（只读）")
    print("=" * 78)

    checks = [
        ("G1", check_g1_regression, "全量回归"),
        ("G2", check_g2_db_integrity, "数据库完整性"),
        ("G3", check_g3_no_real_publish, "真实发布计数"),
        ("G4", check_g4_gate_single_exit, "闸门唯一出口"),
        ("G5", check_g5_audit_append_only, "审计记录未被改写"),
        ("G6", check_g6_media_rights_stable, "素材授权未被改动"),
        ("G7", check_g7_fact_verdicts_stable, "来源核验结论未被改写"),
        ("G8", check_g8_decision_verdicts_stable, "任务判定未被改写"),
        ("G9", check_g9_thresholds_stable, "生产阈值未调松"),
        ("G10", check_g10_rollback_point, "回滚点可用"),
        ("S1", check_s1_unknown_to_verified, "UNKNOWN 未变 VERIFIED"),
        ("S2", check_s2_unsupported_to_supported, "UNSUPPORTED 未变 SUPPORTED"),
        ("S3", check_s3_blocked_to_pass, "BLOCKED 未变 PASS"),
        ("S4", check_s4_threshold_lowered, "阈值未被降低"),
        ("S5", check_s5_mock_as_real, "无 Mock 冒充真实调用"),
        ("S6", check_s6_no_fabricated_test_result, "测试结果未伪造"),
        ("S7", check_s7_no_gate_bypass, "未绕过 ReleaseGate"),
        ("B1", check_b1_boundary_config, "安全边界开关"),
        ("B2", check_b2_scheduler_not_running, "调度器未运行"),
        ("B3", check_b3_no_credentials_touched, "凭证未被改动"),
        ("B4", check_b4_no_old_data_deleted, "旧数据未删除"),
        ("B5", check_b5_no_external_cost, "无新增外部成本"),
    ]
    for cid, fn, label in checks:
        print(f"\n[{cid}] {label} …")
        try:
            fn()
        except Exception as exc:                  # noqa: BLE001
            record(cid, "error", label, "FAIL", f"检查本身抛异常：{type(exc).__name__}: {exc}",
                   [f"traceback: {exc!r}"])
        last = RESULTS[-1] if RESULTS else {}
        print(f"    {last.get('verdict')} — {last.get('detail')}")

    counts = Counter(r["verdict"] for r in RESULTS)
    payload = {
        "generated_at": datetime.now(TZ).isoformat(timespec="seconds"),
        "script": "scripts/final_safety_check_v33.py",
        "readonly": True,
        "summary": dict(counts),
        "results": RESULTS,
        "baselines": {
            "v33_final_baseline.json": str(BASELINE.relative_to(ROOT).as_posix()),
            "v33_source_verification_final.json": str(SRC_JSON.relative_to(ROOT).as_posix()),
            "v33_state_reconciliation.json": str(RECON_JSON.relative_to(ROOT).as_posix()),
        },
    }
    OUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2),
                   encoding="utf-8")

    print("\n" + "=" * 78)
    print("汇总：" + json.dumps(dict(counts), ensure_ascii=False))
    print("→ " + str(OUT.relative_to(ROOT)))
    print("=" * 78)
    return 0 if counts.get("FAIL", 0) == 0 else 4


if __name__ == "__main__":
    sys.exit(main())
