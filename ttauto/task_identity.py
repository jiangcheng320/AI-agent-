"""Stable offline budget attempt identity shared with the task queue."""
import hashlib
import json
import re


def task_attempt_id(task_id, content_type, revision, stage):
    """Stable ID for a persisted task revision and single business stage.

    Retry/restart must reuse the same task revision. Never mint a revision just
    to bypass a hold. The caller owns the persisted revision lifecycle.
    """
    for value in (task_id, revision):
        if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value):
            raise ValueError("invalid persisted task or revision identifier")
    if content_type not in ("article", "micro_post", "video"):
        raise ValueError("invalid content type")
    if stage not in ("generate", "review", "revise", "rereview", "health"):
        raise ValueError("invalid model stage")
    raw = json.dumps(["offline-task-attempt-v1", task_id, content_type, revision, stage],
                     separators=(",", ":")).encode("ascii")
    return "task-v1-" + hashlib.sha256(raw).hexdigest()
