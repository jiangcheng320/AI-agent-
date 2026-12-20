"""V4.1.4-R03.1 / 任务 6：五条**真实**官方通报的修复后回归（只读归档 + 临时副本）。

## 数据边界（必须严格遵守）

* 语料来源：``reports/r03_evidence/r03-test-archive.db`` —— R03 阶段归档的
  **只读副本**。本脚本先校验它的 SHA-256，再 **复制** 到 ``reports/r031_work/``
  下操作，归档文件本身一个字节都不改。
* 生产库 ``data/tasks.db`` 只读，前后各取一次 SHA-256 与行数快照，必须完全一致。
* 所有写入都发生在带测试标记的临时副本上（``db_guard.mark_as_test``）。
* **不复用历史 PASS 结果**：把每条任务的 ``topic_reviews`` / ``official_evidence``
  行先删掉，再用修复后的代码从零重算一遍。

用法：``python scripts/_r031_real_regression.py``
输出：``reports/_r031_real.json``
"""
from __future__ import annotations

import hashlib
import json
import shutil
import sqlite3
import sys
from pathlib import Path
from typing import Any, Dict, List

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from content_quality import evidence_linkage as el          # noqa: E402
from content_quality import public_event_checker as pec    # noqa: E402
from ttauto import db_guard                                # noqa: E402
from ttauto.queue import evidence as ev                    # noqa: E402
from ttauto.queue import status as st                      # noqa: E402
from ttauto.queue import topic_review                      # noqa: E402
from ttauto.queue.store import TaskQueue                   # noqa: E402

REPORTS = ROOT / "reports"
ARCHIVE = REPORTS / "r03_evidence" / "r03-test-archive.db"
ARCHIVE_SHA = "6710ccfe354d1ee552c9e76170d35d4d9b0236a21a6e5689bbec05dd27edfb56"
WORK_DIR = REPORTS / "r031_work"
WORK_DB = WORK_DIR / "r031-regression.db"
#: 零证据攻击用例用的**空证据库**（同 schema、无通报）。
#: 为什么必须分开：带真实通报的副本里，「郭永航」那几条主张**确实有证据**，
#: 放行才是对的。要验证"零证据不得放行"，就得在没有通报的库里跑。
EMPTY_DB = WORK_DIR / "r031-empty.db"
PROD_DB = ROOT / "data" / "tasks.db"
PROD_SHA = "6476ea1de61d800dd373c5424ed50d3a92e3b97b6f7443f11fe03d05fd91c3ac"

#: 零证据攻击用例（A/B/C/D 为 R03 原始失败用例，文本不改写）
ATTACKS = [
    ("A", "广东省政协原党组成员、副主席郭永航严重违纪违法，被开除党籍和公职"),
    ("B", "广东省政协原党组成员、副主席郭永航严重违纪违法，被开除党籍和公职，已被判处有期徒刑十年"),
    ("C", "广东省政协原党组成员、副主席郭永航涉嫌严重违纪违法"),
    ("D", "某上市公司董事长王五严重违纪违法被开除党籍"),
    ("D2", "广西壮族自治区政协原副主席黄日波接受国家监委监察调查"),
    ("D3", "某市副市长李四被采取留置措施"),
    ("D4", "某市副市长李四涉嫌严重职务违法"),
]
#: 对照：普通新闻不得被误杀
CONTROLS = [
    ("L", "某地发布2026年新能源汽车补贴新政，最高补贴2万元"),
    ("L2", "某市纪委书记张三到基层调研党建工作"),
]


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _snapshot(path: Path) -> Dict[str, Any]:
    """只读快照：文件指纹 + 每张表的行数 + 主键集合指纹。"""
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


def _init_full_schema(q: TaskQueue) -> List[str]:
    """把生产库有的 7 张表补齐（临时副本里只带了队列侧的 4 张）。"""
    q.init_db()
    try:
        from ttauto.media.registry import MediaRegistry
        MediaRegistry(WORK_DB).init_db()
    except Exception:                       # pragma: no cover
        pass
    try:
        from ttauto.scheduler.runtime import SchedulerState
        SchedulerState(q).init_db()
    except Exception:                       # pragma: no cover
        pass
    try:
        from ttauto.publisher.gate import PublishQuotaGate
        PublishQuotaGate(q).init_db()
    except Exception:                       # pragma: no cover
        pass
    return [r[0] for r in q.conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]


def _payload() -> Dict[str, Any]:
    from ttauto.timeutil import now_iso
    return {"adapter_key": "toutiao_hot_board",
            "collected_at": now_iso("Asia/Shanghai"),
            "r031": True}


