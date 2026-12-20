"""Read-only joint work accounting and traffic report from normalized snapshots."""
from __future__ import annotations

import argparse
from datetime import datetime, time, timedelta, timezone
import json
from pathlib import Path
import re
import sys

from .finance import reconcile, _date, _unique_object, _invalid_constant
from .metrics import summarize, _instant


def _offset(value):
    if not isinstance(value, str) or not re.fullmatch(r"[+-](?:0[0-9]|1[0-4]):[0-5][0-9]", value):
        raise ValueError("accounting_offset must be an explicit +/-HH:MM")
    hours, minutes = int(value[1:3]), int(value[4:6])
    if (hours == 14 and minutes) or value == "-00:00":
        raise ValueError("invalid accounting_offset")
    return timezone(timedelta(minutes=(hours * 60 + minutes) * (-1 if value[0] == "-" else 1)))


def analyze(finance_document, metrics_document):
    """Join supplied IDs and exact periods, not verified identities or causal ROI."""
    finance = reconcile(finance_document)
    metrics = summarize(metrics_document)
    if finance["account_id"] != metrics["account_id"]:
        raise ValueError("account mismatch between snapshots")
    offset = finance_document.get("accounting_offset")
    tz = _offset(offset)
    start = datetime.combine(_date(finance["start"]), time.min, tzinfo=tz)
    end = datetime.combine(_date(finance["end"]) + timedelta(days=1), time.min, tzinfo=tz)
    if start != _instant(metrics["start"]) or end != _instant(metrics["end"]):
        raise ValueError("finance and metrics periods do not match")
    fw, mw = finance["works"], metrics["works"]
    works = {}
    evidence = {}
    for record in finance_document["records"]:
        evidence.setdefault(record.get("work_id"), []).append({
            name: record[name] for name in ("source", "record_id", "evidence_ref", "kind", "state")})
    for key in sorted(fw.keys() | mw.keys()):
        f, m = fw.get(key), mw.get(key)
        status = "matched" if f is not None and m is not None else "finance_only" if f is not None else "metrics_only"
        # A missing kind is not proof of zero cost or zero revenue for a work.
        balance = None
        if status == "matched" and all(finance["complete_by_declaration"].values()):
            if all(f["totals"][kind]["actual_count"] > 0 for kind in ("revenue", "cost")):
                balance = f["recorded_attributed_balance_fen"]
        works[key] = {"join_status": status, "content_type": m["content_type"] if m else None,
                      "traffic": m, "finance": f, "finance_evidence": evidence.get(key, []),
                      "comparable_attributed_balance_fen": balance}
    # Rank only matched works with both declared actual revenue and cost rows.
    # This does not rank true work profitability or support automated decisions.
    ranked = sorted((key for key, work in works.items() if work["comparable_attributed_balance_fen"] is not None),
                    key=lambda key: (-works[key]["comparable_attributed_balance_fen"], key))
    return {"schema": "operations-report-v1", "account_id": finance["account_id"],
            "accounting_offset": offset, "start": metrics["start"], "end": metrics["end"],
            "source_authenticity_verified": False, "work_identity_verified": False,
            "account_coverage_verified": False, "strategy_eligible": False,
            "finance": finance, "metrics": metrics, "works": works,
            "unallocated_finance_evidence": evidence.get(None, []),
            "join_counts": {status: sum(w["join_status"] == status for w in works.values())
                            for status in ("matched", "finance_only", "metrics_only")},
            "declared_attributed_balance_order": ranked}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("finance_snapshot", type=Path)
    parser.add_argument("metrics_snapshot", type=Path)
    args = parser.parse_args(argv)
    try:
        docs = [json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_unique_object,
                           parse_constant=_invalid_constant)
                for path in (args.finance_snapshot, args.metrics_snapshot)]
        report = analyze(*docs)
        output = json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False)
    except (OSError, ValueError, TypeError, OverflowError, RecursionError) as exc:
        print(f"invalid snapshots: {exc}", file=sys.stderr)
        return 2
    print(output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
