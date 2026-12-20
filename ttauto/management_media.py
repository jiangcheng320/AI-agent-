"""Count-only media health section; no license or repair approval."""
import sqlite3

COUNTS = ("row_count", "structurally_valid_count", "invalid_count", "legacy_null_count")


def checked_counts(value):
    if not isinstance(value, dict) or value.get("schema") != "media-payload-audit-v1":
        raise ValueError("invalid media audit schema")
    if value.get("read_only") is not True or any(value.get(key) is not False for key in
            ("license_validity_verified", "publish_authorized", "repair_authorized")):
        raise ValueError("invalid media audit permissions")
    counts = {key: value.get(key) for key in COUNTS}
    if any(type(n) is not int or not 0 <= n <= 10000 for n in counts.values()):
        raise ValueError("invalid media audit counts")
    if counts["row_count"] != sum(counts[key] for key in COUNTS[1:]):
        raise ValueError("inconsistent media audit counts")
    return {"schema": "media-payload-audit-v1", **counts, "read_only": True,
            "license_validity_verified": False, "publish_authorized": False, "repair_authorized": False}


def media_section(path):
    try:
        from .media.payload_audit import audit_payloads
        data = checked_counts(audit_payloads(path))
    except (OSError, sqlite3.Error, ValueError, TypeError, OverflowError, ImportError, RecursionError):
        return {"status": "UNAVAILABLE_OR_INVALID", "data": None}
    return {"status": "READ_OK", "data": data}


def media_view(section):
    """Validate saved snapshots again; never trust incoming counts or flags."""
    try:
        if not isinstance(section, dict) or section.get("status") != "READ_OK":
            raise ValueError("media section unavailable")
        data = checked_counts(section.get("data"))
    except ValueError:
        return None, ["MEDIA_HEALTH_UNAVAILABLE"]
    alerts = []
    if data["invalid_count"]:
        alerts.append("MEDIA_PAYLOAD_INVALID")
    if data["legacy_null_count"]:
        alerts.append("MEDIA_PAYLOAD_LEGACY_NULL")
    return data, alerts
