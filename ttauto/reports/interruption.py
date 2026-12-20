"""Minimal, independent evidence for interrupted scheduler runs."""
import json
import re
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from .atomic_files import atomic_write_text

_EVENTS = frozenset({"LOCK_REFUSED", "OWNERSHIP_LOST", "SUMMARY_NOT_COMMITTED",
                     "PROCESS_INTERRUPTED"})


def save_interruption_audit(report, *, event: str, report_dir: Path) -> Path:
    """Create a separate event, never replacing a previous report or event."""
    if event not in _EVENTS:
        raise ValueError("unknown interruption event")
    run_id = report.get("run_id")
    if not isinstance(run_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", run_id):
        raise ValueError("invalid run identifier")
    attempts = report.get("model_calls")
    outcomes = report.get("outcomes")
    evidence = {
        "schema": "scheduler-interruption-v1",
        "event": event,
        "recorded_at": datetime.now(timezone.utc).isoformat(),
        "run_id": run_id,
        "pipeline_attempts": attempts if type(attempts) is int and attempts >= 0 else None,
        "returned_outcomes": len(outcomes) if isinstance(outcomes, list) else None,
        "shared_summary_verified_by_audit": False,
        "daily_update_authorized_by_audit": False,
        "real_publish_executed": (report.get("real_publish_executed")
                                  if type(report.get("real_publish_executed")) is bool else None),
    }
    root = Path(report_dir) / "interruption-audit"
    root.mkdir(parents=True, exist_ok=True)
    directory = Path(tempfile.mkdtemp(prefix="event-", dir=root))
    path = directory / "event.json"
    try:
        atomic_write_text(path, json.dumps(evidence, ensure_ascii=False, indent=2, allow_nan=False))
    except BaseException:
        # Only remove our own empty directory; never remove a published event.
        if not path.exists():
            directory.rmdir()
        raise
    return path
