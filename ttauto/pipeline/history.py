"""Read a bounded pool of potentially public historical drafts for originality review."""

HISTORY_STATUSES = ("PUBLISHED", "READY", "QUALITY_PASSED", "RUNNING", "PUBLISHING", "UNKNOWN", "CONTENT_GENERATED")
HISTORY_LIMIT = 100


def load_review_history(queue, task_id):
    """Return (entries, truncated); never silently turn read failures into empty history.

    Include other formats, exclude the current task and known rejected/failed
    drafts. This is a recent sample, not an exhaustive plagiarism index.
    """
    rows = queue.list_tasks(status=HISTORY_STATUSES, limit=HISTORY_LIMIT + 2,
                            order="updated_at DESC, rowid DESC")
    entries = []
    seen = set()
    for task in rows:
        if task.task_id == task_id:
            continue
        if task.status not in HISTORY_STATUSES or task.task_id in seen:
            raise ValueError("unexpected history task or duplicate identity")
        seen.add(task.task_id)
        if len(entries) == HISTORY_LIMIT:
            return entries, True
        payload = task.payload
        if not isinstance(payload, dict) or not isinstance(payload.get("content"), dict):
            raise ValueError("historical draft unavailable")
        content = payload["content"]
        title, body = content.get("title", ""), content.get("body", "")
        if not isinstance(title, str) or not isinstance(body, str) or not (title.strip() or body.strip()):
            raise ValueError("historical draft text unavailable")
        entries.append({"task_id": task.task_id, "title": title, "body": body})
    return entries, False
