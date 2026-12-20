"""Offline candidate pick: official topic_review + 7-day freshness + D-061.

No model calls. Writes logs/candidates.json. Orchestration glue only.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from datetime import datetime

if __name__ == "__main__":
    from activation import require_live_hooks_path

    require_live_hooks_path(__file__)

REPO = Path("/workspace/daily_run/repo_632cd35")
os.chdir(REPO)
sys.path.insert(0, str(REPO))

from ttauto.config import load_config, adapter_key_by_name  # noqa: E402
from ttauto.queue.store import TaskQueue  # noqa: E402
from ttauto.queue import topic_review  # noqa: E402
from ttauto.pipeline import topic_from_task  # noqa: E402
from ttauto.media.ai_illustration import select_prompt  # noqa: E402
from ttauto.timeutil import now_iso  # noqa: E402

RESTRICTED = {"politics", "economy", "health", "finance"}
from candidate_order import RANKING_SCOPE, rank_reviewed_candidates  # noqa: E402
from content_quality.hot_selector import rank_candidates, RANKING_POLICY_VERSION  # noqa: E402

# A legacy pinned checkout must not silently supply a different ranking engine.
if RANKING_POLICY_VERSION != "v2-012":
    raise RuntimeError("incompatible topic ranking policy; approved matching checkout required")


def _body_len(task) -> int:
    payload = getattr(task, "payload", None) or {}
    news = payload.get("news") or {}
    content = news.get("content") or ""
    return len(content) if isinstance(content, str) else 0


def main() -> int:
    cfg_path = os.environ.get("TTAUTO_CONFIG", str(REPO / "config.yaml"))
    cfg = load_config(cfg_path)
    q = TaskQueue(
        cfg.db_path,
        busy_timeout_ms=cfg.database.busy_timeout_ms,
        journal_mode=cfg.database.journal_mode,
        timezone=cfg.app.timezone,
        read_only=True,
    )
    lookup = adapter_key_by_name(cfg)
    clock = now_iso(cfg.app.timezone)
    tasks = q.list_tasks(limit=2000, order="created_at DESC, rowid DESC")
    rows = []
    topics_by_id = {}
    for t in tasks:
        rec = {
            "task_id": t.task_id,
            "title": t.title,
            "source": t.source,
            "url": t.source_url,
            "status": t.status,
            "body_len": _body_len(t),
        }
        if t.status not in ("COLLECTED", "SELECTED"):
            rec["skip"] = "status_" + str(t.status)
            rows.append(rec)
            continue
        try:
            review = topic_review.review_task(t, config=cfg, lookup=lookup, queue=None)
            cur, why = topic_review.pass_is_current(review, t)
            fresh = topic_review.topic_still_fresh(t)
            topic = topic_from_task(t, adapter_lookup=lookup)
            news = topic.get("news") or {}
            sel = select_prompt(topic, t.title or "", "")
            rec.update({
                "published_at": news.get("published_at"),
                "pub_src": news.get("published_at_source"),
                "review": review.get("status"),
                "codes": review.get("finding_codes"),
                "review_passed": bool(review.get("passed")),
                "pass_is_current": cur,
                "pass_why": why,
                "fresh": fresh,
                "d061_ok": sel.ok,
                "d061_category": sel.category,
                "d061_scene": sel.scene_key,
                "d061_code": sel.code,
            })
            cat = (sel.category or "").lower()
            rec["restricted"] = cat in RESTRICTED
            rec["eligible"] = bool(
                rec["review_passed"]
                and rec["pass_is_current"]
                and rec["fresh"]
                and rec["published_at"]
                and rec["d061_ok"]
                and not rec["restricted"]
            )
            if rec["eligible"]:
                topics_by_id[t.task_id] = topic
            else:
                reasons = []
                if not rec["review_passed"]:
                    reasons.append("topic_review:" + (rec.get("review") or "FAIL"))
                if not rec["pass_is_current"]:
                    reasons.append("not_current:" + str(rec.get("pass_why") or ""))
                if not rec["fresh"]:
                    reasons.append("stale")
                if not rec["published_at"]:
                    reasons.append("published_at_unknown")
                if rec["restricted"]:
                    reasons.append("restricted:" + cat)
                if not rec["d061_ok"]:
                    reasons.append("d061:" + (rec.get("d061_code") or "NO_CATEGORY"))
                rec["skip"] = "; ".join(reasons) or "ineligible"
        except Exception as exc:  # noqa: BLE001 — 单条失败，不中止整次选题
            rec["eligible"] = False
            rec["exc_type"] = type(exc).__name__
            rec["skip"] = f"exception:{type(exc).__name__}: {exc}"
        rows.append(rec)
    q.close()

    elig_sorted = rank_reviewed_candidates(
        rows, topics_by_id, rank_candidates, now=datetime.fromisoformat(clock))

    out = {
        "clock": clock,
        "ranking_policy": RANKING_POLICY_VERSION,
        "ranking_scope": RANKING_SCOPE,
        "total": len(rows),
        "eligible": len(elig_sorted),
        "candidates": elig_sorted,
        "excluded": [r for r in rows if r.get("eligible") is not True],
    }
    dest = Path(os.environ.get("TTAUTO_CANDIDATES_JSON", "/workspace/daily_run/logs/candidates.json"))
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(json.dumps(out, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"clock {clock} total {len(rows)} eligible {len(elig_sorted)}")
    for r in elig_sorted:
        print(
            r.get("published_at"),
            r.get("source"),
            r.get("d061_category"),
            r.get("d061_scene"),
            r.get("body_len"),
            r["task_id"][:8],
            r.get("title"),
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
