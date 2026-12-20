"""Count-only interruption audit projection; no runtime or action authorization."""
COUNTS = ("entry_count", "valid_count", "invalid_count", "incomplete_count")
EVENT_LABELS = {"LOCK_REFUSED": "实例抢锁失败", "OWNERSHIP_LOST": "实例权限失效",
                "SUMMARY_NOT_COMMITTED": "摘要提交未确认", "PROCESS_INTERRUPTED": "进程中断信号"}


def checked_counts(value):
    if not isinstance(value, dict) or value.get("schema") != "scheduler-interruption-check-v1":
        raise ValueError("invalid interruption audit schema")
    flags = ("atomic_snapshot", "authenticity_verified", "publish_authorized", "repair_authorized")
    if value.get("read_only") is not True or any(value.get(key) is not False for key in flags):
        raise ValueError("invalid interruption audit permissions")
    counts = {key: value.get(key) for key in COUNTS}
    events = value.get("event_counts")
    if not isinstance(events, dict) or set(events) != set(EVENT_LABELS):
        raise ValueError("invalid interruption event categories")
    if any(type(n) is not int or not 0 <= n <= 10000 for n in (*counts.values(), *events.values())):
        raise ValueError("invalid interruption audit counts")
    if counts["entry_count"] != sum(counts[key] for key in COUNTS[1:]) or counts["valid_count"] != sum(events.values()):
        raise ValueError("inconsistent interruption audit counts")
    return {"schema": "scheduler-interruption-check-v1", **counts,
            "event_counts": {key: events[key] for key in EVENT_LABELS}, "read_only": True,
            **dict.fromkeys(flags, False)}


def interruption_section(path):
    try:
        from .reports.interruption_check import inspect_interruptions
        data = checked_counts(inspect_interruptions(path))
    except (OSError, ValueError, TypeError, OverflowError, ImportError, RecursionError):
        return {"status": "UNAVAILABLE_OR_INVALID", "data": None}
    return {"status": "READ_OK", "data": data}


def interruption_view(section):
    """Revalidate saved projections and reconstruct alerts, not permissions."""
    try:
        if not isinstance(section, dict) or section.get("status") != "READ_OK":
            raise ValueError("interruption section unavailable")
        data = checked_counts(section.get("data"))
    except ValueError:
        return None, ["INTERRUPTION_AUDIT_UNAVAILABLE"]
    alerts = []
    if data["valid_count"]:
        alerts.append("INTERRUPTION_EVENTS_RECORDED")
    if data["invalid_count"]:
        alerts.append("INTERRUPTION_RECORD_INVALID")
    if data["incomplete_count"]:
        alerts.append("INTERRUPTION_RECORD_INCOMPLETE")
    return data, alerts
