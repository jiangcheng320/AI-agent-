"""Read-only multi-period work diagnosis from locally re-audited evidence."""
import argparse
import json
from pathlib import Path
import sqlite3
import sys

from .metrics import _instant
from .operations_archived_work_review import archived_work_review

MIN_PERIODS = 3


def diagnose_works(path, object_dir, account_id, start_date, end_date, accounting_offset):
    source = archived_work_review(path, object_dir, account_id, start_date, end_date, accounting_offset)
    periods = source["period_reviews"]
    intervals = [(_instant(p["review"]["start"]), _instant(p["review"]["end"])) for p in periods]
    equal_contiguous = bool(intervals) and len({b - a for a, b in intervals}) == 1 and all(
        a[1] == b[0] for a, b in zip(intervals, intervals[1:]))
    common = []
    if not source["archived_period_coverage_complete"]:
        common.append("incomplete_period_coverage")
    if len(periods) < MIN_PERIODS:
        common.append("too_few_periods")
    if not equal_contiguous:
        common.append("unequal_or_discontinuous_periods")
    by_period = [{w["work_id"]: w for w in p["review"]["works"]} for p in periods]
    rows = []
    for work_id in sorted(set().union(*(p.keys() for p in by_period))):
        works = [p.get(work_id) for p in by_period]
        present = [w for w in works if w is not None]
        reasons = list(common)
        if len(present) != len(periods):
            reasons.append("work_missing_in_period")
        if len({(w["content_type"], w["local_receipt"]["sha256"]) for w in present}) != 1:
            reasons.append("work_receipt_or_type_changed")
        if any(w["declared_attributed_balance_fen"] is None for w in present):
            reasons.append("incomplete_attributed_accounting")
        observations = []
        for p, w in zip(periods, works):
            observations.append({"bundle_id": p["bundle_id"], "balance_fen": None if w is None else w["declared_attributed_balance_fen"]})
        revenue = cost = balance = None
        checks = []
        signal = "INSUFFICIENT_COMPARABLE_DATA"
        if not reasons:
            revenue = sum(w["declared_attributed_revenue_fen"] for w in present)
            cost = sum(w["declared_attributed_cost_fen"] for w in present)
            balance = revenue - cost
            if all(w["declared_attributed_balance_fen"] < 0 for w in present):
                signal = "REVIEW_PERSISTENT_NEGATIVE_ATTRIBUTED_BALANCE"
                if revenue == 0 and cost > 0:
                    checks.append("REVIEW_SETTLEMENT_OR_MONETIZATION_WITH_RECORDED_COST")
                else:
                    checks.append("REVIEW_REVENUE_AND_COST_ATTRIBUTION")
                if any(w["interval_traffic"] is None for w in present):
                    checks.append("REVIEW_MISSING_TRAFFIC_COUNTERS")
                elif all(w["interval_traffic"] == 0 for w in present):
                    checks.append("REVIEW_ZERO_OBSERVED_TRAFFIC")
            else:
                signal = "OBSERVE_NO_PERSISTENT_NEGATIVE_BALANCE"
        rows.append({"work_id": work_id, "periods": observations, "limitations": reasons,
                     "declared_attributed_revenue_fen": revenue, "declared_attributed_cost_fen": cost,
                     "declared_attributed_balance_fen": balance, "signal": signal,
                     "review_checks": checks, "action_authorized": False})
    negative = sorted((r for r in rows if r["signal"] == "REVIEW_PERSISTENT_NEGATIVE_ATTRIBUTED_BALANCE"),
                      key=lambda r: (r["declared_attributed_balance_fen"], r["work_id"]))
    return {"schema": "operations-work-diagnosis-v1", "account_id": account_id,
            "start_date": start_date, "end_date": end_date, "accounting_offset": accounting_offset,
            "bundle_ids": [p["bundle_id"] for p in periods], "missing_intervals": source["missing_intervals"],
            "archived_period_coverage_complete": source["archived_period_coverage_complete"],
            "minimum_periods": MIN_PERIODS, "limitations": common, "works": rows,
            "persistent_negative_review_order": [r["work_id"] for r in negative],
            "source_authenticity_verified": False, "work_identity_verified": False,
            "account_coverage_verified": False, "traffic_continuity_verified": False,
            "causal_effect_verified": False, "strategy_eligible": False, "action_authorized": False}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("object_dir", type=Path)
    for name in ("account_id", "start_date", "end_date", "accounting_offset"):
        parser.add_argument(name)
    args = parser.parse_args(argv)
    try:
        result = diagnose_works(args.archive, args.object_dir, args.account_id, args.start_date,
                                args.end_date, args.accounting_offset)
        output = json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False)
    except (OSError, sqlite3.Error, ValueError, TypeError, OverflowError, RecursionError, KeyError) as exc:
        print(f"work diagnosis refused: {exc}", file=sys.stderr)
        return 2
    print(output)
    return 0 if result["archived_period_coverage_complete"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
