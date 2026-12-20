"""Read-only trend signals from re-audited archive bundles and optional category evidence."""
import argparse
import json
from pathlib import Path
import sqlite3
import sys

from .evidence_audit import _decode, _digest, _read
from .operations_digest import audited_periods
from .operations_trends import compare_periods


def _categories(period, object_dir):
    report, manifest = period["report"], period["manifest"]
    rows = []
    for work in sorted(report["works"]):
        ref = "category:" + work
        if ref not in manifest["objects"]:
            continue
        digest = manifest["objects"][ref]
        raw = _read(Path(object_dir) / digest)
        if _digest(raw) != digest:
            raise ValueError("category evidence digest mismatch")
        data = _decode(raw)
        if (not isinstance(data, dict) or data.get("schema") != "work-category-evidence-v1"
                or data.get("account_id") != report["account_id"] or data.get("work_id") != work
                or not isinstance(data.get("category"), str) or not data["category"].strip()):
            raise ValueError("category evidence identity mismatch")
        rows.append({"work_id": work, "category": data["category"], "evidence_ref": ref + ":" + digest})
    return {"schema": "work-category-v1", "account_id": report["account_id"], "works": rows}


def archived_trends(path, object_dir, account_id, start_date, end_date, accounting_offset):
    periods, gaps = audited_periods(path, object_dir, account_id, start_date, end_date,
                                    accounting_offset, retain_inputs=True, max_periods=90)
    result = {"schema": "operations-archived-trends-v1", "account_id": account_id,
              "start_date": start_date, "end_date": end_date, "accounting_offset": accounting_offset,
              "bundle_ids": [p["bundle_id"] for p in periods], "missing_intervals": gaps,
              "archived_period_coverage_complete": bool(periods) and not gaps,
              "local_bundle_audit_passed": bool(periods), "trend_report": None,
              "category_authenticity_verified": False, "source_authenticity_verified": False,
              "strategy_eligible": False, "action_authorized": False}
    # Never generate a trend over an incomplete requested range, even at its edges.
    if not result["archived_period_coverage_complete"]:
        return result
    entries = [{"finance": p["finance"], "metrics": p["metrics"],
                "categories": _categories(p, object_dir)} for p in periods]
    report = compare_periods({"schema": "operations-trends-input-v1", "periods": entries})
    for row, period, entry in zip(report["periods"], periods, entries):
        row["bundle_id"] = period["bundle_id"]
        row["category_evidence"] = entry["categories"]["works"]
    result["trend_report"] = report
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("object_dir", type=Path)
    for name in ("account_id", "start_date", "end_date", "accounting_offset"):
        parser.add_argument(name)
    args = parser.parse_args(argv)
    try:
        report = archived_trends(args.archive, args.object_dir, args.account_id, args.start_date,
                                 args.end_date, args.accounting_offset)
        output = json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False)
    except (OSError, sqlite3.Error, ValueError, TypeError, OverflowError, RecursionError) as exc:
        print(f"archived trends refused: {exc}", file=sys.stderr)
        return 2
    print(output)
    return 0 if report["archived_period_coverage_complete"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
