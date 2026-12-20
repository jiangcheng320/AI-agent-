"""Capture redacted Ark chat and image-generation usage. Never logs keys or bodies."""
from __future__ import annotations

import json
import math
import os
import re
import sys
import tempfile
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any

if __name__ == "__main__":
    from activation import require_live_hooks_path

    require_live_hooks_path(__file__)

CAPTURE_PATH = Path(
    os.environ.get("TTAUTO_API_CAPTURE", "/workspace/daily_run/logs/api_capture.json")
)
COST_CAP = float(os.environ.get("TTAUTO_COST_CAP_YUAN", "8"))
# Conservative reserved cost before starting a call, so we stop *before* overspend.
RESERVE_CHAT = float(os.environ.get("TTAUTO_RESERVE_CHAT_YUAN", "0.50"))
RESERVE_IMAGE = float(os.environ.get("TTAUTO_RESERVE_IMAGE_YUAN", "0.12"))
INPUT_YUAN_PER_M = 6.0
OUTPUT_YUAN_PER_M = 30.0
IMAGE_YUAN = 0.12


def _redact(s: str) -> str:
    for envn in ("TTAUTO_LLM_API_KEY", "TTAUTO_IMAGE_API_KEY"):
        key = os.environ.get(envn) or ""
        if key:
            s = s.replace(key, "[REDACTED_API_KEY]")
    s = re.sub(r"(?i)(Bearer\s+)\S+", r"\1[REDACTED]", s)
    return s


class CostLedgerUnavailable(RuntimeError):
    """Budget safety abort, not evidence that the monetary cap was reached."""


@contextmanager
def _ledger_lock():
    """Nonblocking OS lock on a stable sidecar, not the replaced JSON inode.

    All capture writers must cooperate on the same local filesystem path.
    Contention stops the operation safely; never delete the lock file to retry.
    The lock is released when its handle closes, including process exit.
    """
    try:
        parent = CAPTURE_PATH.parent.resolve()
        parent.mkdir(parents=True, exist_ok=True)
        if CAPTURE_PATH.is_symlink():
            raise OSError("ledger symlink is not supported")
        lock_path = parent / (CAPTURE_PATH.name + ".lock")
        if lock_path.is_symlink():
            raise OSError("lock symlink is not supported")
        handle = lock_path.open("a+b")
    except OSError:
        raise CostLedgerUnavailable("COST_CAP: cost ledger lock unavailable") from None
    with handle:
        try:
            if os.name == "nt":
                import msvcrt
                # Windows locks a byte range; always use byte zero.
                if handle.seek(0, os.SEEK_END) == 0:
                    handle.write(b"\0")
                    handle.flush()
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (OSError, ImportError):
            raise CostLedgerUnavailable("COST_CAP: cost ledger lock busy or unavailable") from None
        yield


def _load() -> dict:
    try:
        doc = json.loads(CAPTURE_PATH.read_text(encoding="utf-8"))
    except FileNotFoundError:
        # A genuinely absent ledger is a valid first run; a dangling link is not.
        if CAPTURE_PATH.is_symlink():
            raise CostLedgerUnavailable("COST_CAP: cost ledger link unavailable; refuse paid calls") from None
        return {"calls": []}
    except (OSError, UnicodeError, ValueError, RecursionError):
        # Never silently discard existing usage history or expose its contents.
        raise CostLedgerUnavailable("COST_CAP: cost ledger unreadable; refuse paid calls") from None
    if not isinstance(doc, dict) or not isinstance(doc.get("calls"), list) or any(
        not isinstance(record, dict) for record in doc["calls"]
    ):
        raise CostLedgerUnavailable("COST_CAP: invalid cost ledger structure; refuse paid calls")
    return doc


def _save(doc: dict) -> None:
    # Replace atomically in the same directory; a failed write must not truncate
    # the previous ledger. This does not serialize concurrent writers.
    CAPTURE_PATH.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=CAPTURE_PATH.parent,
            prefix=f".{CAPTURE_PATH.name}.", suffix=".tmp", delete=False,
        ) as out:
            temporary = Path(out.name)
            out.write(json.dumps(doc, ensure_ascii=False, indent=2) + "\n")
            out.flush()
            os.fsync(out.fileno())
        os.replace(temporary, CAPTURE_PATH)
    except (OSError, ValueError, TypeError, RecursionError):
        raise CostLedgerUnavailable("COST_CAP: cost ledger write failed; refuse paid calls") from None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _valid_count(value: Any) -> bool:
    return type(value) is int and value >= 0


