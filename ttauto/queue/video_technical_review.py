"""Recheck exported video bytes and bind technical evidence to the current task."""
import json
from pathlib import Path

from ..media.ffmpeg import detect, probe_audio, probe_video, scan_video_quality
from ..media.output_audio_guard import inspect_output_audio
from ..media.production_guard import validate_narration, validate_output
from ..media.subtitles import plan_subtitles, _stamp
from ..media.video_order import _digest
from ..media.video_receipt import recover_video_receipt
from .video_render import _snapshot, _current_order


def inspect_artifacts(order, receipt, *, timezone, ffmpeg_path=""):
    """Technical inspection only: no claim of semantic or final approval."""
    paths = {k: Path(v["path"]) for k, v in receipt["artifacts"].items()}
    cap = detect(ffmpeg_path, use_cache=False, timezone=timezone)
    if not cap.available or not cap.ffprobe_path:
        raise ValueError("FFmpeg and ffprobe required for technical review")
    opts = {"timezone": timezone, "ffmpeg_path": ffmpeg_path}
    duration = validate_narration(probe_audio(paths["audio_path"], **opts))
    probe = probe_video(paths["video_path"], **opts)
    validate_output(probe, duration, probe.fps)
    audio = inspect_output_audio(paths["video_path"], ffmpeg=cap.ffmpeg_path,
                                 ffprobe=cap.ffprobe_path, expected=duration, fps=probe.fps)
    scan = scan_video_quality(paths["video_path"], **opts)
    if scan.ran is not True or scan.ok is not True or scan.black_segments or scan.freeze_segments:
        raise ValueError("exported video scan refused")
    plan = plan_subtitles(order["script"], duration)
    expected = "\n\n".join(f"{i}\n{_stamp(c['start_ms'])} --> {_stamp(c['end_ms'])}\n{c['text']}"
                           for i, c in enumerate(plan["cues"], 1)) + "\n"
    if paths["subtitle_path"].read_bytes() != expected.encode("utf-8"):
        raise ValueError("subtitle differs from reviewed script plan")
    from PIL import Image
    with Image.open(paths["cover_path"]) as image:
        if image.format != "JPEG" or image.width * image.height > 16_000_000:
            raise ValueError("unsupported cover image")
        image.verify()
    with Image.open(paths["cover_path"]) as image:
        image.load()
        cover = {"width": image.width, "height": image.height, "format": image.format}
    return {"probe": probe.to_dict(), "audio": audio, "scan": scan.to_dict(),
            "subtitle_cue_count": len(plan["cues"]), "cover": cover}


def record_technical_review(queue, task_id, *, work_dir, output_mp4, registry, ffmpeg_path=""):
    """Verify registered receipt twice, record evidence once, never promote READY."""
    before = _snapshot(queue.conn, task_id)
    payload, order = _current_order(task_id, before)
    render = payload.get("video_render")
    if (not isinstance(render, dict) or render.get("status") != "RENDERED_PENDING_FINAL_REVIEW"
            or render.get("publish_authorized") is not False or render.get("final_review_required") is not True):
        raise ValueError("registered render pending final review required")
    opts = dict(work_dir=work_dir, output_mp4=output_mp4, registry=registry, timezone=queue.timezone)
    receipt = recover_video_receipt(order, **opts)
    if render.get("receipt") != receipt:
        raise ValueError("registered receipt differs from recovered receipt")
    checks = inspect_artifacts(order, receipt, timezone=queue.timezone, ffmpeg_path=ffmpeg_path)
    if recover_video_receipt(order, **opts) != receipt:
        raise ValueError("receipt changed during technical review")
    evidence = {"schema": "video-technical-review-v1", "task_id": task_id,
                "order_sha256": order["order_sha256"], "receipt_sha256": receipt["receipt_sha256"],
                "status": "TECHNICAL_CHECKS_PASSED", "checks": checks,
                "semantic_review_verified": False, "publish_authorized": False}
    evidence["evidence_sha256"] = _digest(evidence)
    with queue._tx() as conn:
        if _snapshot(conn, task_id) != before:
            raise ValueError("video task changed during technical review")
        prior = payload.get("video_technical_review")
        if prior == evidence:
            return evidence
        if prior is not None:
            raise ValueError("technical review already recorded with different evidence")
        payload["video_technical_review"] = evidence
        conn.execute("UPDATE tasks SET payload_json = ?, updated_at = ? WHERE task_id = ?",
                     (json.dumps(payload, ensure_ascii=False, sort_keys=True, allow_nan=False), queue._now(), task_id))
    return evidence
