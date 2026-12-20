"""把「素材闸门缺陷期间被放过的 READY 任务」标记为 BLOCKED。

背景（2026-10-25 真实事故）：
    `pipeline` 的素材闸门判断曾写成 `if self.media is not None and topic.get("trend_id")`，
    任务没有 `trend_id` 时整个分支不进入 → `requires_media` 保持 False → 闸门被静默跳过，
    article / video 在没有合格素材的情况下进入 `READY`，且 `rights_check` 记成
    `{"ok": true, "required": false}`，报表看不出异常。

    根因已修复（见 `ttauto/pipeline/__init__.py` 与 `tests/test_pipeline.py` 的 4 个回归用例）。
    本脚本只处理**已经产生的错误状态**：把不合规的候选打回 `BLOCKED` 并写明原因。

为什么不删、不改文案：
    * 不删任务、不改 `payload.content`，证据完整保留；
    * `READY → BLOCKED` 是状态机允许的转换，`BLOCKED → READY` 可人工恢复；
    * 只在 payload 里追加 `media_gate_audit` 记录，说明是谁、何时、为什么改的。

用法：

    python scripts/audit_media_gate_ready.py            # 只报告，不改（默认）
    python scripts/audit_media_gate_ready.py --apply    # 真正执行标记
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from ttauto.config import load_config                        # noqa: E402
from ttauto.media import MediaRegistry                        # noqa: E402
from ttauto.media.service import MediaService                 # noqa: E402
from ttauto.queue import BLOCKED, READY, TaskQueue            # noqa: E402
from ttauto.queue.store import resolve_content_type            # noqa: E402
from ttauto.timeutil import now_iso                           # noqa: E402

AUDIT_KEY = "media_gate_audit"
REASON_HEAD = "素材闸门缺陷期间产生的不合规候选，待重新核对素材授权"


def main() -> int:
    ap = argparse.ArgumentParser(description="审计并标记假通过的 READY 任务")
    ap.add_argument("--apply", action="store_true", help="真正写入状态（默认只报告）")
    ap.add_argument("--config", default=None)
    args = ap.parse_args()

    config = load_config(args.config)
    queue = TaskQueue(config.db_path, busy_timeout_ms=config.database.busy_timeout_ms,
                      journal_mode=config.database.journal_mode,
                      timezone=config.app.timezone)
    queue.init_db()
    registry = MediaRegistry(config.db_path, timezone=config.app.timezone)
    registry.init_db()
    service = MediaService(
        registry, media_dir=config.media_dir,
        timezone=config.app.timezone,
        require_media_for=config.media.require_media_for,
        ffmpeg_path=config.media.ffmpeg_path,
    )

    now = now_iso(config.app.timezone)
    rows = []
    for task in queue.list_tasks(status=READY, limit=1000):
        ctype = resolve_content_type(task)
        needs = service.requires_media(ctype)
        trend_id = str(task.trend_id or "").strip()
        readiness = service.readiness(trend_id) if trend_id else None
        has_candidate = bool(readiness and readiness.has_candidate)
        # 只有「需要素材、却拿不出合格素材」才算违规；micro_post 不需要素材，合法
        violation = needs and not has_candidate
        rows.append({
            "task_id": task.task_id,
            "content_type": ctype,
            "trend_id": trend_id,
            "requires_media": needs,
            "has_licensed_candidate": has_candidate,
            "violation": violation,
        })
        if not violation:
            continue
        if args.apply:
            queue.update_status(
                task.task_id, BLOCKED,
                error=f"{REASON_HEAD}：{ctype} 需要授权素材，但该任务 trend_id="
                      f"{trend_id or '空'}、具备合格权益的素材数=0",
                payload={AUDIT_KEY: {
                    "action": "READY->BLOCKED",
                    "at": now,
                    "by": "scripts/audit_media_gate_ready.py",
                    "violation": "media_gate_skipped_without_trend_id",
                    "requires_media": True,
                    "has_licensed_candidate": False,
                    "previous_status": READY,
                    "note": "缺陷已修复；重新提供授权素材后可人工恢复为 READY",
                }},
            )

    print(f"审计时间：{now}")
    print(f"{'任务':10s}{'体裁':12s}{'需素材':8s}{'有合格素材':10s}{'结论':10s}trend_id")
    for r in rows:
        print(f"{r['task_id'][:8]:10s}{r['content_type']:12s}"
              f"{str(r['requires_media']):8s}{str(r['has_licensed_candidate']):10s}"
              f"{'违规' if r['violation'] else '合法':10s}{r['trend_id'] or '(空)'}")

    bad = [r for r in rows if r["violation"]]
    print("")
    print(f"READY 共 {len(rows)} 条，其中不合规 {len(bad)} 条")
    if args.apply and bad:
        print(f"已标记为 BLOCKED：{', '.join(r['task_id'][:8] for r in bad)}")
    elif bad:
        print("当前为只读报告；加 --apply 才会真正改状态。")

    registry.close()
    queue.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
