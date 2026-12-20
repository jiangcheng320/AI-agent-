"""Read-only period cost import from a supplied offline spending envelope."""
from contextlib import closing
import hashlib
import json
import re

from .finance import _date
from .operations_history import _connect
from .queue.content_revision import schema_ready, _strict_json
from .spend_evidence import audit_settlements
from .task_identity import task_attempt_id


def _history(queue_path, attempts, links):
    """Match exact persisted IDs; never infer a missing type or stage."""
    matches, exports = {}, {}
    with closing(_connect(queue_path, "ro")) as db:
        db.execute("BEGIN")
        if not schema_ready(db):
            return matches, exports
        for tid, ordinal, revision, raw in db.execute(
                "SELECT task_id,ordinal,revision_id,snapshot_json FROM task_content_revisions"):
            if not isinstance(raw, str) or not isinstance(revision, str) or not re.fullmatch(r"r-[0-9a-f]{32}", revision):
                continue
            try:
                material = _strict_json(raw)
                if (not isinstance(material, list) or len(material) != 22
                        or material[0] != "task-material-v1"):
                    continue
                kind = material[7]
                if kind not in ("article", "micro_post", "video"):
                    continue
                canonical = json.dumps(material, ensure_ascii=False, sort_keys=True,
                                       separators=(",", ":"), allow_nan=False).encode("utf-8")
                digest = hashlib.sha256(canonical).hexdigest()
                link = links.get(tid)
                if (link and link["revision_id"] == revision and link["content_type"] == kind
                        and link["snapshot_sha256"] == digest):
                    exports[tid] = ordinal
                for stage in ("generate", "review", "revise", "rereview", "health"):
                    attempt = task_attempt_id(tid, kind, revision, stage)
                    if attempt in attempts:
                        matches[attempt] = dict(task_id=tid, revision_id=revision, ordinal=ordinal,
                                                content_type=kind, stage=stage)
            except (ValueError, TypeError, OverflowError, RecursionError):
                # Legacy or malformed history provides no task attribution.
                continue
    return matches, exports


def period_costs(budget_path, queue_path, object_dir, *, account, envelope, start, end, links):
    """Include dated, locally matched bills; surface everything unresolved.

    No provider authentication, global account coverage, or authorization.
    Use stationary, separately authorized database copies and local evidence.
    """
    begin, stop = _date(start), _date(end)
    if begin > stop:
        raise ValueError("invalid period")
    audit = audit_settlements(budget_path, object_dir, account, envelope)
    attempts = audit["records"]
    matches, exports = _history(queue_path, {r["attempt_id"] for r in attempts}, links)
    report_rows, cost_rows = [], []
    for row in attempts:
        identity = matches.get(row["attempt_id"])
        date = row["accounting_date"]
        work = None
        if row["evidence_status"] != "local_evidence_match":
            status = row["evidence_status"]
        elif date is None:
            status = "unknown_accounting_date"
        elif not begin <= _date(date) <= stop:
            status = "outside_period"
        else:
            status = "included"
            if identity:
                tid = identity["task_id"]
                link = links.get(tid)
                # Same task, same type, actual exported revision in this
                # history, not a subsequent revision or account health call.
                if (link and link["declared_status"] == "PUBLISHED" and tid in exports
                        and identity["ordinal"] <= exports[tid]
                        and identity["content_type"] == link["content_type"]
                        and identity["stage"] != "health"):
                    work = link["work_id"]
            record = dict(account_id=account, source=row["provider"], record_id=row["bill_id"],
                          date=date, work_id=work, kind="cost", state="actual",
                          amount_fen=row["declared_actual_fen"], evidence_ref=row["evidence_ref"])
            if identity:
                record["task_id"] = identity["task_id"]
            cost_rows.append(record)
        report_rows.append(dict(row, period_status=status, task_identity=identity, work_id=work))
    unresolved = sum(r["period_status"] not in ("included", "outside_period") for r in report_rows)
    return cost_rows, {
        "schema": "spend-period-costs-v1", "account_id": account, "envelope_id": envelope,
        "start": start, "end": end, "budget_snapshot": audit["budget_snapshot"],
        "records": report_rows, "included_count": len(cost_rows),
        "included_declared_cost_fen": sum(r["amount_fen"] for r in cost_rows) if cost_rows else None,
        "unresolved_count": unresolved, "all_envelope_attempts_dated_and_locally_matched": unresolved == 0,
        "account_coverage_verified": False, "provider_billing_verified": False, "payment_authorized": False,
    }
