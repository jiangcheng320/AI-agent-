"""Durable offline spending envelope; no provider calls or billing authority."""
from contextlib import closing
import os

from .operations_history import _connect

APP_ID = 0x54544247
MAX_FEN = 10**12


def _identity(value):
    if not isinstance(value, str) or not value.strip() or value != value.strip() or len(value) > 256:
        raise ValueError("invalid identity")
    return value


def _amount(value, *, positive=False):
    if type(value) is not int or not int(positive) <= value <= MAX_FEN:
        raise ValueError("invalid CNY amount in fen")
    return value


def initialize(path, account_id, envelope_id, cap_fen):
    account_id, envelope_id = _identity(account_id), _identity(envelope_id)
    cap_fen = _amount(cap_fen)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    os.close(fd)
    with closing(_connect(path, "rw")) as db, db:
        db.executescript(f"""
        BEGIN IMMEDIATE;
        PRAGMA application_id={APP_ID};
        PRAGMA user_version=1;
        CREATE TABLE envelope (account_id TEXT NOT NULL, envelope_id TEXT NOT NULL, cap_fen INTEGER NOT NULL);
        CREATE TABLE attempts (attempt_id TEXT PRIMARY KEY, provider TEXT NOT NULL,
            bound_fen INTEGER NOT NULL, state TEXT NOT NULL CHECK(state IN ('RESERVED','UNKNOWN','SETTLED')),
            actual_fen INTEGER, bill_id TEXT, evidence_ref TEXT, UNIQUE(provider,bill_id));
        """)
        db.execute("INSERT INTO envelope VALUES(?,?,?)", (account_id, envelope_id, cap_fen))


def _check(db, account_id, envelope_id):
    if (db.execute("PRAGMA application_id").fetchone()[0] != APP_ID
            or db.execute("PRAGMA user_version").fetchone()[0] != 1):
        raise ValueError("not an initialized spending envelope")
    rows = db.execute("SELECT * FROM envelope").fetchall()
    if len(rows) != 1 or rows[0][:2] != (_identity(account_id), _identity(envelope_id)):
        raise ValueError("spending envelope identity mismatch")
    return _amount(rows[0][2])


def _snapshot(db, cap):
    held = settled = pending = unknown = overruns = 0
    for attempt, provider, bound, state, actual, bill, evidence in db.execute(
            "SELECT attempt_id,provider,bound_fen,state,actual_fen,bill_id,evidence_ref FROM attempts"):
        _identity(attempt)
        _identity(provider)
        _amount(bound, positive=True)
        if state == "SETTLED":
            settled += _amount(actual)
            _identity(bill)
            _identity(evidence)
            overruns += int(actual > bound)
        elif state in ("RESERVED", "UNKNOWN") and actual is None and bill is None and evidence is None:
            held += bound
            pending += int(state == "RESERVED")
            unknown += int(state == "UNKNOWN")
        else:
            raise ValueError("invalid attempt state")
    blocked = bool(unknown or overruns or held + settled >= cap)
    return {"cap_fen": cap, "reserved_fen": held, "declared_settled_fen": settled,
            "pending_count": pending, "unknown_count": unknown, "overrun_count": overruns,
            "remaining_admission_fen": 0 if blocked else cap - held - settled,
            "blocked": blocked, "provider_billing_verified": False, "payment_authorized": False}


def snapshot(path, account_id, envelope_id):
    with closing(_connect(path, "ro")) as db:
        db.execute("BEGIN")
        return _snapshot(db, _check(db, account_id, envelope_id))


def reserve(path, account_id, envelope_id, attempt_id, provider, bound_fen, *, authorized=False):
    """New attempt only; even an identical replay must not authorize a second call."""
    return _reserve(path, account_id, envelope_id, attempt_id, provider, bound_fen,
                    authorized=authorized, state="RESERVED")


def reserve_dispatch(path, account_id, envelope_id, attempt_id, provider, bound_fen, *, authorized=False, single_use=False):
    """Atomically hold funds and mark billing unresolved before invoking an adapter."""
    return _reserve(path, account_id, envelope_id, attempt_id, provider, bound_fen,
                    authorized=authorized, state="UNKNOWN", single_use=single_use)


def _reserve(path, account_id, envelope_id, attempt_id, provider, bound_fen, *, authorized, state, single_use=False):
    attempt_id, provider = _identity(attempt_id), _identity(provider)
    bound_fen = _amount(bound_fen, positive=True)
    if authorized is not True:
        raise ValueError("explicit local reservation authorization required")
    with closing(_connect(path, "rw")) as db, db:
        db.execute("BEGIN IMMEDIATE")
        cap = _check(db, account_id, envelope_id)
        if single_use is True and db.execute("SELECT 1 FROM attempts LIMIT 1").fetchone():
            raise ValueError("single-call envelope already used")
        if db.execute("SELECT 1 FROM attempts WHERE attempt_id=?", (attempt_id,)).fetchone():
            raise ValueError("attempt already recorded; do not retry")
        report = _snapshot(db, cap)
        if report["blocked"] or bound_fen > report["remaining_admission_fen"]:
            raise ValueError("budget admission blocked")
        db.execute("INSERT INTO attempts VALUES(?,?,?,?,NULL,NULL,NULL)",
                   (attempt_id, provider, bound_fen, state))
        return _snapshot(db, cap)


def settle(path, account_id, envelope_id, attempt_id, *, actual_fen=None, bill_id=None, evidence_ref=None, expected_provider=None):
    """Unknown charges freeze admission; explicit declared bills may later resolve them."""
    attempt_id = _identity(attempt_id)
    if expected_provider is not None:
        _identity(expected_provider)
    if actual_fen is None:
        if bill_id is not None or evidence_ref is not None:
            raise ValueError("unknown charge cannot carry a settled bill")
        target = ("UNKNOWN", None, None, None)
    else:
        target = ("SETTLED", _amount(actual_fen), _identity(bill_id), _identity(evidence_ref))
    with closing(_connect(path, "rw")) as db, db:
        db.execute("BEGIN IMMEDIATE")
        cap = _check(db, account_id, envelope_id)
        _snapshot(db, cap)
        row = db.execute("SELECT provider,state,actual_fen,bill_id,evidence_ref FROM attempts WHERE attempt_id=?", (attempt_id,)).fetchone()
        if row is None:
            raise ValueError("unknown attempt")
        if expected_provider is not None and row[0] != expected_provider:
            raise ValueError("bill provider mismatch")
        row = row[1:]
        if row != target:
            if row[0] == "SETTLED":
                raise ValueError("settled bill cannot be replaced")
            db.execute("UPDATE attempts SET state=?,actual_fen=?,bill_id=?,evidence_ref=? WHERE attempt_id=?", (*target, attempt_id))
        return _snapshot(db, cap)
