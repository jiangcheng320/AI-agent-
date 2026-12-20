# -*- coding: utf-8 -*-
"""V4.1.1 缺陷1回归：对历史被「来源误判」淘汰的抖音热榜候选重新只读评估。

只读：不写 DB、不改变任务状态、不发布、不联网。
用修复后的 screen_topic + config 回填的 adapter_key 重新判定全部 douyin_billboard_word 候选。
"""
import json
import sqlite3
import sys
from datetime import datetime, timezone, timedelta

sys.path.insert(0, r"D:\程序\2026-10-11-18-52-41")

from content_quality.hot_selector import screen_topic  # noqa: E402
from ttauto.pipeline import topic_from_task  # noqa: E402
from ttauto.config import adapter_key_by_name, load_config  # noqa: E402

DB = r"D:\程序\2026-10-11-18-52-41\data\tasks.db"


def main():
    config = load_config()
    lookup = adapter_key_by_name(config)
    conn = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "SELECT * FROM tasks WHERE source = ? ORDER BY created_at ASC, rowid ASC",
        ("douyin_billboard_word",),
    ).fetchall()
    conn.close()

    now = datetime.now(timezone(timedelta(hours=8)))
    results = []
    stats = {"total": len(rows), "fresh": 0, "stale": 0,
             "source_untrusted": 0, "high_risk": 0, "passed": 0,
             "blocked_other": 0}
    for r in rows:
        payload = json.loads(r["payload_json"] or "{}")

        class T:
            pass
        t = T()
        t.task_id = r["task_id"]
        t.trend_id = r["trend_id"]
        t.title = r["title"]
        t.source = r["source"]
        t.source_url = r["source_url"]
        t.payload = payload
        # 用 config 回填 adapter_key（修复后的等价效果）
        topic = topic_from_task(t, adapter_lookup=lookup)
        ok, res = screen_topic(topic, now=now)
        codes = [f.code for f in res.findings]
        created_day = str(r["created_at"])[:10]
        is_fresh = created_day >= "2026-11-01"
        if is_fresh:
            stats["fresh"] += 1
        else:
            stats["stale"] += 1
        if "TOPIC_SOURCE_UNTRUSTED" in codes:
            stats["source_untrusted"] += 1
        if "TOPIC_HIGH_RISK" in codes:
            stats["high_risk"] += 1
        if ok:
            stats["passed"] += 1
        else:
            stats["blocked_other"] += 1
        results.append({
            "task_id": r["task_id"],
            "title": r["title"],
            "created_day": created_day,
            "adapter_key": topic["adapter_key"],
            "status": "PASS" if ok else "BLOCKED",
            "findings": codes,
        })

    out = {"stats": stats, "results": results}
    with open(r"D:\程序\2026-10-11-18-52-41\reports\_v411_reeval_26.json",
              "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=2)
    print(json.dumps(stats, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