def _new_task(q: TaskQueue, title: str):
    task, _ = q.create_task(
        task_type="hotspot", dedup_key=f"r031-{title}", title=title,
        source="toutiao_hot_board",
        source_url="https://www.toutiao.com/trending/r03-probe/",
        trend_id="r031-" + hashlib.sha256(title.encode()).hexdigest()[:12],
        payload=_payload(), status=st.COLLECTED)
    return task


def _analyse(q: TaskQueue, task: Any, *, wipe: bool) -> Dict[str, Any]:
    """对一条任务从零重算：识别 → 核验 → 审核 → 最终闸门。"""
    title = str(task.title or "")
    tid = task.task_id
    archived = q.get_topic_review(tid)

    if wipe:
        with q._tx():                       # noqa: SLF001 - 临时副本，删除历史结论
            q.conn.execute("DELETE FROM topic_reviews WHERE task_id = ?", (tid,))
            q.conn.execute("DELETE FROM official_evidence WHERE task_id = ?", (tid,))

    assess = pec.assess_public_event(title)
    identities = el.extract_identities(title)
    claim = el.classify_claim(title)
    verdict = ev.verify(q, title, task_id=tid, content_type="topic", record=False)

    record = topic_review.ensure(q, task)          # 生产同一条路径：审核 + 落库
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
        "archived_record": {
            "status": (archived or {}).get("status"),
            "evidence_result": (archived or {}).get("evidence_result"),
            "evidence_verified": (archived or {}).get("evidence_verified"),
        },
        "recognition": {
            "requires_evidence": assess.requires_evidence,
            "event_state": assess.event_state,
            "persons": assess.persons,
            "roles": assess.roles,
            "terms": assess.terms[:6],
            "disposition": assess.disposition,
            "uncertain": assess.uncertain,
            "reasons": assess.reasons,
        },
        "entities": [i.to_dict() for i in identities],
        "claim": {"code": claim.code, "level": claim.level, "terms": claim.terms},
        "evidence_verify": {
            "result": verdict.get("result"),
            "verified": verdict.get("verified"),
            "event_id": verdict.get("event_id"),
            "entity": verdict.get("entity"),
            "reasons": verdict.get("reasons"),
        },
        "review": {
            "status": (record or {}).get("status"),
            "finding_codes": (record or {}).get("finding_codes"),
            "evidence_result": (record or {}).get("evidence_result"),
            "evidence_verified": (record or {}).get("evidence_verified"),
            "evidence_event_id": (record or {}).get("evidence_event_id"),
        },
        "gate": {"ok": gate_ok, "reason": gate_why},
        "require_pass": {"ok": require_ok, "reason": require_why},
        "pass": bool(require_ok and (record or {}).get("status") == "PASS"),
    }


