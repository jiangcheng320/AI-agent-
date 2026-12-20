"""Dedicated local archive of audited operations snapshots (not a trusted ledger)."""
from __future__ import annotations

import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import sys

from .evidence_audit import _decode, _digest, _read, audit

APP_ID = 0x54544148
VERSION = 1


def _connect(path, mode):
    path = Path(path)
    if path.is_symlink() or not path.is_file():
        raise ValueError("archive must be an existing regular file")
    return sqlite3.connect(path.absolute().as_uri() + "?mode=" + mode, uri=True, timeout=5)


def _check(db):
    if (db.execute("PRAGMA application_id").fetchone()[0] != APP_ID
            or db.execute("PRAGMA user_version").fetchone()[0] != VERSION):
        raise ValueError("not an initialized operations archive")


def initialize(path):
    """Explicit creation only; never replace an existing file or database."""
    path = Path(path)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    os.close(fd)
    with closing(_connect(path, "rw")) as db:
        db.executescript(f"""
        BEGIN IMMEDIATE;
        PRAGMA application_id = {APP_ID};
        PRAGMA user_version = {VERSION};
        CREATE TABLE bundles (
            bundle_id TEXT PRIMARY KEY, account_id TEXT NOT NULL,
            start_at TEXT NOT NULL, end_at TEXT NOT NULL, accounting_offset TEXT NOT NULL,
            finance BLOB NOT NULL, metrics BLOB NOT NULL, manifest BLOB NOT NULL,
            report_json TEXT NOT NULL,
            UNIQUE(account_id, start_at, end_at)
        );
        CREATE TABLE bill_keys (
            account_id TEXT NOT NULL, source TEXT NOT NULL, record_id TEXT NOT NULL,
            bundle_id TEXT NOT NULL REFERENCES bundles(bundle_id),
            PRIMARY KEY(account_id, source, record_id)
        );
        COMMIT;
        """)


def archive(path, finance_bytes, metrics_bytes, manifest_bytes, object_dir):
    """Archive locally consistent bundles once; reject overlap or reused bill IDs.

    External evidence objects remain in their supplied directory. The archive
    preserves input bytes and the audit report, not independent authenticity.
    Requires a trusted, stationary local filesystem, not hostile DB writers.
    """
    manifest = _decode(manifest_bytes)
    report = audit(finance_bytes, metrics_bytes, manifest, object_dir)
    checked = report["local_evidence_audit"]
    if not (checked["all_required_digests_match"] and checked["all_supplied_work_receipts_match"]):
        raise ValueError("local evidence audit incomplete")
    account = report["account_id"]
    start, end = report["start"], report["end"]
    offset = report["accounting_offset"]
    bundle_id = _digest(":".join(_digest(raw) for raw in
                                 (finance_bytes, metrics_bytes, manifest_bytes)).encode("ascii"))
    finance = _decode(finance_bytes)
    output = json.dumps(report, ensure_ascii=False, sort_keys=True, allow_nan=False)
    # Refuse unrelated databases before opening a write connection.
    with closing(_connect(path, "ro")) as db:
        _check(db)
    with closing(_connect(path, "rw")) as db:
        db.execute("PRAGMA foreign_keys=ON")
        with db:
            db.execute("BEGIN IMMEDIATE")
            _check(db)
            if db.execute("SELECT 1 FROM bundles WHERE bundle_id=?", (bundle_id,)).fetchone():
                return {"status": "duplicate", "bundle_id": bundle_id}
            if db.execute("SELECT 1 FROM bundles WHERE account_id=? AND accounting_offset<>?",
                          (account, offset)).fetchone():
                raise ValueError("accounting offset changed")
            if db.execute("SELECT 1 FROM bundles WHERE account_id=? AND start_at<? AND end_at>?",
                          (account, end, start)).fetchone():
                raise ValueError("overlapping archived period; no automatic replacement")
            for row in finance["records"]:
                if db.execute("SELECT 1 FROM bill_keys WHERE account_id=? AND source=? AND record_id=?",
                              (account, row["source"], row["record_id"])).fetchone():
                    raise ValueError("accounting record already archived")
            db.execute("INSERT INTO bundles VALUES (?,?,?,?,?,?,?,?,?)",
                       (bundle_id, account, start, end, offset, finance_bytes, metrics_bytes,
                        manifest_bytes, output))
            db.executemany("INSERT INTO bill_keys VALUES (?,?,?,?)",
                           [(account, row["source"], row["record_id"], bundle_id) for row in finance["records"]])
    return {"status": "archived", "bundle_id": bundle_id}


def list_bundles(path):
    with closing(_connect(path, "ro")) as db:
        _check(db)
        db.row_factory = sqlite3.Row
        return [dict(row) for row in db.execute(
            "SELECT bundle_id, account_id, start_at, end_at, accounting_offset "
            "FROM bundles ORDER BY account_id, start_at, bundle_id")]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    for command in ("init", "import", "list"):
        child = sub.add_parser(command)
        child.add_argument("archive", type=Path)
        if command == "import":
            for name in ("finance", "metrics", "manifest", "object_dir"):
                child.add_argument(name, type=Path)
    args = parser.parse_args(argv)
    try:
        if args.command == "init":
            initialize(args.archive)
            result = {"status": "initialized"}
        elif args.command == "import":
            result = archive(args.archive, _read(args.finance), _read(args.metrics),
                             _read(args.manifest), args.object_dir)
        else:
            result = list_bundles(args.archive)
        print(json.dumps(result, ensure_ascii=False, allow_nan=False))
    except (OSError, sqlite3.Error, ValueError, TypeError, OverflowError, RecursionError) as exc:
        print(f"archive operation refused: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
