"""生成 V4.1.3 变更文件 SHA256 清单（一次性脚本，产物为 reports/V413_CHANGED_FILES_SHA256.json）。"""
from __future__ import annotations

import hashlib
import json
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from ttauto.timeutil import now_iso  # noqa: E402

GENERATED_AT = now_iso("Asia/Shanghai")

NEW = [
    "content_quality/evidence_linkage.py",
    "ttauto/collector/official.py",
    "ttauto/queue/evidence.py",
    "tests/test_v413_official_evidence.py",
]
MODIFIED = [
    "content_quality/public_event_checker.py",
    "ttauto/collector/http.py",
    "ttauto/config/__init__.py",
    "ttauto/config/loader.py",
    "ttauto/queue/store.py",
    "ttauto/queue/topic_review.py",
    "ttauto/pipeline/__init__.py",
    "ttauto/cli.py",
    "config.yaml",
    "tests/_seed_helpers.py",
    "tests/test_v412_topic_gate.py",
]
VERIFIED_UNCHANGED = [
    "content_quality/topic_gate.py",
    "content_quality/hot_selector.py",
    "content_quality/ruleset.py",
    "ttauto/collector/adapters.py",
    "ttauto/publisher/__init__.py",
    "ttauto/scheduler/runner.py",
    "ttauto/scheduler/quota.py",
]


def _entry(path: str, change: str) -> dict:
    fp = ROOT / path
    raw = fp.read_bytes()
    return {
        "path": path,
        "change": change,
        "bytes": len(raw),
        "lines": raw.decode("utf-8", errors="replace").count("\n") + 1,
        "sha256": hashlib.sha256(raw).hexdigest(),
    }


payload = {
    "generated_at": GENERATED_AT,
    "phase": "V4.1.3",
    "algorithm": "sha256",
    "scope": "官方来源接入与公共事件风险识别完善",
    "counts": {"new": len(NEW), "modified": len(MODIFIED),
               "verified_unchanged": len(VERIFIED_UNCHANGED)},
    "files": ([_entry(p, "new") for p in NEW]
              + [_entry(p, "modified") for p in MODIFIED]),
    "unchanged_but_verified": [_entry(p, "unchanged") for p in VERIFIED_UNCHANGED],
    "not_changed_note": (
        "publisher.enabled / scheduler.enabled / app.mode 与发布链路代码均未改动；"
        "本次不涉及真实发布、账号操作、付费 API。"
    ),
}

out = ROOT / "reports" / "V413_CHANGED_FILES_SHA256.json"
out.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
print("written:", out)
for f in payload["files"]:
    print(f'{f["change"]:9s} {f["sha256"][:16]}… {f["bytes"]:>7d}B {f["path"]}')
print("unchanged:", len(payload["unchanged_but_verified"]))
