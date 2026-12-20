"""Read-only work review from actual-row declarations and interval counters."""
import argparse
import json
from pathlib import Path
import sys

from .finance import _unique_object, _invalid_constant
from .operations import analyze

TRAFFIC = {"article": "reads", "micro_post": "reads", "video": "plays"}


def _per_thousand(amount, count):
    # Integer fen, rounded to nearest fen; ties away from zero.
    quotient, remainder = divmod(abs(amount) * 1000, count)
    return (-1 if amount < 0 else 1) * (quotient + (2 * remainder >= count))


def review_works(finance_document, metrics_document):
    """Identify negative attributed balances and diagnostic rates, not causal ROI."""
    joined = analyze(finance_document, metrics_document)
    rows = []
    for work_id, work in joined["works"].items():
        kind = work["content_type"]
        metric = TRAFFIC.get(kind)
        traffic = work["traffic"]
        count = traffic["delta"][metric] if traffic is not None and metric else None
        traffic_status = traffic["delta_status"][metric] if traffic is not None and metric else "missing_metrics"
        balance = work["comparable_attributed_balance_fen"]
        revenue = cost = None
        if balance is not None:
            totals = work["finance"]["totals"]
            revenue = totals["revenue"]["actual_fen"]
            cost = totals["cost"]["actual_fen"]
        limitations = []
        if work["join_status"] != "matched":
            limitations.append(work["join_status"])
        if balance is None:
            limitations.append("attributed_balance_unavailable")
        if count is None:
            limitations.append(traffic_status)
        elif count == 0:
            limitations.append("zero_interval_traffic")
        rates = None
        if balance is not None and count is not None and count > 0:
            rates = {name: _per_thousand(value, count) for name, value in
                     (("revenue", revenue), ("cost", cost), ("balance", balance))}
        signal = ("INSUFFICIENT_ACCOUNTING" if balance is None else
                  "REVIEW_NEGATIVE_ATTRIBUTED_BALANCE" if balance < 0 else
                  "REVIEW_ZERO_ATTRIBUTED_BALANCE" if balance == 0 else
                  "OBSERVE_POSITIVE_ATTRIBUTED_BALANCE")
        rows.append({"work_id": work_id, "content_type": kind, "join_status": work["join_status"],
                     "traffic_metric": metric, "interval_traffic": count, "traffic_status": traffic_status,
                     "declared_attributed_revenue_fen": revenue, "declared_attributed_cost_fen": cost,
                     "declared_attributed_balance_fen": balance, "fen_per_1000_interval_events": rates,
                     "finance_evidence": work["finance_evidence"],
                     "traffic_evidence": {"start": traffic["start_evidence_ref"],
                                          "end": traffic["end_evidence_ref"]} if traffic else None,
                     "signal": signal, "limitations": limitations, "action_authorized": False})
    negative = sorted((r for r in rows if r["signal"] == "REVIEW_NEGATIVE_ATTRIBUTED_BALANCE"),
                      key=lambda r: (r["declared_attributed_balance_fen"], r["work_id"]))
    return {"schema": "operations-work-review-v1", "account_id": joined["account_id"],
            "accounting_offset": joined["accounting_offset"], "start": joined["start"], "end": joined["end"],
            "currency": "CNY", "works": rows, "join_counts": joined["join_counts"],
            "negative_balance_review_order": [r["work_id"] for r in negative],
            "unallocated_finance": joined["finance"]["unallocated"],
            "account_declared_reconciled_net_fen": joined["finance"]["declared_reconciled_net_fen"],
            "source_authenticity_verified": False, "work_identity_verified": False,
            "account_coverage_verified": False, "causal_effect_verified": False,
            "strategy_eligible": False, "action_authorized": False}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("finance_snapshot", type=Path)
    parser.add_argument("metrics_snapshot", type=Path)
    args = parser.parse_args(argv)
    try:
        docs = [json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_unique_object,
                           parse_constant=_invalid_constant)
                for path in (args.finance_snapshot, args.metrics_snapshot)]
        output = json.dumps(review_works(*docs), ensure_ascii=False, indent=2, allow_nan=False)
    except (OSError, ValueError, TypeError, OverflowError, RecursionError) as exc:
        print(f"work review refused: {exc}", file=sys.stderr)
        return 2
    print(output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