def _usage_value(usage: dict, primary: str, alias: str) -> Any:
    # Preserve a legitimate zero, and reject inconsistent duplicate fields.
    first, second = usage.get(primary), usage.get(alias)
    if first is not None and second is not None and first != second:
        return None
    return first if first is not None else second


def compute_spend(doc: dict) -> dict:
    text_in = text_out = 0
    images_ok = 0
    by_model: dict[str, dict] = {}
    unknown_cost_calls = 0
    for rec in doc.get("calls") or []:
        kind = rec.get("kind")
        if kind not in ("chat", "image_generation") or rec.get("blocked_before_send") is True:
            continue
        model = rec.get("model")
        model = model if isinstance(model, str) and model else "(unknown)"
        slot = by_model.setdefault(model, {"chat": 0, "image_generation": 0, "prompt_tokens": 0, "completion_tokens": 0, "images_ok": 0})
        slot[kind] += 1
        status = rec.get("http_status")
        if (rec.get("cost_pending") or type(status) is not int or
                not 200 <= status < 300 or rec.get("has_error")):
            unknown_cost_calls += 1
            continue
        if kind == "chat":
            u = rec.get("usage")
            if not isinstance(u, dict):
                unknown_cost_calls += 1
                continue
            pin = _usage_value(u, "prompt_tokens", "input_tokens")
            cout = _usage_value(u, "completion_tokens", "output_tokens")
            if not (_valid_count(pin) and _valid_count(cout)):
                unknown_cost_calls += 1
                continue
            slot["prompt_tokens"] += pin
            slot["completion_tokens"] += cout
            text_in += pin
            text_out += cout
        else:
            count = rec.get("image_count")
            if not _valid_count(count) or count == 0:
                unknown_cost_calls += 1
                continue
            slot["images_ok"] += count
            images_ok += count
    text_yuan = text_in * INPUT_YUAN_PER_M / 1_000_000 + text_out * OUTPUT_YUAN_PER_M / 1_000_000
    image_yuan = images_ok * IMAGE_YUAN
    total = text_yuan + image_yuan
    return {
        "prompt_tokens": text_in,
        "completion_tokens": text_out,
        "images_ok": images_ok,
        "text_yuan": round(text_yuan, 6),
        "image_yuan": round(image_yuan, 6),
        "total_yuan": round(total, 6),
        "by_model": by_model,
        "cap_yuan": COST_CAP,
        # total_yuan is the known estimated subtotal, never a settled bill.
        "cost_complete": unknown_cost_calls == 0,
        "unknown_cost_calls": unknown_cost_calls,
        "remaining_yuan": 0.0 if unknown_cost_calls else round(COST_CAP - total, 6),
    }


class CostCapExceeded(RuntimeError):
    def __init__(self, kind: str, spend: dict, reserve: float):
        self.kind = kind
        self.spend = spend
        self.reserve = reserve
        super().__init__(
            f"COST_CAP: refuse {kind} call; spend={spend['total_yuan']} reserve={reserve} cap={COST_CAP}"
        )


