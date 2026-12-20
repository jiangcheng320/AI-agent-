"""Offline CNY period reconciliation, based only on supplied accounting records."""
from __future__ import annotations

import argparse
from datetime import date
import json
from pathlib import Path
import sys

KINDS = ("revenue", "cost")
STATES = ("actual", "estimated", "unknown")


def _text(value, label):
    if not isinstance(value, str) or not value.strip() or value != value.strip():
        raise ValueError(f"invalid {label}")
    return value


def _date(value):
    result = date.fromisoformat(_text(value, "date"))
    if result.isoformat() != value:
        raise ValueError("date must be YYYY-MM-DD")
    return result


def _unique_object(pairs):
    out = {}
    for key, value in pairs:
        if key in out:
            raise ValueError("duplicate JSON key")
        out[key] = value
    return out


def _invalid_constant(value):
    raise ValueError("nonfinite JSON constant")


def reconcile(document):
    """Calculate declared-period totals; never treat estimates as actuals.

    Input is a normalized snapshot, not a platform API or verified invoice.
    Whole-account net is conditional on supplied coverage declarations.
    Work balances exclude unallocated costs and are not net profit.
    """
    if not isinstance(document, dict) or document.get("schema") != "finance-v1":
        raise ValueError("invalid schema")
    account = _text(document.get("account_id"), "account_id")
    if document.get("currency") != "CNY":
        raise ValueError("only CNY minor units supported")
    start, end = _date(document.get("start")), _date(document.get("end"))
    if start > end:
        raise ValueError("invalid period")
    coverage = document.get("coverage")
    if not isinstance(coverage, dict):
        raise ValueError("missing coverage")
    declared = {}
    for kind in KINDS:
        item = coverage.get(kind)
        if not isinstance(item, dict) or type(item.get("complete")) is not bool:
            raise ValueError("invalid coverage declaration")
        declared[kind] = item["complete"]
        if item["complete"]:
            _text(item.get("evidence_ref"), "coverage evidence_ref")
    records = document.get("records")
    if not isinstance(records, list):
        raise ValueError("records must be a list")

    def bucket():
        return {"actual_fen": 0, "estimated_fen": 0, "unresolved_count": 0,
                "actual_count": 0, "estimated_count": 0}

    def pair():
        return {kind: bucket() for kind in KINDS}

    total, unallocated, works = pair(), pair(), {}
    seen = set()
    for row in records:
        if not isinstance(row, dict):
            raise ValueError("invalid record")
        if row.get("account_id") != account:
            raise ValueError("record account mismatch")
        if not start <= _date(row.get("date")) <= end:
            raise ValueError("record outside period")
        kind, state = row.get("kind"), row.get("state")
        if kind not in KINDS or state not in STATES:
            raise ValueError("invalid record kind or state")
        source = _text(row.get("source"), "source")
        record_id = _text(row.get("record_id"), "record_id")
        identity = (source, record_id)
        if identity in seen:
            raise ValueError("duplicate accounting record")
        seen.add(identity)
        _text(row.get("evidence_ref"), "record evidence_ref")
        work = row.get("work_id")
        if work is not None:
            _text(work, "work_id")
        amount = row.get("amount_fen")
        if state == "unknown":
            if amount is not None:
                raise ValueError("unknown amount must be null")
        elif type(amount) is not int or amount < 0:
            raise ValueError("amount must be nonnegative integer fen")
        target = unallocated if work is None else works.setdefault(work, pair())
        for b in (total[kind], target[kind]):
            if state == "unknown":
                b["unresolved_count"] += 1
            else:
                b[state + "_fen"] += amount
                b[state + "_count"] += 1
    complete = {kind: declared[kind] and not total[kind]["unresolved_count"]
                and not total[kind]["estimated_count"] for kind in KINDS}
    known = all(complete.values())
    result = {"schema": "finance-report-v1", "account_id": account, "currency": "CNY",
              "start": start.isoformat(), "end": end.isoformat(),
              "coverage_declared": declared, "coverage_evidence": coverage,
              "complete_by_declaration": complete,
              "source_authenticity_verified": False, "records_count": len(records),
              "totals": total, "unallocated": unallocated,
              "declared_reconciled_net_fen": total["revenue"]["actual_fen"] - total["cost"]["actual_fen"] if known else None,
              "works": {}}
    for work, entries in sorted(works.items()):
        result["works"][work] = {"totals": entries,
            "recorded_attributed_balance_fen": (entries["revenue"]["actual_fen"] - entries["cost"]["actual_fen"]
                if known else None)}
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("snapshot", type=Path)
    args = parser.parse_args(argv)
    try:
        document = json.loads(args.snapshot.read_text(encoding="utf-8"),
                              object_pairs_hook=_unique_object, parse_constant=_invalid_constant)
        report = reconcile(document)
    except (OSError, ValueError, TypeError, RecursionError) as exc:
        print(f"invalid snapshot: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False))
    return 0 if report["declared_reconciled_net_fen"] is not None else 1


if __name__ == "__main__":
    raise SystemExit(main())
