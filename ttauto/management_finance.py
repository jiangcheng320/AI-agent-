"""Read-only finance and work review summary for management snapshots."""
from collections import Counter
import sqlite3

from .operations_digest import digest
from .operations_archived_work_review import archived_work_review

SIGNALS = ("REVIEW_NEGATIVE_ATTRIBUTED_BALANCE", "REVIEW_ZERO_ATTRIBUTED_BALANCE",
           "OBSERVE_POSITIVE_ATTRIBUTED_BALANCE", "INSUFFICIENT_ACCOUNTING")


def _work_summary(path, objects, account, start, end, offset, financial):
    try:
        report = archived_work_review(path, objects, account, start, end, offset)
        periods = report["period_reviews"]
        if ([p["bundle_id"] for p in periods] != financial["bundle_ids"]
                or report["missing_intervals"] != financial["missing_intervals"]
                or report["archived_period_coverage_complete"] != financial["archived_period_coverage_complete"]):
            raise ValueError("archive selection changed between reads")
        counts = Counter(w["signal"] for p in periods for w in p["review"]["works"])
        if set(counts) - set(SIGNALS):
            raise ValueError("unexpected work review signal")
        return {"status": "READ_OK", "period_count": len(periods),
                "archived_period_coverage_complete": report["archived_period_coverage_complete"],
                "work_period_counts": {s: counts[s] for s in SIGNALS} if periods else None,
                "action_authorized": False}
    except (OSError, sqlite3.Error, ValueError, TypeError, OverflowError, RecursionError, KeyError):
        return {"status": "UNAVAILABLE_OR_INVALID", "action_authorized": False}


def finance_summary(path, objects, account, start, end, offset):
    r = digest(path, objects, account, start, end, offset)
    return {"archived_period_coverage_complete": r["archived_period_coverage_complete"],
            "missing_intervals": r["missing_intervals"], "bundle_count": len(r["bundle_ids"]),
            "declared_finance_subtotals": r["declared_finance_subtotals"],
            "declared_reconciled_net_fen": r["declared_reconciled_net_fen"],
            "traffic": r["traffic"], "source_authenticity_verified": False,
            "work_review": _work_summary(path, objects, account, start, end, offset, r)}