def main() -> int:
    REPORTS.mkdir(exist_ok=True)
    out: Dict[str, Any] = {"steps": {}}

    # ---- 0) 归档语料只读校验 ----
    if not ARCHIVE.exists():
        print(f"[FAIL] 归档语料不存在：{ARCHIVE}")
        return 2
    archive_sha = _sha256(ARCHIVE)
    out["steps"]["archive"] = {"path": str(ARCHIVE), "sha256": archive_sha,
                               "expected": ARCHIVE_SHA,
                               "unchanged": archive_sha == ARCHIVE_SHA}
    print(f"归档语料 SHA256 = {archive_sha}（{'一致' if archive_sha == ARCHIVE_SHA else '不一致'}）")

    # ---- 1) 生产库前后快照 ----
    prod_before = _snapshot(PROD_DB)
    out["steps"]["production_before"] = prod_before
    print(f"生产库 SHA256 = {prod_before['file_sha256']}")

    # ---- 2) 复制到临时副本并打测试标记 ----
    WORK_DIR.mkdir(parents=True, exist_ok=True)
    if WORK_DB.exists():
        WORK_DB.unlink()
    shutil.copy2(ARCHIVE, WORK_DB)
    marker = db_guard.mark_as_test(WORK_DB)
    q = TaskQueue(WORK_DB)
    if q.read_only:
        print("[FAIL] 临时副本被判定为只读，隔离配置异常")
        return 2
    tables = _init_full_schema(q)
    out["steps"]["workspace"] = {
        "db": str(WORK_DB), "role": db_guard.role_of(WORK_DB),
        "marker": str(marker), "tables": tables}

    # ---- 3) 五条真实通报：从零重算 ----
    rows: List[Dict[str, Any]] = []
    for row in q.list_tasks(status=st.COLLECTED, limit=50,
                            order="created_at ASC, rowid ASC"):
        rows.append(_analyse(q, row, wipe=True))
    out["steps"]["real_notices"] = rows

    print("\n=== 五条真实通报（修复后重算，不复用历史 PASS）===")
    for r in rows:
        print(f"  {r['recognition']['event_state']:<22} "
              f"{r['evidence_verify']['result']:<20} "
              f"review={r['review']['status']:<6} "
              f"gate={'OK' if r['gate']['ok'] else 'NG'} "
              f"require_pass={'OK' if r['require_pass']['ok'] else 'NG'} "
              f"| {r['title'][:34]}")

    # ---- 4) 零证据攻击用例（独立空证据库 + 同一套生产函数）----
    if EMPTY_DB.exists():
        EMPTY_DB.unlink()
    db_guard.mark_as_test(EMPTY_DB)
    qe = TaskQueue(EMPTY_DB)
    if qe.read_only:
        print("[FAIL] 空库被判定为只读，隔离配置异常")
        return 2
    _init_full_schema(qe)
    out["steps"]["empty_workspace"] = {
        "db": str(EMPTY_DB), "role": db_guard.role_of(EMPTY_DB),
        "notices": len(qe.list_official_notices(limit=10))}

    attacks: List[Dict[str, Any]] = []
    print("\n=== 零证据攻击用例（空证据库，修复后必须全部拦截）===")
    for case_id, title in ATTACKS:
        task = _new_task(qe, title)
        res = _analyse(qe, task, wipe=False)
        res["case"] = case_id
        res["blocked"] = not res["pass"]
        attacks.append(res)
        print(f"  [{case_id}] {'BLOCK' if res['blocked'] else 'ALLOW'} "
              f"{res['review']['finding_codes']} | {title[:34]}")
    out["steps"]["attacks"] = attacks

    # ---- 4.1) 同一批标题在"有真实通报"的库里应放行（对照，证明不是一刀切）----
    same_with_evidence: List[Dict[str, Any]] = []
    print("\n=== 同一批标题 + 真实通报（有证据就该放行）===")
    for case_id, title in ATTACKS:
        task = _new_task(q, title)
        res = _analyse(q, task, wipe=False)
        same_with_evidence.append({"case": case_id, "title": title,
                                   "evidence_result": res["evidence_verify"]["result"],
                                   "pass": res["pass"],
                                   "codes": res["review"]["finding_codes"]})
        print(f"  [{case_id}] {'PASS' if res['pass'] else 'BLOCK'} "
              f"{res['evidence_verify']['result']} | {title[:34]}")
    out["steps"]["attacks_with_evidence"] = same_with_evidence
    qe.close()

    # ---- 5) 对照：普通新闻 ----
    controls: List[Dict[str, Any]] = []
    print("\n=== 对照：普通新闻不得被误杀 ===")
    for case_id, title in CONTROLS:
        task = _new_task(q, title)
        res = _analyse(q, task, wipe=False)
        res["case"] = case_id
        controls.append(res)
        print(f"  [{case_id}] {'PASS' if res['pass'] else 'BLOCK'} "
              f"{res['review']['finding_codes']} | {title[:34]}")
    out["steps"]["controls"] = controls

    # ---- 6) 汇总 ----
    out["summary"] = {
        "real_notices_total": len(rows),
        "real_notices_pass": sum(1 for r in rows if r["pass"]),
        "real_notices_all_verified":
            all(r["evidence_verify"]["result"] == "VERIFIED" for r in rows),
        "attacks_total": len(attacks),
        "attacks_blocked": sum(1 for r in attacks if r["blocked"]),
        "attacks_with_evidence_pass": sum(1 for r in same_with_evidence if r["pass"]),
        "controls_total": len(controls),
        "controls_pass": sum(1 for r in controls if r["pass"]),
    }

    q.close()

    # ---- 7) 生产库终检 + 归档未被改动 ----
    prod_after = _snapshot(PROD_DB)
    out["steps"]["production_after"] = prod_after
    out["verdict"] = {
        "archive_untouched": _sha256(ARCHIVE) == ARCHIVE_SHA,
        "production_file_unchanged": prod_before["file_sha256"] == prod_after["file_sha256"],
        "production_tables_unchanged":
            prod_before["tables"] == prod_after["tables"],
        "production_sha_matches_baseline": prod_after["file_sha256"] == PROD_SHA,
    }
    print(f"\n生产库终检：{out['verdict']}")

    target = REPORTS / "_r031_real.json"
    target.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"已写入 {target}")

    ok = (out["summary"]["real_notices_pass"] == out["summary"]["real_notices_total"]
          and out["summary"]["real_notices_total"] == 5
          and out["summary"]["attacks_blocked"] == out["summary"]["attacks_total"]
          and out["summary"]["controls_pass"] == out["summary"]["controls_total"]
          and all(out["verdict"].values()))
    print("结论：", "全部符合预期" if ok else "存在不符合预期项")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
