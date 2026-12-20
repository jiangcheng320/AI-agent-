"""Read persisted scheduler heartbeat without starting or controlling the scheduler."""
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
import sqlite3

DEFAULT_STALE_SECONDS = 180
KEYS = ("status", "owner", "pid", "host", "heartbeat_at", "stop_requested")


def _instant(value):
    if not isinstance(value, str) or len(value) > 64:
        raise ValueError("invalid timestamp")
    result = datetime.fromisoformat(value)
    if result.tzinfo is None or result.utcoffset() is None:
        raise ValueError("timestamp requires offset")
    return result.astimezone(timezone.utc)


def runtime_snapshot(path, *, stale_seconds=DEFAULT_STALE_SECONDS, now=None):
    """Classify recorded state only; no PID identity or host liveness verification."""
    if type(stale_seconds) is not int or not 1 <= stale_seconds <= 86400:
        raise ValueError("invalid heartbeat threshold")
    observed = datetime.now(timezone.utc) if now is None else _instant(now)
    result = {"schema": "scheduler-health-v1", "state": "UNAVAILABLE", "observed_at": observed.isoformat(),
              "heartbeat_at": None, "heartbeat_age_seconds": None, "stale_seconds": stale_seconds,
              "stop_requested": None, "process_identity_verified": False, "runtime_health_verified": False,
              "action_authorized": False}
    try:
        path = Path(path)
        if path.is_symlink() or not path.is_file():
            return result
        with closing(sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True, timeout=5)) as db:
            db.execute("PRAGMA query_only=ON")
            db.execute("BEGIN")
            rows = db.execute("SELECT key, CASE WHEN length(value)<=512 THEN value ELSE NULL END "
                              "FROM scheduler_state WHERE key IN (?,?,?,?,?,?) LIMIT 7", KEYS).fetchall()
    except (OSError, sqlite3.Error, ValueError):
        return result
    result["state"] = "STATE_UNKNOWN"
    data = dict(rows)
    if len(rows) != len(data) or not data:
        return result
    stop = data.get("stop_requested")
    if stop in ("0", "1"):
        result["stop_requested"] = stop == "1"
    status = data.get("status")
    if status == "STOPPED":
        result["state"] = "STOPPED_RECORDED"
        return result
    if status != "RUNNING" or stop not in ("0", "1"):
        return result
    if not all(isinstance(data.get(key), str) and data[key].strip() for key in ("owner", "host", "pid")):
        return result
    pid = data["pid"]
    if not pid.isascii() or not pid.isdecimal() or len(pid) > 10 or int(pid) <= 0:
        return result
    try:
        heartbeat = _instant(data.get("heartbeat_at"))
        age = (observed - heartbeat).total_seconds()
    except (ValueError, OverflowError):
        return result
    result["heartbeat_at"] = heartbeat.isoformat()
    if age < 0:
        result["state"] = "CLOCK_INCONSISTENT"
        return result
    result["heartbeat_age_seconds"] = int(age)
    if age > stale_seconds:
        result["state"] = "HEARTBEAT_STALE"
    elif stop == "1":
        result["state"] = "STOP_REQUESTED"
    else:
        result["state"] = "HEARTBEAT_FRESH"
    return result
