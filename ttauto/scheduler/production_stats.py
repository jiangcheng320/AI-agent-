"""Read-only production cohort statistics; metadata is not final approval."""
from datetime import datetime
import json
import re

from ..finance import _unique_object, _invalid_constant
from ..timeutil import get_tz

from ..media.video_order import _digest
from ..queue.video_render import _current_order
from ..media.video_receipt import LIMITS

_TYPES = {"article", "micro_post", "video"}


def _field(row, key):
    try:
        return row[key]
    except (KeyError, IndexError, TypeError):
        return getattr(row, key, None)


def _types(row, payload):
    content = payload.get("content")
    inner = content.get("content_type") if isinstance(content, dict) else None
    return _field(row, "content_type"), inner


def resolve_production_type(row, payload):
    types = [x for x in _types(row, payload) if x is not None and x != ""]
    if not types or any(not isinstance(x, str) or x not in _TYPES or x != types[0] for x in types):
        return ""
    return types[0]


def local_ready_candidate(row, payload):
    # No video final-review acceptance mechanism exists yet. Legacy READY is not proof.
    return _field(row, "status") == "READY" and resolve_production_type(row, payload) in ("article", "micro_post")


def _sha(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def _recorded(order, render):
    if (not isinstance(render, dict) or render.get("status") != "RENDERED_PENDING_FINAL_REVIEW"
            or render.get("publish_authorized") is not False or render.get("final_review_required") is not True
            or not isinstance(render.get("receipt_path"), str) or not render["receipt_path"]):
        return False
    receipt = render.get("receipt")
    if not isinstance(receipt, dict):
        return False
    body = dict(receipt)
    claimed = body.pop("receipt_sha256", None)
    if (not _sha(claimed) or claimed != _digest(body)
            or body.get("schema") != "video-render-receipt-v1"
            or body.get("status") != "RENDERED_PENDING_FINAL_REVIEW" or body.get("publish_authorized") is not False
            or any(body.get(k) != order.get(k) for k in ("task_id", "trend_id", "order_sha256"))):
        return False
    artifacts = body.get("artifacts")
    if not isinstance(artifacts, dict) or set(artifacts) != set(LIMITS):
        return False
    if not all(isinstance(v, dict) and _sha(v.get("sha256")) and type(v.get("size")) is int
               and 0 < v["size"] <= LIMITS[k] and isinstance(v.get("path"), str) and v["path"]
               for k, v in artifacts.items()):
        return False
    bindings = body.get("clip_bindings")
    if not isinstance(bindings, list) or not 1 <= len(bindings) <= 20:
        return False
    ids = []
    for b in bindings:
        if (not isinstance(b, dict) or not isinstance(b.get("asset_id"), str)
                or b["asset_id"] not in order.get("suggested_asset_ids", [])
                or b.get("trend_id") != order["trend_id"] or not _sha(b.get("sha256"))
                or not _sha(b.get("license_snapshot_sha256"))):
            return False
        ids.append(b["asset_id"])
    return len(set(ids)) == len(ids)


def generation_day(value, tz=None):
    """Require an explicit offset and compare dates in the reporting timezone."""
    try:
        stamp = datetime.fromisoformat(value)
        if stamp.tzinfo is not None:
            return stamp.astimezone(tz or get_tz()).date().isoformat()
    except (TypeError, ValueError, OverflowError):
        pass
    return None


def video_cohort(rows, day, tz=None):
    """Count current metadata for successful scripts generated on day, not renders on day."""
    result = {"script_records": 0, "awaiting_render": 0, "receipt_registered": 0,
              "unverified_release_state": 0, "other_or_unverified": 0,
              "final_review_verified": None, "files_reverified": False,
              "scope": "generation_date_current_state"}
    for row in rows:
        try:
            payload = json.loads(_field(row, "payload_json") or "{}", object_pairs_hook=_unique_object,
                                 parse_constant=_invalid_constant)
            if not isinstance(payload, dict) or "video" not in _types(row, payload):
                continue
            gen = payload.get("generation")
            if (not isinstance(gen, dict) or gen.get("ok") is not True
                    or generation_day(gen.get("generated_at"), tz) != day):
                continue
        except (ValueError, TypeError, RecursionError):
            continue
        result["script_records"] += 1
        status = _field(row, "status")
        stage = "other_or_unverified"
        if status in ("READY", "RUNNING", "PUBLISHING", "UNKNOWN"):
            stage = "unverified_release_state"
        elif status == "QUALITY_PASSED" and resolve_production_type(row, payload) == "video":
            try:
                # Claim state is irrelevant to this read-only classification.
                _, order = _current_order(_field(row, "task_id"), (status, "video", _field(row, "trend_id"),
                                         None, None, _field(row, "payload_json")))
                render = payload.get("video_render")
                if render == {"status": "NOT_RENDERED", "publish_authorized": False} and render["publish_authorized"] is False:
                    stage = "awaiting_render"
                elif _recorded(order, render):
                    stage = "receipt_registered"
            except (ValueError, TypeError, KeyError, OverflowError):
                pass
        result[stage] += 1
    return result


def video_progress_lines(counters):
    progress = counters.get("video_production")
    if not isinstance(progress, dict):
        return ["- 视频制作进度：旧版报告未记录，未知。"]
    return ["- 视频制作进度（按文案生成日、当前状态；非当日成片产量）：",
            f"  - 视频文案记录：{progress.get('script_records', '未知')}",
            f"  - 等待制作：{progress.get('awaiting_render', '未知')}",
            f"  - 成片回执已登记、待终审：{progress.get('receipt_registered', '未知')}",
            f"  - 未验证发布流程状态：{progress.get('unverified_release_state', '未知')}",
            f"  - 其他或无法验证：{progress.get('other_or_unverified', '未知')}",
            "  - 成片终审：尚无验收机制；统计未重验文件及授权，不代表可发布。"]
