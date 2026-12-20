"""B1.2 基线采集（只读）。输出到 .workbuddy/tmp/b12_baseline.json"""
import hashlib
import json
import os
import sqlite3
import sys
from pathlib import Path

ROOT = Path(".").resolve()
out = {"root": str(ROOT), "files": {}, "db": {}, "config": {}, "env": {}}


def sha256(p: Path) -> str:
    h = hashlib.sha256()
    with p.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


for rel in ("data/tasks.db", "config.yaml"):
    p = ROOT / rel
    if p.exists():
        out["files"][rel] = {"size": p.stat().st_size, "sha256": sha256(p)}
    else:
        out["files"][rel] = {"size": None, "sha256": None, "missing": True}

key = Path(os.environ.get("LOCALAPPDATA", "")) / "ttauto" / "seal" / "seal.key.json"
if key.exists():
    out["files"]["keyring"] = {"path": str(key), "size": key.stat().st_size, "sha256": sha256(key)}
else:
    out["files"]["keyring"] = {"path": str(key), "missing": True}

con = sqlite3.connect("file:data/tasks.db?mode=ro", uri=True)
cur = con.cursor()
cur.execute("select count(*) from tasks")
out["db"]["tasks"] = cur.fetchone()[0]
cur.execute("select status, count(*) from tasks group by status order by status")
out["db"]["by_status"] = dict(cur.fetchall())
cur.execute("select task_type, count(*) from tasks group by task_type order by task_type")
out["db"]["by_type"] = dict(cur.fetchall())
for t in ("publish_ledger", "official_notices", "official_evidence", "topic_reviews", "media_assets"):
    try:
        cur.execute("select count(*) from " + t)
        out["db"][t] = cur.fetchone()[0]
    except Exception as e:
        out["db"][t] = "ERR:%s" % e
cur.execute("select count(*) from tasks where payload_json like '%\"news\"%'")
out["db"]["tasks_with_news"] = cur.fetchone()[0]
cur.execute("select count(*) from tasks where payload_json like '%merged_sources%'")
out["db"]["tasks_with_merged_sources"] = cur.fetchone()[0]
cur.execute("select count(*) from tasks where payload_json like '%\"published_at\"%'")
out["db"]["tasks_with_published_at"] = cur.fetchone()[0]
con.close()

sys.path.insert(0, str(ROOT))
try:
    from ttauto.config import load_config

    cfg = load_config(ROOT / "config.yaml")
    out["config"] = {
        "app.mode": getattr(getattr(cfg, "app", None), "mode", None),
        "publisher.enabled": getattr(getattr(cfg, "publisher", None), "enabled", None),
        "scheduler.enabled": getattr(getattr(cfg, "scheduler", None), "enabled", None),
        "news.enabled": getattr(getattr(cfg, "news", None), "enabled", None),
        "news.sources.count": len(getattr(getattr(cfg, "news", None), "sources", []) or []),
    }
except Exception as e:
    out["config"] = {"ERR": repr(e)}

for k in ("TTAUTO_SEAL_KEY_DIR", "TTAUTO_DB", "TTAUTO_CONFIG"):
    out["env"][k] = os.environ.get(k, "")

Path(".workbuddy/tmp").mkdir(parents=True, exist_ok=True)
Path(".workbuddy/tmp/b12_baseline.json").write_text(
    json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8"
)
print(json.dumps(out, ensure_ascii=False, indent=2))
