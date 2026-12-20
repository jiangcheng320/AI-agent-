"""Persistent local render receipts, never a publication authorization."""
import hashlib
import json
import os
from pathlib import Path
import tempfile

from .video_binding import bind_video_clips

RECEIPT_NAME = "video_receipt.json"
MAX_RECEIPT = 128 * 1024
LIMITS = {"video_path": 512 * 1024**2, "cover_path": 20 * 1024**2,
          "subtitle_path": 128 * 1024, "audio_path": 64 * 1024**2}


def _digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                    separators=(",", ":"), allow_nan=False).encode("utf-8")).hexdigest()


def _file_info(path, limit):
    path = Path(path)
    if not path.is_absolute() or path.is_symlink() or not path.is_file():
        raise ValueError("absolute regular artifact required")
    size = path.stat().st_size
    if not 0 < size <= limit:
        raise ValueError("artifact size outside supported range")
    digest = hashlib.sha256()
    count = 0
    with path.open("rb") as stream:
        while chunk := stream.read(1024 * 1024):
            count += len(chunk)
            if count > limit:
                raise ValueError("artifact exceeds size limit")
            digest.update(chunk)
    if count != size:
        raise ValueError("artifact size changed during read")
    return {"path": str(path.resolve()), "size": size, "sha256": digest.hexdigest()}


def _artifacts(result, work, output):
    infos = {key: _file_info(result[key], limit) for key, limit in LIMITS.items()}
    paths = {k: Path(v["path"]) for k, v in infos.items()}
    if (paths["video_path"] != output or paths["cover_path"] != output.with_suffix(".jpg")
            or paths["subtitle_path"] != work / "subs.srt" or paths["audio_path"].parent != work
            or len(set(paths.values())) != len(paths)):
        raise ValueError("artifact paths do not match work order output")
    return infos


def save_video_receipt(order, result, *, work_dir, output_mp4):
    """Write once after a successful trusted producer return; no queue mutation."""
    work, output = Path(work_dir).resolve(), Path(output_mp4).resolve()
    if (result.get("ok") is not True or result.get("diagnostic_only") is not False
            or result.get("publish_authorized") is not False or not result.get("clip_bindings")):
        raise ValueError("non-diagnostic bound render required")
    receipt = {"schema": "video-render-receipt-v1", "order_sha256": order["order_sha256"],
               "task_id": order["task_id"], "trend_id": order["trend_id"],
               "status": "RENDERED_PENDING_FINAL_REVIEW", "publish_authorized": False,
               "clip_bindings": result["clip_bindings"], "artifacts": _artifacts(result, work, output)}
    receipt["receipt_sha256"] = _digest(receipt)
    data = json.dumps(receipt, ensure_ascii=False, sort_keys=True, allow_nan=False).encode("utf-8")
    if len(data) > MAX_RECEIPT:
        raise ValueError("receipt too large")
    target = work / RECEIPT_NAME
    # Hard link publishes a completely written file without replacing any prior receipt.
    with tempfile.TemporaryDirectory(dir=work) as temp:
        staged = Path(temp) / "receipt.json"
        with staged.open("xb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.link(staged, target)
    return receipt


def recover_video_receipt(order, *, work_dir, output_mp4, registry, timezone="Asia/Shanghai"):
    """Read only; recheck current order, files and license records, not final review."""
    work, output = Path(work_dir).resolve(), Path(output_mp4).resolve()
    path = work / RECEIPT_NAME
    if path.is_symlink() or not path.is_file():
        raise ValueError("receipt missing or not a regular file")
    with path.open("rb") as stream:
        raw = stream.read(MAX_RECEIPT + 1)
    if len(raw) > MAX_RECEIPT:
        raise ValueError("receipt too large")
    receipt = json.loads(raw)
    if not isinstance(receipt, dict):
        raise ValueError("invalid receipt")
    body = dict(receipt)
    claimed = body.pop("receipt_sha256", None)
    if (claimed != _digest(body) or body.get("schema") != "video-render-receipt-v1"
            or body.get("status") != "RENDERED_PENDING_FINAL_REVIEW"
            or body.get("publish_authorized") is not False
            or any(body.get(k) != order[k] for k in ("order_sha256", "task_id", "trend_id"))):
        raise ValueError("receipt integrity or order identity mismatch")
    bindings = body.get("clip_bindings")
    if not isinstance(bindings, list) or not bindings or not all(isinstance(b, dict) for b in bindings):
        raise ValueError("invalid receipt clip bindings")
    ids = [b.get("asset_id") for b in bindings]
    if any(a not in order["suggested_asset_ids"] for a in ids):
        raise ValueError("receipt clip outside current suggestions")
    if bind_video_clips(registry, ids, order["trend_id"], timezone=timezone, reviewed=True) != bindings:
        raise ValueError("receipt clip binding changed")
    artifacts = body.get("artifacts")
    if not isinstance(artifacts, dict) or set(artifacts) != set(LIMITS) or not all(isinstance(v, dict) and isinstance(v.get("path"), str) for v in artifacts.values()):
        raise ValueError("invalid receipt artifacts")
    if _artifacts({k: v["path"] for k, v in artifacts.items()}, work, output) != artifacts:
        raise ValueError("receipt artifact changed")
    return receipt
