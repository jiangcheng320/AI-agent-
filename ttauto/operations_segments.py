"""Read-only content segment accounting from normalized snapshots, not net-profit attribution."""
import argparse
import json
from pathlib import Path
import sys

from .finance import KINDS, _text, _unique_object, _invalid_constant
from .metrics import METRICS
from .operations import analyze


def _categories(document, report):
    if document is None:
        return {}
    if (not isinstance(document, dict) or document.get("schema") != "work-category-v1"
            or document.get("account_id") != report["account_id"]):
        raise ValueError("category schema or account mismatch")
    rows = document.get("works")
    if not isinstance(rows, list):
        raise ValueError("category works must be a list")
    result = {}
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("invalid category record")
        work = _text(row.get("work_id"), "work_id")
        category = _text(row.get("category"), "category")
        evidence = _text(row.get("evidence_ref"), "category evidence_ref")
        if work not in report["works"] or work in result or len(category) > 80:
            raise ValueError("unknown or duplicate work, or oversized category")
        result[work] = {"category": category, "evidence_ref": evidence}
    return result


def _segment(ids, works):
    records = [works[key] for key in ids]
    finance = {}
    for kind in KINDS:
        buckets = [w["finance"]["totals"][kind] for w in records if w["finance"] is not None]
        totals = {key: sum(b[key] for b in buckets) for key in
                  ("actual_fen", "estimated_fen", "actual_count", "estimated_count", "unresolved_count")}
        # Zero amount is meaningful only when explicitly recorded.
        if not totals["actual_count"]:
            totals["actual_fen"] = None
        if not totals["estimated_count"]:
            totals["estimated_fen"] = None
        totals["works_without_actual_record"] = len(records) - sum(b["actual_count"] > 0 for b in buckets)
        finance[kind] = totals
    balances = [w["comparable_attributed_balance_fen"] for w in records]
    known = [v for v in balances if v is not None]
    subtotal = sum(known) if known else None
    traffic = {}
    for metric in METRICS:
        values = [w["traffic"]["delta"][metric] for w in records if w["traffic"] is not None]
        observed = [v for v in values if v is not None]
        traffic[metric] = {"known_delta_subtotal": sum(observed) if observed else None,
                           "known_works": len(observed), "unknown_works": len(records) - len(observed)}
    return {"work_ids": ids, "works_count": len(ids), "finance": finance,
            "comparable_works": len(known), "unknown_balance_works": len(ids) - len(known),
            "known_attributed_balance_subtotal_fen": subtotal,
            "complete_attributed_balance_fen": subtotal if len(known) == len(ids) else None,
            "negative_attributed_balance_work_ids": [key for key, v in zip(ids, balances) if v is not None and v < 0],
            "traffic": traffic, "net_profit_fen": None, "strategy_eligible": False}


def segment_report(finance_document, metrics_document, category_document=None):
    """Partition supplied works by type, category and their intersection, without allocation."""
    report = analyze(finance_document, metrics_document)
    categories = _categories(category_document, report)
    works = report["works"]
    dims = {"by_content_type": {}, "by_category": {}, "by_type_and_category": {}}
    for key, work in works.items():
        kind = work["content_type"]
        category = categories.get(key, {}).get("category")
        for name, label in (("by_content_type", (kind,)), ("by_category", (category,)),
                            ("by_type_and_category", (kind, category))):
            dims[name].setdefault(label, []).append(key)
    groups = {}
    for name, entries in dims.items():
        groups[name] = []
        for label, ids in sorted(entries.items(), key=lambda item: tuple((v is None, v or "") for v in item[0])):
            keys = ("content_type", "category") if name == "by_type_and_category" else (
                "content_type" if name == "by_content_type" else "category",)
            groups[name].append(dict(zip(keys, label), **_segment(sorted(ids), works)))
    finance = report["finance"]
    # Each dimension is a partition; never add the three dimensions together.
    for segments in groups.values():
        for kind in KINDS:
            for field in ("actual_fen", "estimated_fen", "actual_count", "estimated_count", "unresolved_count"):
                subtotal = sum(s["finance"][kind][field] or 0 for s in segments)
                if subtotal + finance["unallocated"][kind][field] != finance["totals"][kind][field]:
                    raise ValueError("segment ledger reconciliation mismatch")
    return {"schema": "operations-segments-v1", "account_id": report["account_id"],
            "start": report["start"], "end": report["end"], "accounting_offset": report["accounting_offset"],
            "currency": "CNY", "supplied_works": len(works), "category_declarations": categories,
            "unclassified_work_ids": sorted(works.keys() - categories.keys()),
            "unallocated_finance": finance["unallocated"],
            "account_declared_reconciled_net_fen": finance["declared_reconciled_net_fen"],
            "finance_complete_by_declaration": finance["complete_by_declaration"],
            "join_counts": report["join_counts"], **groups,
            "segment_ledger_reconciled": True, "category_identity_verified": False,
            "source_authenticity_verified": False, "work_identity_verified": False,
            "account_coverage_verified": False, "strategy_eligible": False}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("finance_snapshot", type=Path)
    parser.add_argument("metrics_snapshot", type=Path)
    parser.add_argument("--categories", type=Path)
    args = parser.parse_args(argv)
    try:
        def load(path):
            return json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_unique_object,
                              parse_constant=_invalid_constant)
        categories = load(args.categories) if args.categories is not None else None
        report = segment_report(load(args.finance_snapshot), load(args.metrics_snapshot), categories)
        output = json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False)
    except (OSError, ValueError, TypeError, OverflowError, RecursionError) as exc:
        print(f"invalid segment inputs: {exc}", file=sys.stderr)
        return 2
    print(output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
