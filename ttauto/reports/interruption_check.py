"""Read-only, bounded structural inspection of independent interruption events."""
import argparse
import json
import re
import stat
import sys
from datetime import datetime, timedelta
from pathlib import Path

from .interruption import _EVENTS

MAX_ENTRIES = 10000
MAX_EVENT_BYTES = 16384
_FIELDS = frozenset({"schema", "event", "recorded_at", "run_id", "pipeline_attempts",
                     "returned_outcomes", "shared_summary_verified_by_audit",
                     "daily_update_authorized_by_audit", "real_publish_executed"})


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate key")
        result[key] = value
    return result


def _reject_constant(value):
    raise ValueError("nonfinite JSON constant")


def _event_type(raw):
    data = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_object,
                      parse_constant=_reject_constant)
    if not isinstance(data, dict) or set(data) != _FIELDS:
        raise ValueError("invalid event fields")
    if data["schema"] != "scheduler-interruption-v1" or data["event"] not in _EVENTS:
        raise ValueError("unknown event schema or type")
    run_id = data["run_id"]
    if not isinstance(run_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", run_id):
        raise ValueError("invalid run identifier")
    stamp = data["recorded_at"]
    if not isinstance(stamp, str) or "T" not in stamp:
        raise ValueError("invalid event timestamp")
    parsed = datetime.fromisoformat(stamp)
    if parsed.utcoffset() != timedelta(0):
        raise ValueError("timestamp must include UTC offset")
    for key in ("pipeline_attempts", "returned_outcomes"):
        value = data[key]
        if value is not None and (type(value) is not int or value < 0):
            raise ValueError("invalid count")
    for key in ("shared_summary_verified_by_audit", "daily_update_authorized_by_audit"):
        if data[key] is not False:
            raise ValueError("unexpected authority claim")
    published = data["real_publish_executed"]
    if published is not None and type(published) is not bool:
        raise ValueError("invalid publication flag")
    return data["event"]


def inspect_interruptions(report_dir: Path) -> dict:
    """Inspect a trusted local directory without repairs or following leaf symlinks.

    A missing event file may be an active writer, not necessarily a crash.
    The scan is not an atomic snapshot or authentication of historical evidence.
    """
    root = Path(report_dir) / "interruption-audit"
    if not stat.S_ISDIR(root.lstat().st_mode):
        raise ValueError("audit root is not a directory")
    result = {"schema": "scheduler-interruption-check-v1", "entry_count": 0,
              "valid_count": 0, "invalid_count": 0, "incomplete_count": 0,
              "event_counts": {event: 0 for event in sorted(_EVENTS)},
              "read_only": True, "atomic_snapshot": False,
              "authenticity_verified": False, "publish_authorized": False,
              "repair_authorized": False}
    for entry in root.iterdir():
        result["entry_count"] += 1
        if result["entry_count"] > MAX_ENTRIES:
            raise ValueError("audit entry limit exceeded")
        try:
            if not entry.name.startswith("event-") or not stat.S_ISDIR(entry.lstat().st_mode):
                raise ValueError("unexpected audit entry")
            path = entry / "event.json"
            try:
                mode = path.lstat().st_mode
            except FileNotFoundError:
                result["incomplete_count"] += 1
                continue
            if not stat.S_ISREG(mode):
                raise ValueError("event is not a regular file")
            with path.open("rb") as stream:
                raw = stream.read(MAX_EVENT_BYTES + 1)
            if len(raw) > MAX_EVENT_BYTES:
                raise ValueError("event size limit exceeded")
            event = _event_type(raw)
        except (OSError, ValueError, TypeError, OverflowError, RecursionError):
            result["invalid_count"] += 1
        else:
            result["valid_count"] += 1
            result["event_counts"][event] += 1
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("report_dir", type=Path)
    args = parser.parse_args(argv)
    try:
        result = inspect_interruptions(args.report_dir)
    except (OSError, ValueError):
        print("interruption audit unavailable or scan limit exceeded", file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 1 if result["invalid_count"] or result["incomplete_count"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
