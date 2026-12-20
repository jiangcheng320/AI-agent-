"""Read-only per-period work reviews from locally re-audited archive bundles."""
import argparse
import json
from pathlib import Path
import sqlite3
import sys

from .operations_digest import audited_periods
from .operations_work_review import review_works


def archived_work_review(path, object_dir, account_id, start_date, end_date, accounting_offset):
    periods, gaps = audited_periods(path, object_dir, account_id, start_date, end_date,
                                    accounting_offset, retain_inputs=True, max_periods=90)
    reviews = []
    for period in periods:
        report = review_works(period["finance"], period["metrics"])
        checked = period["report"]["local_evidence_audit"]
        for work in report["works"]:
            receipt = checked["work_receipts"][work["work_id"]]
            ref = receipt["evidence_ref"]
            work["local_receipt"] = {"status": receipt["status"], "evidence_ref": ref,
                                     "sha256": period["manifest"]["objects"][ref]}
        reviews.append({"bundle_id": period["bundle_id"], "review": report})
    return {"schema": "operations-archived-work-review-v1", "account_id": account_id,
            "start_date": start_date, "end_date": end_date, "accounting_offset": accounting_offset,
            "archived_period_coverage_complete": bool(periods) and not gaps,
            "missing_intervals": gaps, "period_reviews": reviews,
            "local_bundle_audit_passed": bool(periods), "cross_period_work_ranking": None,
            "source_authenticity_verified": False, "work_identity_verified": False,
            "account_coverage_verified": False, "strategy_eligible": False,
            "action_authorized": False}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("object_dir", type=Path)
    for name in ("account_id", "start_date", "end_date", "accounting_offset"):
        parser.add_argument(name)
    args = parser.parse_args(argv)
    try:
        report = archived_work_review(args.archive, args.object_dir, args.account_id,
                                      args.start_date, args.end_date, args.accounting_offset)
        output = json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False)
    except (OSError, sqlite3.Error, ValueError, TypeError, OverflowError, RecursionError) as exc:
        print(f"archived work review refused: {exc}", file=sys.stderr)
        return 2
    print(output)
    return 0 if report["archived_period_coverage_complete"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
