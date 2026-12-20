"""Read-only aggregate proposal observations for an explicitly selected account."""
from collections import Counter
from contextlib import closing
import json

from .finance import _date, _text, _unique_object, _invalid_constant
from .operations import _offset
from .operations_history import _connect
from .operations_experiment import _check, review
from .operations_trends import _hash

MAX_PROPOSALS = 20
MAX_DOCUMENT_BYTES = 1024 * 1024
SIGNALS = ("REVIEW_STOP", "REVIEW_NONDECLINING_BALANCE", "INSUFFICIENT_OBSERVATION")
COST_SIGNALS = ("DECREASED", "UNCHANGED", "INCREASED", "UNKNOWN")


def _selection(path, account, start, end):
    with closing(_connect(path, "ro")) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        _check(db)
        rows = db.execute(
            "SELECT proposal_id, observation_start, observation_end, "
            "CASE WHEN length(CAST(document AS BLOB))<=? THEN document ELSE NULL END "
            "FROM proposals WHERE account_id=? AND observation_start<=? AND observation_end>=? "
            "ORDER BY observation_start, proposal_id LIMIT ?",
            (MAX_DOCUMENT_BYTES, account, end, start, MAX_PROPOSALS + 1)).fetchall()
    if len(rows) > MAX_PROPOSALS:
        raise ValueError("too many selected proposals")
    return rows


def experiment_summary(path, archive, objects, account, start, end, offset):
    """Review whole observation windows intersecting the selected date range."""
    _text(account, "account_id")
    _offset(offset)
    if _date(start) > _date(end):
        raise ValueError("invalid observation selection")
    rows = _selection(path, account, start, end)
    counts, costs = Counter(), Counter()
    for proposal_id, first, last, raw in rows:
        if raw is None:
            raise ValueError("oversized proposal document")
        body = json.loads(raw, object_pairs_hook=_unique_object, parse_constant=_invalid_constant)
        if (not isinstance(body, dict) or _hash(body) != proposal_id
                or body.get("schema") != "strategy-proposal-v1"
                or (body.get("account_id"), body.get("observation_start"), body.get("observation_end"),
                    body.get("accounting_offset")) != (account, first, last, offset)
                or _date(first) > _date(last)
                or body.get("action_authorized") is not False
                or body.get("implementation_verified") is not False):
            raise ValueError("proposal identity or integrity mismatch")
        result = review(path, archive, objects, proposal_id)
        signal = result["signal"]
        if signal not in SIGNALS or result["proposal_id"] != proposal_id:
            raise ValueError("unexpected observation result")
        counts[signal] += 1
        components = result.get("observed_account_components")
        change = components.get("cost_change_fen") if isinstance(components, dict) else None
        costs["UNKNOWN" if type(change) is not int else "DECREASED" if change < 0 else
              "INCREASED" if change > 0 else "UNCHANGED"] += 1
    if _selection(path, account, start, end) != rows:
        raise ValueError("proposal selection changed")
    return {"scope": "whole_observation_windows_intersecting_selected_dates",
            "proposal_count": len(rows), "signal_counts": {s: counts[s] for s in SIGNALS},
            "declared_cost_change_counts": {s: costs[s] for s in COST_SIGNALS},
            "implementation_verified": False, "causal_effect_verified": False,
            "source_authenticity_verified": False, "action_authorized": False}