def install() -> None:
    import requests

    orig = requests.Session.post

    def wrapped(self, url, *args, **kwargs):  # type: ignore[no-untyped-def]
        url_s = _redact(str(url).split("?", 1)[0])
        kind = "unknown"
        if "images/generations" in url_s:
            kind = "image_generation"
        elif "chat/completions" in url_s:
            kind = "chat"
        # Persist intent before sending: an interruption or failed final save
        # leaves a pending cost record, not an apparently free request.
        paid = kind in ("chat", "image_generation")
        request_id = None
        if paid:
            with _ledger_lock():
                doc = _load()
                spend = compute_spend(doc)
                reserve = RESERVE_IMAGE if kind == "image_generation" else RESERVE_CHAT
                if not math.isfinite(COST_CAP) or COST_CAP < 0 or not math.isfinite(reserve) or reserve <= 0:
                    raise CostLedgerUnavailable("COST_CAP: invalid budget configuration; refuse paid calls")
                if not spend["cost_complete"]:
                    raise CostLedgerUnavailable("COST_CAP: prior call cost unresolved; refuse paid calls")
                if spend["total_yuan"] + reserve > COST_CAP + 1e-12:
                    rec = {
                        "kind": kind,
                        "url": url_s,
                        "blocked_before_send": True,
                        "reason": "COST_CAP",
                        "spend_before": spend,
                        "reserve": reserve,
                    }
                    doc["calls"].append(rec)
                    doc["blocked_by_cost_cap"] = True
                    doc["spend"] = spend
                    _save(doc)
                    raise CostCapExceeded(kind, spend, reserve)
                request_id = uuid.uuid4().hex
                doc["calls"].append({"kind": kind, "url": url_s, "request_id": request_id, "cost_pending": True})
                doc["spend"] = compute_spend(doc)
                _save(doc)
        rec: dict[str, Any] = {"kind": kind, "url": url_s}
        if paid:
            rec["request_id"] = request_id
        try:
            resp = orig(self, url, *args, **kwargs)
        except Exception:
            if paid:
                raise CostLedgerUnavailable("COST_CAP: request outcome unresolved; refuse further paid calls") from None
            raise
        rec["http_status"] = int(getattr(resp, "status_code", 0) or 0)
        try:
            data = resp.json() if hasattr(resp, "json") else {}
        except Exception:
            data = {}
        if not isinstance(data, dict):
            data = {}
        usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
        rec["usage"] = {
            "prompt_tokens": _usage_value(usage, "prompt_tokens", "input_tokens"),
            "completion_tokens": _usage_value(usage, "completion_tokens", "output_tokens"),
            "total_tokens": usage.get("total_tokens"),
            "generated_images": usage.get("generated_images") or usage.get("output_images"),
        }
        rec["model"] = _redact(str(data.get("model") or ""))
        payload = data.get("data")
        rec["image_count"] = len(payload) if isinstance(payload, list) else 0
        rec["has_error"] = bool(data.get("error"))
        err = data.get("error") if isinstance(data.get("error"), dict) else {}
        rec["error_code"] = _redact(str(err.get("code") or err.get("type") or data.get("code") or ""))
        rec["error_message"] = _redact(str(err.get("message") or err.get("msg") or ""))
        blob = (rec["error_code"] + " " + rec["error_message"]).lower()
        if "vision_no_api_key" in blob or rec["error_code"] == "VISION_NO_API_KEY":
            rec["config_error"] = "VISION_NO_API_KEY"
        if "modelnotconfigured" in blob.replace(" ", "") or "ModelNotConfigured" in rec["error_code"]:
            rec["config_error"] = "ModelNotConfigured"
        with _ledger_lock():
            doc = _load()
            if paid:
                matches = [i for i, entry in enumerate(doc["calls"])
                           if entry.get("request_id") == request_id and entry.get("cost_pending") is True]
                if len(matches) != 1:
                    raise CostLedgerUnavailable("COST_CAP: pending cost record missing or ambiguous")
                doc["calls"][matches[0]] = rec
            else:
                doc["calls"].append(rec)
            if kind == "image_generation":
                doc["image_generation_calls"] = int(doc.get("image_generation_calls") or 0) + 1
            doc["spend"] = compute_spend(doc)
            _save(doc)
            if paid and not doc["spend"]["cost_complete"]:
                raise CostLedgerUnavailable("COST_CAP: response cost unresolved; refuse further paid calls")
        return resp

    requests.Session.post = wrapped  # type: ignore[method-assign]


def main() -> int:
    repo = Path("/workspace/daily_run/repo_632cd35")
    os.chdir(repo)
    sys.path.insert(0, str(repo))
    hooks = Path("/workspace/daily_run/hooks")
    if str(hooks) not in sys.path:
        sys.path.insert(0, str(hooks))
    install()
    import runpy
    argv = sys.argv[1:]
    if not argv:
        print("usage: capture_api.py <script-or-main.py> <args...>", file=sys.stderr)
        return 2
    target = argv[0]
    sys.argv = argv
    try:
        runpy.run_path(target, run_name="__main__")
        return 0
    except SystemExit as exc:
        code = exc.code
        if code is None:
            return 0
        if isinstance(code, int):
            return code
        return 1
    except (CostCapExceeded, CostLedgerUnavailable) as exc:
        print(str(exc), file=sys.stderr)
        return 3


if __name__ == "__main__":
    raise SystemExit(main())
