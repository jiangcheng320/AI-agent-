"""Read-only daily or multi-day digest of locally audited operations history."""
from __future__ import annotations

import argparse
from contextlib import closing
from datetime import datetime, time, timedelta
import json
from pathlib import Path
import sqlite3
import sys

from .evidence_audit import _decode, _digest, audit
from .finance import _date, _text
from .metrics import METRICS, _instant
from .operations import _offset
from .operations_history import _check, _connect


def audited_periods(path, object_dir, account_id, start_date, end_date, accounting_offset, *, retain_inputs=False, max_periods=None):
    """Summarize whole archived bundles, never extrapolate missing intervals.

    Recheck original bytes, external evidence, stored report and indexed metadata.
    This is local consistency only, not independent financial authentication.
    """
    account = _text(account_id, "account_id")
    tz = _offset(accounting_offset)
    first, last = _date(start_date), _date(end_date)
    if first > last:
        raise ValueError("invalid date range")
    start = datetime.combine(first, time.min, tzinfo=tz)
    end = datetime.combine(last + timedelta(days=1), time.min, tzinfo=tz)
    periods, gaps, seen_bills = [], [], set()
    cursor = start
    with closing(_connect(path, "ro")) as db:
        _check(db)
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        for row in db.execute("SELECT * FROM bundles WHERE account_id=? ORDER BY start_at, bundle_id", (account,)):
            a, b = _instant(row["start_at"]), _instant(row["end_at"])
            if a >= b:
                raise ValueError("invalid archived interval")
            if b <= start or a >= end:
                continue
            if a < start or b > end:
                raise ValueError("requested range cuts an archived bundle; no prorating")
            if a < cursor:
                raise ValueError("overlapping archived periods")
            if row["accounting_offset"] != accounting_offset:
                raise ValueError("accounting offset mismatch")
            if cursor < a:
                gaps.append({"start": cursor.isoformat(), "end": a.isoformat()})
            raw = tuple(row[k] for k in ("finance", "metrics", "manifest"))
            bundle_id = _digest(":".join(_digest(part) for part in raw).encode("ascii"))
            if bundle_id != row["bundle_id"]:
                raise ValueError("archived bundle digest mismatch")
            report = audit(raw[0], raw[1], _decode(raw[2]), object_dir)
            checked = report["local_evidence_audit"]
            if not (checked["all_required_digests_match"] and checked["all_supplied_work_receipts_match"]):
                raise ValueError("archived evidence no longer consistent")
            if (report["account_id"] != account or report["start"] != row["start_at"]
                    or report["end"] != row["end_at"] or report["accounting_offset"] != accounting_offset
                    or report != _decode(row["report_json"].encode("utf-8"))):
                raise ValueError("archived report or metadata mismatch")
            for bill in _decode(raw[0])["records"]:
                key = (bill["source"], bill["record_id"])
                if key in seen_bills:
                    raise ValueError("duplicate bill across selected periods")
                seen_bills.add(key)
            if max_periods is not None and len(periods) >= max_periods:
                raise ValueError("too many archived periods")
            item = {"bundle_id": bundle_id, "report": report}
            if retain_inputs:
                item.update(finance=_decode(raw[0]), metrics=_decode(raw[1]), manifest=_decode(raw[2]))
            periods.append(item)
            cursor = b
    if cursor < end:
        gaps.append({"start": cursor.isoformat(), "end": end.isoformat()})
    return periods, gaps


def digest(path, object_dir, account_id, start_date, end_date, accounting_offset):
    """Summarize whole locally audited archived bundles without extrapolation."""
    periods, gaps = audited_periods(path, object_dir, account_id, start_date, end_date, accounting_offset)
    account = account_id
    issues = []
    coverage = bool(periods) and not gaps
    reports = [p["report"] for p in periods]
    finance = {}
    for kind in ("revenue", "cost"):
        buckets = [r["finance"]["totals"][kind] for r in reports]
        finance[kind] = {field: sum(b[field] for b in buckets) if buckets else None
                         for field in ("actual_fen", "estimated_fen", "unresolved_count", "actual_count", "estimated_count")}
        # No observed actual amount is not zero unless the entire requested
        # interval is covered and this kind is complete by declaration.
        if not finance[kind]["actual_count"] and not (
                coverage and all(r["finance"]["complete_by_declaration"][kind] for r in reports)):
            finance[kind]["actual_fen"] = None
    complete = coverage and all(r["finance"]["declared_reconciled_net_fen"] is not None for r in reports)
    traffic = {}
    for metric in METRICS:
        stats = [r["metrics"]["observed_work_totals"][metric] for r in reports]
        known = [s["known_delta_subtotal"] for s in stats if s["known_delta_subtotal"] is not None]
        continuous = coverage and all(s["complete_for_supplied_works"] for s in stats)
        for previous, following in zip(reports, reports[1:]):
            p, q = previous["metrics"], following["metrics"]
            if previous["end"] != following["start"]:
                continuous = False
                continue
            if p["source"] != q["source"] or p["works"].keys() != q["works"].keys():
                issues.append({"metric": metric, "boundary": following["start"], "reason": "source_or_work_set_changed"})
                continuous = False
                continue
            for key in sorted(p["works"]):
                x, y = p["works"][key], q["works"][key]
                old, new = x["end_cumulative"], y["start_cumulative"]
                if (x["content_type"] != y["content_type"] or old is None or new is None
                        or old[metric] is None or new[metric] is None or old[metric] != new[metric]):
                    issues.append({"metric": metric, "boundary": following["start"], "work_id": key,
                                   "reason": "counter_boundary_not_consistent"})
                    continuous = False
        traffic[metric] = {"known_period_subtotal": sum(known) if known else None,
                           "continuous_supplied_work_delta": sum(known) if continuous else None,
                           "continuous_for_supplied_works": bool(continuous)}
    return {"schema": "operations-digest-v1", "account_id": account,
            "start_date": start_date, "end_date": end_date, "accounting_offset": accounting_offset,
            "archived_period_coverage_complete": coverage, "missing_intervals": gaps,
            "bundle_ids": [p["bundle_id"] for p in periods], "declared_finance_subtotals": finance,
            "declared_reconciled_net_fen": sum(r["finance"]["declared_reconciled_net_fen"] for r in reports) if complete else None,
            "traffic": traffic, "boundary_issues": issues,
            "source_authenticity_verified": False, "account_coverage_verified": False,
            "work_identity_verified": False, "strategy_eligible": False}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("object_dir", type=Path)
    for name in ("account_id", "start_date", "end_date", "accounting_offset"):
        parser.add_argument(name)
    args = parser.parse_args(argv)
    try:
        report = digest(args.archive, args.object_dir, args.account_id, args.start_date,
                        args.end_date, args.accounting_offset)
        output = json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False)
    except (OSError, sqlite3.Error, ValueError, TypeError, OverflowError, RecursionError) as exc:
        print(f"digest refused: {exc}", file=sys.stderr)
        return 2
    print(output)
    return 0 if report["archived_period_coverage_complete"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
