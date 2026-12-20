"""V3.3 §十 · B-012 状态一致性核查（只读）。

做四件事，**不改任何数据**：

1. 列出全部 ``status='READY'`` 的任务；
2. 用当前 payload 重算内容哈希（与 `cq review` 完全同一套构造方式）；
3. 找出该内容**最新**的审核记录，比对哈希与结论；
4. 输出冲突清单与"如果要修，应该改成什么"的建议方案。

修复动作需要你确认后才执行 —— 本脚本只出方案，不落库。
"""
from __future__ import annotations

import json
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from content_quality import AuditRecorder, ReleaseGate  # noqa: E402
from content_quality.models import compute_content_hash, draft_from_dict  # noqa: E402
from content_quality.orchestrator import resolve_content_type  # noqa: E402
from ttauto.cli import _cq_topic_from_task  # noqa: E402,F401

TZ = timezone(timedelta(hours=8))
DB = ROOT / "data" / "tasks.db"
OUT = ROOT / "reports" / "v33_state_reconciliation.json"

CONFLICT_KINDS = {
    "READY_OK": "状态与审核记录一致（PASS 且哈希匹配）",
    "READY_VS_REJECT": "队列 READY，但最新审核记录是 REJECT",
    "READY_VS_NEEDS_HUMAN": "队列 READY，但最新审核记录是 NEEDS_HUMAN",
    "READY_VS_REVISE": "队列 READY，但最新审核记录是 REVISE",
    "READY_STALE_REVIEW": "队列 READY，审核记录的哈希与当前内容不一致（内容改过）",
    "READY_WITHOUT_REVIEW": "队列 READY，但根本找不到审核记录",
    "READY_WITHOUT_CONTENT": "队列 READY，但 payload 里没有正文",
}


def load_ready_tasks() -> list[dict]:
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    rows = [dict(r) for r in conn.execute(
        "select * from tasks where status='READY' order by updated_at")]
    conn.close()
    return rows


class _TaskView:
    """把 dict 包成 CLI 里 task 对象的样子（只读属性）。"""

    def __init__(self, row: dict) -> None:
        self.task_id = row["task_id"]
        self.task_type = row.get("task_type")
        self.source = row.get("source")
        self.source_url = row.get("source_url")
        self.trend_id = row.get("trend_id")
        self.title = row.get("title")
        self.content_type = row.get("content_type")
        self.status = row.get("status")
        self.payload = json.loads(row.get("payload_json") or "{}")
        self.created_at = row.get("created_at")
        self.updated_at = row.get("updated_at")


def main() -> int:
    recorder = AuditRecorder(ROOT / "data" / "review", timezone="Asia/Shanghai")
    gate = ReleaseGate(recorder, timezone="Asia/Shanghai")

    rows = load_ready_tasks()
    items = []
    for row in rows:
        task = _TaskView(row)
        content = (task.payload or {}).get("content") or {}
        rec_meta = {"task_id": task.task_id, "title": task.title,
                    "db_status": task.status,
                    "updated_at": task.updated_at}

        if not content:
            rec_meta["kind"] = "READY_WITHOUT_CONTENT"
            rec_meta["current_sha256"] = ""
            rec_meta["review"] = None
            items.append(rec_meta)
            continue

        draft = draft_from_dict(content)
        sha = compute_content_hash(draft)
        rec_meta["current_sha256"] = sha
        rec_meta["content_type"] = resolve_content_type(task) or ""

        rec = recorder.latest_matching(task.task_id, sha)
        if rec is None:
            any_rec = recorder.latest_any(task.task_id) if hasattr(
                recorder, "latest_any") else None
            rec_meta["review"] = None
            rec_meta["kind"] = ("READY_STALE_REVIEW" if any_rec
                                else "READY_WITHOUT_REVIEW")
            if any_rec:
                rec_meta["stale_review_sha256"] = any_rec.get("content_sha256", "")
                rec_meta["stale_review_decision"] = any_rec.get("final_decision")
            items.append(rec_meta)
            continue

        decision = str(rec.get("final_decision") or "")
        rec_meta["review"] = {
            "final_decision": decision,
            "review_time": rec.get("review_time"),
            "content_sha256": rec.get("content_sha256", "")[:16],
            "blocking": list(rec.get("blocking_reasons") or []),
        }
        rec_meta["kind"] = {
            "PASS": "READY_OK",
            "REJECT": "READY_VS_REJECT",
            "NEEDS_HUMAN": "READY_VS_NEEDS_HUMAN",
            "REVISE": "READY_VS_REVISE",
        }.get(decision, "READY_VS_" + decision if decision else "READY_WITHOUT_REVIEW")

        # 现在这道闸门会不会真的挡住？—— 必须实测，不能靠推理
        g = gate.check(content_id=task.task_id, content_sha256=sha,
                       task_status=str(task.status))
        rec_meta["gate_now"] = {
            "ok": g.ok,
            "failed_checks": [c.name for c in g.checks if not c.ok],
            "reasons": list(g.reasons),
        }
        items.append(rec_meta)

    summary = {}
    for it in items:
        summary[it["kind"]] = summary.get(it["kind"], 0) + 1

    payload = {
        "checked_at": datetime.now(TZ).isoformat(),
        "db": str(DB.relative_to(ROOT)),
        "ready_count": len(items),
        "summary": summary,
        "kinds_legend": CONFLICT_KINDS,
        "items": items,
        "repair_policy_proposal": {
            "applied": False,
            "note": ("以下规则**尚未执行**。历史队列状态属于审计对象，"
                     "修改需你确认。当前安全性由 ReleaseGate 保证，不依赖状态字段。"),
            "rules": [
                "READY_VS_REJECT → 建议标记 `READY_STALE`（新增状态）而不是改写为 REJECTED，"
                "因为 REJECTED 是终态，会掩盖'曾经 READY 过'这段历史",
                "READY_VS_NEEDS_HUMAN → 建议标记 `READY_STALE`",
                "READY_STALE_REVIEW → 建议标记 `READY_STALE`（内容已变，旧结论作废）",
                "READY_WITHOUT_REVIEW → 建议标记 `READY_STALE`",
                "READY_WITHOUT_CONTENT → 建议标记 `BLOCKED`（没有正文根本不该 READY）",
                "READY_OK → 不动",
            ],
        },
    }
    OUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2),
                   encoding="utf-8")

    print(f"READY 任务 {len(items)} 条")
    for it in items:
        print(f"\n{it['task_id'][:12]}  {it['title']}")
        print(f"  当前内容 sha256 : {it.get('current_sha256', '')[:16] or '(无正文)'}")
        rv = it.get("review")
        if rv:
            print(f"  最新审核        : {rv['final_decision']} @ {rv['review_time']}"
                  f"（记录哈希 {rv['content_sha256']}）")
            for b in rv["blocking"][:3]:
                print(f"     - {b}")
        else:
            print(f"  最新审核        : 无匹配记录"
                  f"（kind={it.get('kind')}）")
        g = it.get("gate_now")
        if g:
            print(f"  当前闸门        : {'放行' if g['ok'] else '拒绝'}"
                  f"  失败项={g['failed_checks']}")
        print(f"  判定            : {it['kind']} — {CONFLICT_KINDS.get(it['kind'], '')}")
    print(f"\n汇总：{summary}")
    print(f"→ {OUT.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
