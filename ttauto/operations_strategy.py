"""Read-only resource allocation preview from locally re-audited accounting trends."""
import argparse
import json
from pathlib import Path
import sqlite3
import sys

from .finance import _unique_object, _invalid_constant
from .operations_archived_trends import archived_trends
from .operations_trends import _hash
from .operations_work_diagnosis import diagnose_works

TYPES = ("article", "micro_post", "video")
DIAGNOSED_POLICY = "receipt_consistent_max_cost_saving_v1"


def _counts(value, label, *, nullable=False):
    if not isinstance(value, dict) or set(value) != set(TYPES):
        raise ValueError(label + " requires all three content types")
    if any(not (nullable and n is None) and (type(n) is not int or n < 0) for n in value.values()):
        raise ValueError(label + " requires nonnegative integers or permitted nulls")
    return dict(value)


def _limits(plan, account):
    if (not isinstance(plan, dict) or plan.get("schema") != "strategy-preview-input-v1"
            or plan.get("account_id") != account):
        raise ValueError("preview schema or account mismatch")
    baseline = _counts(plan.get("baseline"), "baseline")
    floors = _counts(plan.get("floors"), "floors")
    ceilings = _counts(plan.get("ceilings"), "ceilings")
    costs = _counts(plan.get("unit_cost_bound_fen"), "unit cost", nullable=True)
    target, budget = plan.get("daily_target"), plan.get("remaining_budget_fen")
    if type(target) is not int or target < 0 or sum(baseline.values()) != target:
        raise ValueError("daily target and baseline disagree")
    if budget is not None and (type(budget) is not int or budget < 0):
        raise ValueError("invalid remaining budget")
    if any(not floors[t] <= baseline[t] <= ceilings[t] for t in TYPES):
        raise ValueError("baseline outside explicit type bounds")
    return baseline, floors, ceilings, costs, budget


def _diagnosed_signals(source, diagnosis, signals):
    """Require cohort-level trends to agree with locally comparable work records."""
    if (source["bundle_ids"] != diagnosis["bundle_ids"]
            or source["missing_intervals"] != diagnosis["missing_intervals"]
            or source["archived_period_coverage_complete"] != diagnosis["archived_period_coverage_complete"]):
        raise ValueError("archive selection changed between trend and diagnosis")
    rows = {w["work_id"]: w for w in diagnosis["works"]}
    allowed, checks = {}, {}
    for group in source["trend_report"]["by_content_type"] if source["trend_report"] else []:
        kind = group["label"][0]
        if kind not in signals:
            continue
        signal = signals[kind]
        if signal not in ("REVIEW_PERSISTENT_NEGATIVE_BALANCE", "REVIEW_POSITIVE_IMPROVING_BALANCE"):
            continue
        periods = group["periods"]
        cohort = periods[0]["work_ids"]
        comparable = [rows.get(work) for work in cohort]
        if any(w is None or w["limitations"] for w in comparable):
            checks[kind] = "WORK_DIAGNOSIS_INCOMPLETE"
            continue
        if any([p["bundle_id"] for p in w["periods"]] != source["bundle_ids"] for w in comparable):
            raise ValueError("work diagnosis period mismatch")
        if any(sum(w["periods"][i]["balance_fen"] for w in comparable) != p["complete_attributed_balance_fen"]
               for i, p in enumerate(periods)):
            raise ValueError("work diagnosis balance mismatch")
        if signal == "REVIEW_PERSISTENT_NEGATIVE_BALANCE" and not any(
                w["signal"] == "REVIEW_PERSISTENT_NEGATIVE_ATTRIBUTED_BALANCE" for w in comparable):
            checks[kind] = "NO_PERSISTENT_NEGATIVE_WORK"
            continue
        if signal == "REVIEW_POSITIVE_IMPROVING_BALANCE" and any(
                p["balance_fen"] < 0 for w in comparable for p in w["periods"]):
            checks[kind] = "RECEIVER_HAS_NEGATIVE_WORK_PERIOD"
            continue
        checks[kind] = "LOCAL_WORK_DIAGNOSIS_CONSISTENT"
        allowed[kind] = signal
    return allowed, checks


