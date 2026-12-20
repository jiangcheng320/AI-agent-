"""Per-task exception guard for daily_prepare (orchestration only; no product code).

A single candidate's unexpected exception (e.g. OverflowError from a bad
updated_at) is recorded as a failure and the next candidate may continue.
Cost-cap aborts are never swallowed: they must stop the whole daily run.
"""
from __future__ import annotations

from typing import Any, Callable, Dict, Optional, Tuple


class CostCapAbort(Exception):
    """Daily cost cap reached; the run must stop."""

    def __init__(self, rec: Optional[dict] = None, message: str = "COST_CAP"):
        super().__init__(message)
        self.rec = rec or {}


def record_task_exception(rec: Dict[str, Any], exc: BaseException, *, stage: str = "exception") -> Dict[str, Any]:
    rec = dict(rec or {})
    rec["result"] = "FAIL"
    rec["stage"] = stage
    rec["exc_type"] = type(exc).__name__
    rec["reason"] = f"{type(exc).__name__}: {exc}"
    return rec


def is_cost_cap(exc: BaseException) -> bool:
    if isinstance(exc, CostCapAbort):
        return True
    name = type(exc).__name__
    if name in {"CostCapExceeded", "CostCapAbort"}:
        return True
    return "COST_CAP" in str(exc)


def run_guarded_task(
    fn: Callable[[], Dict[str, Any]],
    rec: Optional[Dict[str, Any]] = None,
    *,
    stage: str = "exception",
) -> Tuple[str, Dict[str, Any]]:
    """Run fn(). Returns ("ok", rec), ("fail", rec), or raises CostCapAbort.

    Never swallows a cost-cap abort.
    """
    rec = dict(rec or {})
    try:
        out = fn()
        if isinstance(out, dict):
            rec.update(out)
        return "ok", rec
    except CostCapAbort:
        raise
    except Exception as exc:
        if is_cost_cap(exc):
            rec = record_task_exception(rec, exc, stage="cost_cap")
            rec["reason"] = "COST_CAP"
            raise CostCapAbort(rec) from exc
        return "fail", record_task_exception(rec, exc, stage=stage)
