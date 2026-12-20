"""Local strategy proposal registry and observational follow-up; never execute a strategy."""
from contextlib import closing
from datetime import timedelta
import json
import os
from pathlib import Path
import sqlite3

from .finance import _date
from .operations_history import _connect
from .operations_strategy import strategy_preview, DIAGNOSED_POLICY
from .operations_archived_trends import archived_trends
from .operations_digest import digest
from .operations_trends import _hash

APP_ID = 0x54544558


def initialize(path):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    os.close(fd)
    with closing(_connect(path, "rw")) as db:
        db.executescript(f"""
        BEGIN IMMEDIATE;
        PRAGMA application_id={APP_ID};
        PRAGMA user_version=1;
        CREATE TABLE proposals (
            proposal_id TEXT PRIMARY KEY, account_id TEXT NOT NULL,
            observation_start TEXT NOT NULL, observation_end TEXT NOT NULL,
            document TEXT NOT NULL
        );
        COMMIT;
        """)


def _check(db):
    if (db.execute("PRAGMA application_id").fetchone()[0] != APP_ID
            or db.execute("PRAGMA user_version").fetchone()[0] != 1):
        raise ValueError("not an initialized strategy proposal registry")


def register(path, archive, objects, account, start, end, offset, plan):
    """Register a design, not evidence of prospective registration or implementation."""
    preview = strategy_preview(archive, objects, account, start, end, offset, plan)
    if preview["status"] != "HYPOTHETICAL_TRANSFER":
        raise ValueError("no eligible hypothetical transfer")
    first, last = _date(start), _date(end)
    length = (last - first).days + 1
    following = (last + timedelta(days=1)).isoformat()
    finish = (last + timedelta(days=length)).isoformat()
    body = {"schema": "strategy-proposal-v1", "account_id": account,
            "baseline_start": start, "baseline_end": end, "accounting_offset": offset,
            "observation_start": following, "observation_end": finish,
            "plan": plan, "preview": preview,
            "review_rule": "REVIEW_STOP_IF_NEGATIVE_OR_DECLINING_ACCOUNT_BALANCE",
            "implementation_verified": False, "action_authorized": False}
    proposal_id = _hash(body)
    raw = json.dumps(body, sort_keys=True, ensure_ascii=False, allow_nan=False)
    with closing(_connect(path, "ro")) as db:
        _check(db)
    with closing(_connect(path, "rw")) as db, db:
        db.execute("BEGIN IMMEDIATE")
        _check(db)
        prior = db.execute("SELECT document FROM proposals WHERE proposal_id=?", (proposal_id,)).fetchone()
        if prior:
            if prior[0] != raw:
                raise ValueError("proposal record changed")
        else:
            if db.execute("SELECT 1 FROM proposals WHERE account_id=? AND observation_start<=? AND observation_end>=?",
                          (account, finish, following)).fetchone():
                raise ValueError("overlapping proposal observation window")
            db.execute("INSERT INTO proposals VALUES (?,?,?,?,?)", (proposal_id, account, following, finish, raw))
    return dict(body, proposal_id=proposal_id)


def review(path, archive, objects, proposal_id):
    """Recompute baseline and follow-up from archived evidence; no registry writes."""
    with closing(_connect(path, "ro")) as db:
        _check(db)
        row = db.execute("SELECT account_id,observation_start,observation_end,document FROM proposals WHERE proposal_id=?",
                         (proposal_id,)).fetchone()
    if row is None:
        raise ValueError("proposal not found")
    body = json.loads(row[3])
    if (_hash(body) != proposal_id or body.get("schema") != "strategy-proposal-v1"
            or (body["account_id"], body["observation_start"], body["observation_end"]) != tuple(row[:3])):
        raise ValueError("proposal integrity mismatch")
    account, offset = body["account_id"], body["accounting_offset"]
    start, end = body["baseline_start"], body["baseline_end"]
    obs_start, obs_end = body["observation_start"], body["observation_end"]
    current = strategy_preview(archive, objects, account, start, end, offset, body["plan"])
    if current != body["preview"]:
        raise ValueError("baseline preview changed")
    baseline = archived_trends(archive, objects, account, start, end, offset)
    if _hash(baseline) != current["source_report_sha256"]:
        raise ValueError("baseline source changed")
    follow = digest(archive, objects, account, obs_start, obs_end, offset)
    combined = digest(archive, objects, account, start, obs_end, offset)
    if combined["bundle_ids"] != baseline["bundle_ids"] + follow["bundle_ids"]:
        raise ValueError("combined archive changed")
    before = baseline["trend_report"]["declared_account_net_for_supplied_contiguous_periods_fen"]
    after = follow["declared_reconciled_net_fen"]
    change = None
    signal = "INSUFFICIENT_OBSERVATION"
    if before is not None and after is not None and combined["archived_period_coverage_complete"]:
        if combined["declared_reconciled_net_fen"] != before + after:
            raise ValueError("combined account balance changed")
        change = after - before
        signal = "REVIEW_STOP" if after < 0 or change < 0 else "REVIEW_NONDECLINING_BALANCE"
    result = {"schema": "strategy-observation-v1", "proposal_id": proposal_id,
              "baseline_bundle_ids": baseline["bundle_ids"], "observation_bundle_ids": follow["bundle_ids"],
              "observation_missing_intervals": follow["missing_intervals"],
              "baseline_declared_account_net_fen": before, "observation_declared_account_net_fen": after,
              "observed_change_fen": change, "signal": signal, "implementation_verified": False,
              "causal_effect_verified": False, "source_authenticity_verified": False,
              "strategy_eligible": False, "action_authorized": False}
    if current.get("allocation_policy") == DIAGNOSED_POLICY:
        components = None
        if change is not None:
            initial = digest(archive, objects, account, start, end, offset)
            if (initial["bundle_ids"] != baseline["bundle_ids"]
                    or initial["archived_period_coverage_complete"] is not True
                    or initial["declared_reconciled_net_fen"] != before):
                raise ValueError("baseline component selection changed")
            values = []
            for item, net in ((initial, before), (follow, after), (combined, before + after)):
                totals = item["declared_finance_subtotals"]
                revenue, cost = (totals[k]["actual_fen"] for k in ("revenue", "cost"))
                if (type(revenue) is not int or type(cost) is not int
                        or revenue < 0 or cost < 0 or revenue - cost != net):
                    raise ValueError("account component balance mismatch")
                values.append((revenue, cost))
            (r0, c0), (r1, c1), (rt, ct) = values
            if (r0 + r1, c0 + c1) != (rt, ct):
                raise ValueError("combined account components changed")
            components = {"baseline_revenue_fen": r0, "baseline_cost_fen": c0,
                          "observation_revenue_fen": r1, "observation_cost_fen": c1,
                          "revenue_change_fen": r1 - r0, "cost_change_fen": c1 - c0}
        result["observed_account_components"] = components
    return dict(result, observation_sha256=_hash(result))