def strategy_preview(path, object_dir, account_id, start_date, end_date, accounting_offset, plan):
    """Generate at most one hypothetical transfer, never apply it or authorize spend."""
    baseline, floors, ceilings, costs, budget = _limits(plan, account_id)
    policy = plan.get("allocation_policy", "legacy_first_eligible_v1")
    if policy not in ("legacy_first_eligible_v1", "max_declared_cost_saving_v1", DIAGNOSED_POLICY):
        raise ValueError("unknown allocation policy")
    source = archived_trends(path, object_dir, account_id, start_date, end_date, accounting_offset)
    trend = source["trend_report"]
    reasons, reviews, signals = [], [], {}
    if trend is None:
        reasons.append("archive_coverage_incomplete")
    else:
        for dim in ("by_content_type", "by_category", "by_type_and_category"):
            for group in trend[dim]:
                reviews.append({"dimension": dim, "label": group["label"], "signal": group["signal"],
                                "limitations": group["limitations"], "action_authorized": False})
                if dim == "by_content_type" and group["label"][0] in TYPES and not group["limitations"]:
                    signals[group["label"][0]] = group["signal"]
    diagnosis = None
    cohort_checks = {}
    if policy == DIAGNOSED_POLICY:
        diagnosis = diagnose_works(path, object_dir, account_id, start_date, end_date, accounting_offset)
        signals, cohort_checks = _diagnosed_signals(source, diagnosis, signals)
    known = all(costs[t] is not None for t in TYPES)
    before = sum(baseline[t] * costs[t] for t in TYPES) if known else None
    if not known or budget is None:
        reasons.append("cost_or_budget_unknown")
    elif before > budget:
        reasons.append("baseline_exceeds_declared_budget")
    proposed = dict(baseline)
    transfer = None
    if not reasons:
        # Keep historical plans replayable; opt-in plans compare all allowed pairs.
        # One unit only; ties retain legacy order; never increase video.
        pairs = []
        for donor in TYPES:
            if signals.get(donor) != "REVIEW_PERSISTENT_NEGATIVE_BALANCE" or baseline[donor] <= floors[donor]:
                continue
            for receiver in TYPES[:2]:
                if (receiver == donor or signals.get(receiver) != "REVIEW_POSITIVE_IMPROVING_BALANCE"
                        or baseline[receiver] >= ceilings[receiver] or costs[receiver] > costs[donor]):
                    continue
                pairs.append((donor, receiver))
        if pairs:
            donor, receiver = (max(pairs, key=lambda pair: costs[pair[0]] - costs[pair[1]])
                               if policy != "legacy_first_eligible_v1" else pairs[0])
            proposed[donor] -= 1
            proposed[receiver] += 1
            transfer = {"from": donor, "to": receiver, "units": 1}
        else:
            reasons.append("no_eligible_nonincreasing_transfer")
    after = sum(proposed[t] * costs[t] for t in TYPES) if known else None
    result = {"schema": "strategy-preview-v1", "account_id": account_id,
              "start_date": start_date, "end_date": end_date, "accounting_offset": accounting_offset,
              "bundle_ids": source["bundle_ids"], "source_report_sha256": _hash(source),
              "plan_sha256": _hash(plan), "review_signals": reviews,
              "baseline": baseline, "proposed": proposed, "transfer": transfer,
              "declared_cost_bound_before_fen": before, "declared_cost_bound_after_fen": after,
              "remaining_budget_fen": budget, "limitations": reasons,
              "status": "HYPOTHETICAL_TRANSFER" if transfer else "NO_CHANGE",
              "cost_bounds_verified": False, "source_authenticity_verified": False,
              "strategy_eligible": False, "action_authorized": False, "applied": False}
    if "allocation_policy" in plan:
        result["allocation_policy"] = policy
    if diagnosis is not None:
        result["work_diagnosis_sha256"] = _hash(diagnosis)
        result["cohort_checks"] = cohort_checks
    result["preview_sha256"] = _hash(result)
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("object_dir", type=Path)
    for name in ("account_id", "start_date", "end_date", "accounting_offset"):
        parser.add_argument(name)
    parser.add_argument("plan", type=Path)
    args = parser.parse_args(argv)
    try:
        plan = json.loads(args.plan.read_text(encoding="utf-8"), object_pairs_hook=_unique_object,
                          parse_constant=_invalid_constant)
        result = strategy_preview(args.archive, args.object_dir, args.account_id, args.start_date,
                                  args.end_date, args.accounting_offset, plan)
        output = json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False)
    except (OSError, sqlite3.Error, ValueError, TypeError, OverflowError, RecursionError) as exc:
        print(f"strategy preview refused: {exc}", file=sys.stderr)
        return 2
    print(output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
