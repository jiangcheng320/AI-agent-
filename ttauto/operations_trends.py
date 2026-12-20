"""Compare declared accounting segments across periods; produce review signals only."""
import argparse
import hashlib
import json
from pathlib import Path
import sys

from .finance import _unique_object, _invalid_constant
from .metrics import _instant
from .operations_segments import segment_report

MIN_PERIODS = 3
MIN_WORKS = 3
DIMENSIONS = {"by_content_type": ("content_type",), "by_category": ("category",),
              "by_type_and_category": ("content_type", "category")}


def _hash(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                    separators=(",", ":"), allow_nan=False).encode("utf-8")).hexdigest()


def _compare(groups, labels, periods, comparable_periods, stable_source):
    results = []
    for label in sorted(labels, key=lambda v: tuple((x is None, x or "") for x in v)):
        series = [g.get(label) for g in groups]
        balances = [g["complete_attributed_balance_fen"] if g else None for g in series]
        ids = [g["work_ids"] if g else [] for g in series]
        reasons = []
        if None in label:
            reasons.append("unclassified_segment")
        if len(periods) < MIN_PERIODS:
            reasons.append("too_few_periods")
        if not comparable_periods:
            reasons.append("period_gap_or_unequal_duration")
        if not stable_source:
            reasons.append("metrics_source_changed")
        if any(v is None for v in balances):
            reasons.append("missing_or_incomplete_balance")
        if not ids[0] or any(v != ids[0] for v in ids[1:]):
            reasons.append("work_set_changed")
        if any(len(v) < MIN_WORKS for v in ids):
            reasons.append("too_few_distinct_works")
        signal = "INSUFFICIENT_COMPARABLE_DATA"
        change = None
        if not reasons:
            change = balances[-1] - balances[0]
            if all(v < 0 for v in balances):
                signal = "REVIEW_PERSISTENT_NEGATIVE_BALANCE"
            elif all(v > 0 for v in balances) and all(a < b for a, b in zip(balances, balances[1:])):
                signal = "REVIEW_POSITIVE_IMPROVING_BALANCE"
            elif all(a > b for a, b in zip(balances, balances[1:])):
                signal = "REVIEW_DECLINING_BALANCE"
            else:
                signal = "OBSERVE_NO_CLEAR_TREND"
        results.append({"label": list(label), "periods": [
            {"start": p["start"], "end": p["end"], "work_ids": w, "complete_attributed_balance_fen": b}
            for p, w, b in zip(periods, ids, balances)], "signal": signal,
            "limitations": reasons, "first_to_last_balance_change_fen": change,
            "net_profit_fen": None, "action_authorized": False})
    return results


def compare_periods(document):
    if not isinstance(document, dict) or document.get("schema") != "operations-trends-input-v1":
        raise ValueError("invalid trends input schema")
    entries = document.get("periods")
    if not isinstance(entries, list) or not 1 <= len(entries) <= 90:
        raise ValueError("one to ninety periods required")
    checked, seen_bills, categories, kinds = [], set(), {}, {}
    for entry in entries:
        if not isinstance(entry, dict) or not isinstance(entry.get("finance"), dict) or not isinstance(entry.get("metrics"), dict):
            raise ValueError("finance and metrics snapshots required")
        f, m, c = entry["finance"], entry["metrics"], entry.get("categories")
        report = segment_report(f, m, c)
        for bill in f["records"]:
            key = (bill["source"], bill["record_id"])
            if key in seen_bills:
                raise ValueError("duplicate bill across periods")
            seen_bills.add(key)
        for work, declaration in report["category_declarations"].items():
            label = declaration["category"]
            if work in categories and categories[work] != label:
                raise ValueError("category changed for same work")
            categories[work] = label
        for group in report["by_content_type"]:
            kind = group["content_type"]
            if kind is None:
                continue
            for work in group["work_ids"]:
                if work in kinds and kinds[work] != kind:
                    raise ValueError("content type changed for same work")
                kinds[work] = kind
        checked.append((report, _hash(entry), m["source"]))
    checked.sort(key=lambda item: _instant(item[0]["start"]))
    periods = [r for r, _, _ in checked]
    first = periods[0]
    if any(p["account_id"] != first["account_id"] or p["accounting_offset"] != first["accounting_offset"] for p in periods):
        raise ValueError("account or accounting offset mismatch")
    gaps = []
    for a, b in zip(periods, periods[1:]):
        end, start = _instant(a["end"]), _instant(b["start"])
        if start < end:
            raise ValueError("overlapping periods")
        if start > end:
            gaps.append({"start": a["end"], "end": b["start"]})
    equal = len({_instant(p["end"]) - _instant(p["start"]) for p in periods}) == 1
    stable_source = len({source for _, _, source in checked}) == 1
    dimensions = {}
    for dim, keys in DIMENSIONS.items():
        groups = [{tuple(g[k] for k in keys): g for g in p[dim]} for p in periods]
        labels = set().union(*(g.keys() for g in groups))
        dimensions[dim] = _compare(groups, labels, periods, not gaps and equal, stable_source)
    nets = [p["account_declared_reconciled_net_fen"] for p in periods]
    return {"schema": "operations-trends-v1", "account_id": first["account_id"],
            "accounting_offset": first["accounting_offset"], "currency": "CNY",
            "periods": [{"start": p["start"], "end": p["end"], "input_sha256": h,
                         "account_declared_reconciled_net_fen": net,
                         "unallocated_finance": p["unallocated_finance"]}
                        for (p, h, _), net in zip(checked, nets)],
            "missing_intervals": gaps, "equal_period_duration": equal,
            "metrics_source_consistent": stable_source,
            "declared_account_net_for_supplied_contiguous_periods_fen": sum(nets) if not gaps and all(n is not None for n in nets) else None,
            "minimum_periods": MIN_PERIODS, "minimum_distinct_works_per_period": MIN_WORKS,
            **dimensions, "source_authenticity_verified": False, "account_coverage_verified": False,
            "work_identity_verified": False, "strategy_eligible": False, "action_authorized": False}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", type=Path)
    args = parser.parse_args(argv)
    try:
        doc = json.loads(args.input.read_text(encoding="utf-8"), object_pairs_hook=_unique_object,
                         parse_constant=_invalid_constant)
        output = json.dumps(compare_periods(doc), ensure_ascii=False, indent=2, allow_nan=False)
    except (OSError, ValueError, TypeError, OverflowError, RecursionError) as exc:
        print(f"trends refused: {exc}", file=sys.stderr)
        return 2
    print(output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
