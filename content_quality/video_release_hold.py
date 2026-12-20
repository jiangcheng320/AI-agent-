"""Conservative video release hold until actual final-video review is implemented."""
import json

VIDEO_HOLD = "VIDEO_FINAL_REVIEW_UNAVAILABLE"
TYPE_HOLD = "CONTENT_TYPE_UNVERIFIED"
_ACTIVE = ("READY", "RUNNING", "PUBLISHING", "UNKNOWN")
_TEXT = ("article", "micro_post")


def release_hold(declared_type, payload, requested_type=None):
    """Return a blocking code, or empty string (not an approval)."""
    if declared_type == "video" or requested_type == "video":
        return VIDEO_HOLD
    if not isinstance(payload, dict):
        return TYPE_HOLD
    content = payload.get("content")
    if not isinstance(content, dict):
        return TYPE_HOLD
    stored_type = content.get("content_type")
    if stored_type == "video":
        return VIDEO_HOLD
    types = [v for v in (declared_type, stored_type, requested_type) if v is not None and v != ""]
    if not types or any(not isinstance(v, str) or v not in _TEXT or v != types[0] for v in types):
        return TYPE_HOLD
    # A caller's requested type is never sufficient to establish stored identity.
    if declared_type not in _TEXT and stored_type not in _TEXT:
        return TYPE_HOLD
    return ""


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _invalid_constant(value):
    raise ValueError("nonfinite JSON constant")


def audit_release_states(conn):
    """Read-only full-history inventory of active release states, not publication evidence."""
    totals = {state: {"video_hold": 0, "type_hold": 0, "text_type_only": 0} for state in _ACTIVE}
    tasks = []
    rows = conn.execute("SELECT task_id,status,content_type,payload_json FROM tasks "
                        "WHERE status IN ('READY','RUNNING','PUBLISHING','UNKNOWN') ORDER BY task_id")
    for task_id, status, kind, raw in rows:
        try:
            payload = json.loads(raw, object_pairs_hook=_unique_object,
                                 parse_constant=_invalid_constant) if raw else None
        except (TypeError, ValueError, RecursionError):
            payload = None
        code = release_hold(kind, payload)
        group = {VIDEO_HOLD: "video_hold", TYPE_HOLD: "type_hold", "": "text_type_only"}[code]
        totals[status][group] += 1
        if code:
            tasks.append({"task_id": task_id, "status": status, "code": code})
    return {"by_status": totals, "held_tasks": tasks, "read_only": True,
            "final_video_review_available": False, "publish_authorized": False}
