"""Record a recovered video render in the existing task ledger, without promotion."""
import json
from pathlib import Path

from ..media.video_order import _digest
from ..media.video_receipt import recover_video_receipt


def _snapshot(conn, task_id):
    row = conn.execute("SELECT status, content_type, trend_id, claimed_by, claimed_at, payload_json FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
    if row is None:
        raise ValueError("video task not found")
    return tuple(row)


def _current_order(task_id, snapshot):
    status, kind, trend, claimed_by, claimed_at, raw = snapshot
    if status != "QUALITY_PASSED" or kind != "video" or claimed_by is not None or claimed_at is not None:
        raise ValueError("unclaimed quality-passed video task required")
    payload = json.loads(raw)
    if not isinstance(payload, dict):
        raise ValueError("invalid video task payload")
    order, draft, review, quality = (payload.get(k) for k in ("video_work_order", "content", "review", "quality_check"))
    if not all(isinstance(x, dict) for x in (order, draft, review, quality)):
        raise ValueError("current reviewed video order required")
    body = dict(order)
    digest = body.pop("order_sha256", None)
    if (order.get("schema") != "video-work-order-v1" or order.get("task_id") != task_id
            or not isinstance(trend, str) or not trend or order.get("trend_id") != trend
            or order.get("status") != "AWAITING_REVIEWED_CLIPS_AND_AUDIO"
            or order.get("publish_authorized") is not False or digest != _digest(body)
            or draft.get("content_type") != "video" or order.get("draft_sha256") != _digest(draft)
            or review.get("status") != "DONE" or review.get("completed") is not True
            or review.get("decision") != "PASS" or review.get("sha256") != order.get("review_sha256")
            or quality.get("ok") is not True):
        raise ValueError("current video order or review mismatch")
    return payload, order


def record_video_render(queue, task_id, *, work_dir, output_mp4, registry):
    """Recover a receipt, then compare the task snapshot inside the guarded write transaction.

    Does not create a receipt, render again, clear claims, approve rights or change status.
    The caller provides trusted local paths and registry; a successful record is not final review.
    """
    before = _snapshot(queue.conn, task_id)
    payload, order = _current_order(task_id, before)
    receipt = recover_video_receipt(order, work_dir=work_dir, output_mp4=output_mp4,
                                    registry=registry, timezone=queue.timezone)
    record = {"status": "RENDERED_PENDING_FINAL_REVIEW", "publish_authorized": False,
              "final_review_required": True, "receipt": receipt,
              "receipt_path": str(Path(work_dir).resolve() / "video_receipt.json")}
    with queue._tx() as conn:
        if _snapshot(conn, task_id) != before:
            raise ValueError("video task changed during receipt verification")
        previous = payload.get("video_render")
        if previous == record:
            return record
        if previous != {"status": "NOT_RENDERED", "publish_authorized": False}:
            raise ValueError("video render record already exists or is blocked")
        payload["video_render"] = record
        conn.execute("UPDATE tasks SET payload_json = ?, updated_at = ? WHERE task_id = ?",
                     (json.dumps(payload, ensure_ascii=False, sort_keys=True, allow_nan=False), queue._now(), task_id))
    return record
