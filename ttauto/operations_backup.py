"""Copy and re-audit a complete local operations archive and its required evidence."""
from __future__ import annotations

import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile

from .evidence_audit import _decode, _digest, _read, audit
from .metrics import _instant
from .operations_history import _check, _connect
from .operations_import import _directory


def _inspect(history, object_dir):
    """Verify all archived bundles, indexes and required objects; not authenticity."""
    root = _directory(object_dir)
    required, expected_bills, periods = set(), set(), {}
    count = 0
    with closing(_connect(history, "ro")) as db:
        db.execute("BEGIN")
        _check(db)
        if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise ValueError("archive integrity check failed")
        if db.execute("PRAGMA foreign_key_check").fetchone() is not None:
            raise ValueError("archive foreign key check failed")
        db.row_factory = sqlite3.Row
        for row in db.execute("SELECT * FROM bundles"):
            raw = tuple(row[name] for name in ("finance", "metrics", "manifest"))
            bundle_id = _digest(":".join(_digest(part) for part in raw).encode("ascii"))
            if bundle_id != row["bundle_id"]:
                raise ValueError("archive bundle digest mismatch")
            manifest = _decode(raw[2])
            report = audit(raw[0], raw[1], manifest, root)
            checked = report["local_evidence_audit"]
            if not (checked["all_required_digests_match"] and checked["all_supplied_work_receipts_match"]):
                raise ValueError("archive evidence incomplete")
            account = report["account_id"]
            if (account != row["account_id"] or report["start"] != row["start_at"]
                    or report["end"] != row["end_at"] or report["accounting_offset"] != row["accounting_offset"]
                    or report != _decode(row["report_json"].encode("utf-8"))):
                raise ValueError("archive metadata or report mismatch")
            periods.setdefault(account, []).append((_instant(report["start"]), _instant(report["end"]), report["accounting_offset"]))
            required.update(manifest["objects"][ref] for ref in checked["references"])
            for bill in _decode(raw[0])["records"]:
                key = (account, bill["source"], bill["record_id"])
                if key in expected_bills:
                    raise ValueError("duplicate archived bill")
                expected_bills.add(key)
            count += 1
        # Verify exact association, not only the existence of a bill key.
        indexed = {(r[0], r[1], r[2]): r[3] for r in db.execute(
            "SELECT account_id,source,record_id,bundle_id FROM bill_keys")}
        if set(indexed) != expected_bills:
            raise ValueError("archive bill index mismatch")
        for bundle_id, raw in db.execute("SELECT bundle_id,finance FROM bundles"):
            for bill in _decode(raw)["records"]:
                key = (bill["account_id"], bill["source"], bill["record_id"])
                if indexed[key] != bundle_id:
                    raise ValueError("archive bill association mismatch")
    for intervals in periods.values():
        intervals.sort()
        if len({offset for _, _, offset in intervals}) != 1 or any(
                a[1] > b[0] for a, b in zip(intervals, intervals[1:])):
            raise ValueError("archive period overlap or offset mismatch")
    return {"bundle_count": count, "account_count": len(periods), "bill_count": len(expected_bills),
            "required_object_count": len(required), "local_consistency_verified": True,
            "source_authenticity_verified": False, "strategy_eligible": False}, required


def verify_backup(directory):
    root = _directory(directory)
    report, required = _inspect(root / "history.sqlite", root / "objects")
    if {p.name for p in (root / "objects").iterdir()} != required:
        raise ValueError("backup object inventory mismatch")
    return report


def copy_archive(history, object_dir, destination):
    """Create a new verified archive directory; also used for non-overwriting restore.

    Requires trusted stationary paths and no concurrent replacement/deletion of
    evidence. The SQLite backup API provides a consistent database snapshot.
    """
    history, source, dest = Path(history), _directory(object_dir), Path(destination)
    if dest.exists() or dest.is_symlink():
        raise FileExistsError("destination already exists")
    parent = _directory(dest.parent)
    with tempfile.TemporaryDirectory(prefix=".operations-copy-", dir=parent) as tmp:
        stage = Path(tmp) / "archive"
        stage.mkdir(mode=0o700)
        objects = stage / "objects"
        objects.mkdir(mode=0o700)
        target_db = stage / "history.sqlite"
        fd = os.open(target_db, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.close(fd)
        with closing(_connect(history, "ro")) as db, closing(_connect(target_db, "rw")) as target:
            _check(db)
            db.backup(target)
        _, required = _inspect(target_db, source)
        for sha in sorted(required):
            raw = _read(source / sha)
            if _digest(raw) != sha:
                raise ValueError("evidence changed during copy")
            fd = os.open(objects / sha, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            with os.fdopen(fd, "wb") as stream:
                stream.write(raw)
        report = verify_backup(stage)
        if dest.exists() or dest.is_symlink():
            raise FileExistsError("destination already exists")
        stage.rename(dest)
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    for command, names in (("backup", ("history", "object_dir", "destination")),
                           ("verify", ("directory",)), ("restore", ("directory", "destination"))):
        child = sub.add_parser(command)
        for name in names:
            child.add_argument(name, type=Path)
    args = parser.parse_args(argv)
    try:
        if args.command == "backup":
            result = copy_archive(args.history, args.object_dir, args.destination)
        elif args.command == "verify":
            result = verify_backup(args.directory)
        else:
            verify_backup(args.directory)
            result = copy_archive(args.directory / "history.sqlite", args.directory / "objects", args.destination)
        print(json.dumps(result, ensure_ascii=False, allow_nan=False))
    except (OSError, sqlite3.Error, ValueError, TypeError, OverflowError, RecursionError) as exc:
        print(f"operations backup refused: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
