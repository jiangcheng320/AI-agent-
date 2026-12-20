"""Read-only cost reporting and admission checks for the daily orchestrator."""
from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Callable


def _money(value: object) -> bool:
    return type(value) in (int, float) and math.isfinite(value) and value >= 0


def _unknown(status: str, subtotal: float | None = None,
             unknown_calls: int | None = None) -> dict:
    # Never present a partial estimate as the complete cost.
    return {
        "cost_status": status,
        "cost_complete": False,
        "total_yuan": None,
        "known_estimated_yuan": subtotal,
        "unknown_cost_calls": unknown_calls,
        "remaining_yuan": 0.0,
    }


def read_cost_snapshot(path: Path, compute: Callable[[dict], dict]) -> dict:
    """Recalculate from records, never trust cached spend; never mutate the ledger.

    A missing ledger cannot distinguish first startup from lost history. The
    orchestrator must stop until an operator provisions or restores the ledger.
    This checks covered usage estimates, not a provider's actual invoice.
    """
    try:
        if path.is_symlink():
            return _unknown("INVALID_LEDGER")
        doc = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return _unknown("MISSING_LEDGER")
    except (OSError, UnicodeError, ValueError, RecursionError):
        return _unknown("UNREADABLE_LEDGER")
    if not isinstance(doc, dict) or not isinstance(doc.get("calls"), list) or any(
        not isinstance(record, dict) for record in doc["calls"]
    ):
        return _unknown("INVALID_LEDGER")
    try:
        result = compute(doc)
        subtotal = result["total_yuan"]
        count = result["unknown_cost_calls"]
        cap = result["cap_yuan"]
        complete = result["cost_complete"]
        if (not _money(subtotal) or not _money(cap) or type(count) is not int
                or count < 0 or type(complete) is not bool or complete != (count == 0)):
            return _unknown("INVALID_ESTIMATE")
    except (KeyError, TypeError, ValueError, OverflowError, ArithmeticError):
        return _unknown("INVALID_ESTIMATE")
    if not complete:
        return _unknown("UNRESOLVED_COST", subtotal, count)
    return {**result, "cost_status": "ESTIMATED", "known_estimated_yuan": subtotal,
            "remaining_yuan": max(0.0, round(cap - subtotal, 6))}


def cost_stop_required(snapshot: dict) -> bool:
    """Zero remaining budget or an incomplete ledger blocks further work."""
    remaining = snapshot.get("remaining_yuan")
    return not (snapshot.get("cost_complete") is True and _money(remaining) and remaining > 0)


def estimated_cost_delta(before: object, after: object) -> float | None:
    """Return no estimate for missing, invalid or decreasing cumulative totals."""
    if not (_money(before) and _money(after)) or after < before:
        return None
    return round(after - before, 6)
