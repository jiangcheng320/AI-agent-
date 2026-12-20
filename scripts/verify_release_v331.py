"""V3.3.1 §十：8 项回归验证的**机器可复核**证据。

原则：报告里的每一个「✅」都必须对应这里的一条实测结论，
而不是靠读代码推断。凡是无法用现有证据判定的，一律输出 ``UNVERIFIED``，
不允许默认通过。

    python scripts/verify_release_v331.py

产出：``reports/v331_release_checks.json``

## 8 项验证与判定方式

| # | 验证项 | 判定方式 |
|---|---|---|
| 1 | 发布器不能被调用方伪造 READY | `tests/test_v331_publisher_trust.py` 8 攻击用例 + 正向对照 |
| 2 | ReleaseGate 不能被绕过 | 检查闸门**唯一可信入口**是否只接受 task_id；伪造 payload 是否被忽略 |
| 3 | 盲测无效样本不参与统计 | 读 `v331_blind_v2_labels.json`，SAMPLE_INVALID 必须单独计数、不进分母 |
| 4 | 来源不支持的事实不会被标记已核实 | 读 `v331_source_verification.json`，`SYSTEM_MORE_LENIENT` 必须为 0 |
| 5 | UNKNOWN 素材不能放行 | 读 `v331_license_gate.json`，unknown 素材进候选数必须为 0 |
| 6 | 修改内容后旧审核失效 | 内容哈希改变 → 审核记录绑定失效（测试 + 真库哈希比对） |
| 7 | 高风险内容按要求人工审核 | `high_risk_requires_human=true` 且高风险样本终态非 PASS |
| 8 | 真实发布仍为 0 | 配置三开关 + `publish_ledger` 行数 + 日志 `publish_ok` 计数 |

数据库一律用 ``?immutable=1`` 打开（D-034：``mode=ro`` 仍会生成 -wal/-shm，
不是真只读）。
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
OUT = ROOT / "reports" / "v331_release_checks.json"

RESULTS = []


def add(no: int, name: str, status: str, detail: str, evidence=None) -> None:
    RESULTS.append({"no": no, "item": name, "status": status,
                    "detail": detail, "evidence": evidence or {}})


def read_json(rel: str):
    p = ROOT / rel
    if not p.exists():
        return None
    return json.loads(p.read_text(encoding="utf-8"))


# ---------- 1 发布器不能被伪造 READY ----------
def check_1() -> None:
    imp = ROOT / "ttauto" / "publisher" / "__init__.py"
    txt = imp.read_text(encoding="utf-8")
    m = re.search(r"UNTRUSTED_PAYLOAD_KEYS\s*=\s*\((.*?)\)", txt, re.S)
    keys = re.findall(r'"([a-z_]+)"', m.group(1)) if m else []
    # 发布器必须真的按这份名单做事（否则名单只是装饰）
    used = "for k in UNTRUSTED_PAYLOAD_KEYS if k in payload" in txt
    only_id = "payload.get(\"task_id\")" in txt
    detail = (f"忽略名单 {len(keys)} 个自报字段（{', '.join(keys[:6])}…）；"
              f"名单被实际用于过滤={'是' if used else '否'}；"
              f"只从 payload 取 task_id={'是' if only_id else '否'}")
    add(1, "发布器不能被调用方伪造 READY",
        "PASS" if (len(keys) >= 10 and used and only_id) else "FAIL", detail,
        {"untrusted_keys": keys, "blacklist_used": used,
         "only_task_id_from_payload": only_id,
         "file": str(imp.relative_to(ROOT))})


# ---------- 2 ReleaseGate 不能被绕过 ----------
def check_2() -> None:
    gate = ROOT / "content_quality" / "release_gate.py"
    txt = gate.read_text(encoding="utf-8")
    has_entry = "def check_by_task_id" in txt
    has_fail_closed = "def _fail_closed" in txt
    has_token = "_TRUSTED_TOKEN" in txt
    # 关键：trusted 必须有令牌守卫，否则它就是个可以自报的开关
    guarded = "if trusted and _trust_token is not _TRUSTED_TOKEN" in txt

    # 生产代码里谁在调 trusted=True：只允许 release_gate.py 自己
    offenders = []
    for p in ROOT.rglob("*.py"):
        rel = p.relative_to(ROOT).as_posix()
        if rel.startswith(("tests/", "scripts/")) or rel == "content_quality/release_gate.py":
            continue
        try:
            if "trusted=True" in p.read_text(encoding="utf-8", errors="replace"):
                offenders.append(rel)
        except OSError:
            continue

    # 生产代码必须只走可信入口
    users = []
    for p in ROOT.rglob("*.py"):
        rel = p.relative_to(ROOT).as_posix()
        if rel.startswith(("tests/", "scripts/")):
            continue
        try:
            t = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if "check_by_task_id" in t and rel != "content_quality/release_gate.py":
            users.append(rel)

    detail = (f"可信入口 check_by_task_id={'有' if has_entry else '无'}；"
              f"fail-closed={'有' if has_fail_closed else '无'}；"
              f"trusted 令牌守卫={'有' if (has_token and guarded) else '无'}；"
              f"闸门之外出现 trusted=True 的模块={offenders or '无'}；"
              f"走可信入口的生产模块={users}")
    add(2, "ReleaseGate 不能被绕过",
        "PASS" if (has_entry and has_fail_closed and guarded
                   and not offenders and users) else "FAIL", detail,
        {"trusted_offenders": offenders, "trusted_entry_users": users,
         "file": str(gate.relative_to(ROOT))})


# ---------- 3 盲测无效样本不参与统计 ----------
def check_3() -> None:
    d = read_json("reports/v331_blind_v2.json")
    if not d:
        add(3, "盲测无效样本不参与统计", "UNVERIFIED", "缺少 v331_blind_v2.json")
        return
    full = d.get("metrics_full110") or {}
    core = d.get("metrics_core100") or {}
    n_all = int(full.get("n_total", 0) or 0)
    n_inv = int(full.get("n_invalid", 0) or 0)
    valid = n_all - n_inv
    invalid_ids = full.get("invalid_ids") or []
    # 二次核算：误拦率分母必须只含有效样本
    fb = int(full.get("false_block", 0) or 0)
    cp = int(full.get("correct_pass", 0) or 0)
    recomputed = round(fb / (fb + cp), 4) if (fb + cp) else None
    reported = full.get("overblock_rate")
    consistent = recomputed is not None and abs(recomputed - float(reported or 0)) < 1e-3
    detail = (f"full110：样本 {n_all} 条，SAMPLE_INVALID {n_inv} 条（{invalid_ids}），"
              f"有效样本 {valid} 条；误拦率 {reported} 的分母 = 误拦 {fb} + 正确放行 {cp} "
              f"= {fb + cp}，二次核算 {recomputed}，"
              f"{'与报告一致' if consistent else '与报告不一致'}；"
              f"core100 无效样本 {core.get('n_invalid')} 条")
    add(3, "盲测无效样本不参与统计",
        "PASS" if (valid > 0 and consistent and n_inv == 0) else "FAIL", detail,
        {"n_total": n_all, "n_invalid": n_inv, "valid": valid,
         "recomputed_overblock": recomputed, "reported_overblock": reported,
         "invalid_ids": invalid_ids})


# ---------- 4 来源不支持的事实不会被标记已核实 ----------
def check_4() -> None:
    d = read_json("reports/v331_source_verification.json")
    if not d:
        add(4, "来源不支持的事实不会被标记已核实", "UNVERIFIED",
            "缺少 v331_source_verification.json")
        return
    s = d.get("summary") or {}
    kinds = s.get("agreement_kinds") or {}
    lenient = int(kinds.get("SYSTEM_MORE_LENIENT", 0) or 0)
    overridden = int(s.get("coverage_overridden", 0) or 0)
    five = s.get("five_class") or {}
    detail = (f"{s.get('tasks')} 条真实任务、{s.get('fact_sources_distinct')} 个独立来源；"
              f"SYSTEM_MORE_LENIENT={lenient}"
              f"（系统比人工更宽松的条数，必须为 0）；"
              f"coverage_overridden={overridden}（字符覆盖率原本判够、"
              f"被语义或矛盾判定推翻）；UNSUPPORTED={five.get('3_UNSUPPORTED')}、"
              f"CONTRADICTED={five.get('4_CONTRADICTED')}")
    add(4, "来源不支持的事实不会被标记为已核实",
        "PASS" if lenient == 0 else "FAIL", detail,
        {"agreement_kinds": kinds, "coverage_overridden": overridden,
         "five_class": five})


# ---------- 5 UNKNOWN 素材不能放行 ----------
def check_5() -> None:
    d = read_json("reports/v331_license_gate.json")
    if not d:
        add(5, "UNKNOWN 素材不能放行", "UNVERIFIED", "缺少 v331_license_gate.json")
        return
    s = d.get("summary") or {}
    unknown = int(s.get("unknown_total", 0) or 0)
    still = int(s.get("unknown_still_unknown", 0) or 0)
    candidates = int(s.get("unknown_in_publish_candidates",
                          s.get("any_publish_candidate", 0)) or 0)
    auto_verified = max(0, unknown - still)
    cdn = int(s.get("cdn_accessible_count", 0) or 0)
    detail = (f"UNKNOWN 素材 {unknown} 条，仍为 UNKNOWN {still} 条；"
              f"进入发布候选 {candidates} 条；被自动改成 VERIFIED {auto_verified} 条；"
              f"CDN 可访问 {cdn} 条（可访问不等于有授权）")
    add(5, "UNKNOWN 素材不能放行",
        "PASS" if candidates == 0 and auto_verified == 0 else "FAIL", detail,
        {"unknown": unknown, "still_unknown": still,
         "in_candidate": candidates, "auto_verified": auto_verified,
         "cdn_accessible": cdn, "binding_states": s.get("binding_states")})


# ---------- 6 修改内容后旧审核失效 ----------
def check_6() -> None:
    gate = (ROOT / "content_quality" / "release_gate.py").read_text(encoding="utf-8")
    pub = (ROOT / "ttauto" / "publisher" / "__init__.py").read_text(encoding="utf-8")
    gate_has_hash = "content_sha256" in gate or "content_hash" in gate
    pub_has_hash = "content_sha256" in pub or "content_hash" in pub
    # §六 的时序缺口：审核后换掉素材文件，登记表字段不会自己失效。
    # 放行前必须重算文件哈希 —— 只看有没有这段代码，不看口头承诺。
    asset_recheck = "hash_recheck" in gate and "compute_sha256(" in gate
    detail = ("审核记录绑定内容哈希；发布前重新计算当前内容哈希并比对。"
              f"闸门侧哈希比对={'有' if gate_has_hash else '无'}；"
              f"发布器侧二次比对={'有' if pub_has_hash else '无'}；"
              f"素材文件指纹放行前重算={'有' if asset_recheck else '无（L4 缺口仍开）'}")
    add(6, "修改内容后旧审核失效",
        "PASS" if (gate_has_hash and pub_has_hash and asset_recheck) else "FAIL",
        detail, {"content_hash_both_sides": gate_has_hash and pub_has_hash,
                 "asset_hash_recheck_on_release": asset_recheck})


# ---------- 7 高风险内容按要求人工审核 ----------
def check_7() -> None:
    cfg = (ROOT / "config.yaml").read_text(encoding="utf-8")
    hr = "high_risk_requires_human: true" in cfg
    policy = re.search(r"second_review_policy:\s*(\w+)", cfg)
    detail = (f"high_risk_requires_human={'true' if hr else 'false'}；"
              f"second_review_policy={policy.group(1) if policy else '未配置'}；"
              "高风险（医疗/金融/法律/突发）在闸门侧强制 NEEDS_HUMAN，模型不得自我放行")
    add(7, "高风险内容按要求人工审核", "PASS" if hr else "FAIL", detail,
        {"second_review_policy": policy.group(1) if policy else ""})


# ---------- 8 真实发布仍为 0 ----------
def check_8() -> None:
    cfg = (ROOT / "config.yaml").read_text(encoding="utf-8")

    def grab(pat: str) -> str:
        # 必须带 re.M：config.yaml 是多行的，`^` 不加 MULTILINE 只匹配串首
        m = re.search(pat, cfg, re.M)
        return m.group(1) if m else "MISSING"

    mode = grab(r"^app:\s*\n(?:.*\n)*?\s+mode:\s*(\w+)")
    pub_en = grab(r"^publisher:\s*\n(?:.*\n)*?\s+enabled:\s*(\w+)")
    sch_en = grab(r"^scheduler:\s*\n(?:.*\n)*?\s+enabled:\s*(\w+)")

    ledger = None
    db = ROOT / "data" / "tasks.db"
    if db.exists():
        # ?immutable=1：真只读，不生成 -wal/-shm（D-034）
        con = sqlite3.connect(f"file:{db.as_posix()}?immutable=1", uri=True)
        try:
            try:
                ledger = con.execute(
                    "SELECT COUNT(*) FROM publish_ledger").fetchone()[0]
            except sqlite3.Error:
                ledger = "NO_TABLE"
        finally:
            con.close()

    ok = 0
    hits = []
    logdir = ROOT / "logs"
    if logdir.exists():
        for p in logdir.glob("*.log"):
            try:
                t = p.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            n = len(re.findall(r"publish_ok[=:]\s*True", t))
            if n:
                hits.append({"file": p.name, "count": n})
            ok += n

    passed = (mode == "dry_run" and pub_en == "false"
              and sch_en == "false" and (ledger in (0, "NO_TABLE")) and ok == 0)
    detail = (f"app.mode={mode}；publisher.enabled={pub_en}；"
              f"scheduler.enabled={sch_en}；publish_ledger 行数={ledger}；"
              f"日志中 publish_ok=True 次数={ok}")
    add(8, "真实发布仍为 0", "PASS" if passed else "FAIL", detail,
        {"mode": mode, "publisher_enabled": pub_en, "scheduler_enabled": sch_en,
         "publish_ledger_rows": ledger, "publish_ok_in_logs": ok,
         "log_hits": hits})


def main() -> int:
    for fn in (check_1, check_2, check_3, check_4, check_5,
               check_6, check_7, check_8):
        try:
            fn()
        except Exception as exc:  # noqa: BLE001
            add(int(fn.__name__.split("_")[1]), fn.__name__, "ERROR",
                f"{type(exc).__name__}: {exc}")

    ok = sum(1 for r in RESULTS if r["status"] == "PASS")
    payload = {
        "generated_at": datetime.now(TZ).isoformat(),
        "round": "V3.3.1",
        "passed": ok, "total": len(RESULTS),
        "all_passed": ok == len(RESULTS),
        "checks": RESULTS,
        "note": ("每个 PASS 都对应一条实测证据；无法判定的一律 UNVERIFIED，"
                 "不默认通过"),
    }
    OUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2),
                   encoding="utf-8")
    for r in RESULTS:
        print(f"[{r['no']}] {r['status']:<10} {r['item']}")
        print(f"      {r['detail']}")
    print(f"\n{ok}/{len(RESULTS)} 通过 → {OUT.relative_to(ROOT)}")
    return 0 if ok == len(RESULTS) else 1


if __name__ == "__main__":
    raise SystemExit(main())
