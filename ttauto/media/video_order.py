"""Reviewed video script handoff; no task promotion or publication authority."""
import hashlib
import json
import re


def _digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                    separators=(",", ":"), allow_nan=False).encode("utf-8")).hexdigest()


def make_video_order(task_id, trend_id, draft, review, candidates, *, review_hash):
    """Build a work order from the final reviewed draft and basic material suggestions.

    review_hash must be computed by the caller using the actual review hash function.
    This is a trusted in-process handoff, not a signature or proof of authorization.
    """
    if not all(isinstance(x, str) and x.strip() for x in (task_id, trend_id)):
        raise ValueError("video task and topic identity required")
    if (not isinstance(review, dict) or review.get("status") != "DONE"
            or review.get("completed") is not True or review.get("decision") != "PASS"
            or not isinstance(review_hash, str) or not re.fullmatch(r"[0-9a-f]{64}", review_hash)
            or review.get("sha256") != review_hash):
        raise ValueError("completed matching content review required")
    if not isinstance(draft, dict) or draft.get("content_type") != "video":
        raise ValueError("video draft required")
    shots = draft.get("shots")
    if not isinstance(shots, list) or not 1 <= len(shots) <= 20:
        raise ValueError("reviewed shot list required")
    narration = []
    for shot in shots:
        if not isinstance(shot, dict) or not all(isinstance(shot.get(k), str) and shot[k].strip()
                                                for k in ("shot", "narration")):
            raise ValueError("each shot must contain visual direction and narration")
        narration.append(" ".join(shot["narration"].split()))
    script = " ".join(narration)
    if len(script) > 2000:
        raise ValueError("video narration exceeds supported length")
    ids = sorted({a.asset_id for a in candidates if getattr(a, "media_type", None) == "video"
                  and getattr(a, "trend_id", None) == trend_id
                  and getattr(a, "verification_status", None) == "VERIFIED"
                  and getattr(a, "publish_candidate", None) is True
                  and isinstance(getattr(a, "asset_id", None), str) and a.asset_id.strip()})
    if len(ids) > 1000:
        raise ValueError("too many video suggestions")
    order = {"schema": "video-work-order-v1", "task_id": task_id, "trend_id": trend_id,
             "review_sha256": review_hash, "draft_sha256": _digest(draft), "script": script,
             "shot_count": len(shots), "suggested_asset_ids": ids,
             "status": "AWAITING_REVIEWED_CLIPS_AND_AUDIO", "publish_authorized": False}
    return dict(order, order_sha256=_digest(order))


def render_video_order(order, *, task_id, trend_id, draft, review, candidates, review_hash,
                       registry, asset_ids, speech_source, clip_reviewed=False, audio_reviewed=False,
                       output_mp4, work_dir, timezone="Asia/Shanghai", ffmpeg_path="",
                       width=720, height=1280, fps=30):
    """Rebuild the current order and render only explicitly reviewed local inputs.

    Does not verify audio semantics or promote queue status. Callers must read the
    current trusted draft/review/registry; do not accept arbitrary external orders.
    """
    current = make_video_order(task_id, trend_id, draft, review, candidates, review_hash=review_hash)
    if order != current:
        raise ValueError("video work order stale or changed")
    if clip_reviewed is not True or audio_reviewed is not True or speech_source is None:
        raise ValueError("explicit clip and audio review required")
    if (not isinstance(asset_ids, (list, tuple)) or not 1 <= len(asset_ids) <= 20
            or any(not isinstance(a, str) or a not in current["suggested_asset_ids"] for a in asset_ids)
            or len(set(asset_ids)) != len(asset_ids)):
        raise ValueError("selected clips must be unique current suggestions")
    from .producer import produce_video
    result = produce_video(current["script"], output_mp4, work_dir=work_dir,
                           speech_source=speech_source, clip_registry=registry, clip_asset_ids=asset_ids,
                           trend_id=trend_id, clip_reviewed=True, diagnostic_only=False,
                           timezone=timezone, ffmpeg_path=ffmpeg_path, width=width, height=height, fps=fps)
    from .video_receipt import save_video_receipt
    data = result.to_dict()
    receipt = save_video_receipt(current, data, work_dir=work_dir, output_mp4=output_mp4)
    return {"order_sha256": current["order_sha256"], "status": "RENDERED_PENDING_FINAL_REVIEW",
            "result": data, "receipt": receipt, "publish_authorized": False}
