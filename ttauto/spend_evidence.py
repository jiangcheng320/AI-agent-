"""Locally consistent bill evidence, not authenticated provider billing."""
from contextlib import closing
from pathlib import Path

from .evidence_audit import _decode, _digest, _hash, _read
from .spend_budget import _amount, _check, _identity, _snapshot, settle
from .operations_history import _connect
from .finance import _date

PREFIX = "sha256:"


def _bill_document(object_dir, digest, account_id, envelope_id, attempt_id):
    root = Path(object_dir)
    if root.is_symlink() or not root.is_dir():
        raise ValueError("invalid bill evidence directory")
    raw = _read(root / _hash(digest))
    if _digest(raw) != digest:
        raise ValueError("bill evidence digest mismatch")
    doc = _decode(raw)
    if (not isinstance(doc, dict) or doc.get("schema") != "spend-bill-v1"
            or doc.get("currency") != "CNY"
            or doc.get("account_id") != account_id or doc.get("envelope_id") != envelope_id
            or doc.get("attempt_id") != attempt_id):
        raise ValueError("bill evidence identity mismatch")
    return doc, (_identity(doc.get("provider")), _identity(doc.get("bill_id")), _amount(doc.get("actual_fen")))


def _bill(object_dir, digest, account_id, envelope_id, attempt_id):
    return _bill_document(object_dir, digest, account_id, envelope_id, attempt_id)[1]


def settle_from_evidence(path, object_dir, account_id, envelope_id, attempt_id, digest):
    """Settle using a caller-supplied trusted digest and a matching local bill object."""
    provider, bill, actual = _bill(object_dir, digest, account_id, envelope_id, attempt_id)
    return settle(path, account_id, envelope_id, attempt_id, actual_fen=actual,
                  bill_id=bill, evidence_ref=PREFIX + digest, expected_provider=provider)


def audit_settlements(path, object_dir, account_id, envelope_id):
    """Read-only inventory of local evidence consistency, including legacy declarations."""
    records, subtotal = [], 0
    with closing(_connect(path, "ro")) as db:
        db.execute("BEGIN")
        budget = _snapshot(db, _check(db, account_id, envelope_id))
        for attempt, provider, state, actual, bill, ref in db.execute(
                "SELECT attempt_id,provider,state,actual_fen,bill_id,evidence_ref FROM attempts ORDER BY attempt_id"):
            status = "unsettled"
            accounting_date = None
            if state == "SETTLED":
                status = "legacy_unbound"
                if ref.startswith(PREFIX):
                    try:
                        doc, identity = _bill_document(object_dir, ref[len(PREFIX):], account_id, envelope_id, attempt)
                        if identity != (provider, bill, actual):
                            raise ValueError("bill differs from settled record")
                        status = "local_evidence_match"
                        subtotal += actual
                        # Legacy evidence remains valid for amount reconciliation.
                        # Never invent a date for period accounting.
                        try:
                            accounting_date = _date(doc.get("accounting_date")).isoformat()
                        except ValueError:
                            pass
                    except (OSError, ValueError, TypeError, RecursionError):
                        status = "evidence_invalid"
            records.append({"attempt_id": attempt, "state": state, "evidence_status": status,
                            "declared_actual_fen": actual, "evidence_ref": ref,
                            "provider": provider, "bill_id": bill, "accounting_date": accounting_date})
    complete = bool(records) and all(r["evidence_status"] == "local_evidence_match" for r in records)
    return {"schema": "spend-evidence-audit-v1", "account_id": account_id, "envelope_id": envelope_id,
            "budget_snapshot": budget, "records": records, "all_attempts_locally_reconciled": complete,
            "locally_matched_subtotal_fen": subtotal if any(r["evidence_status"] == "local_evidence_match" for r in records) else None,
            "complete_locally_matched_cost_fen": subtotal if complete else None,
            "provider_billing_verified": False, "payment_authorized": False}
