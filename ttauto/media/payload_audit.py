"""Bounded, read-only audit of stored media payload structure, not license validity."""
import argparse
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import sys

from .payload_integrity import PayloadIntegrityError, decode_payload

MAX_ROWS = 10000
MAX_BYTES = 64 * 1024 * 1024


def audit_payloads(path):
    path = Path(path)
    if path.is_symlink() or not path.is_file():
        raise ValueError("existing regular database required")
    with closing(sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True, timeout=5)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        if db.execute("SELECT type FROM sqlite_master WHERE name='media_assets'").fetchone() != ('table',):
            raise ValueError("media table required")
        count, size = db.execute("SELECT count(*), coalesce(sum(length(CAST(payload_json AS BLOB))),0) FROM media_assets").fetchone()
        if count > MAX_ROWS or size > MAX_BYTES:
            raise ValueError("media audit exceeds limits")
        invalid, absent, valid, seen = [], [], 0, set()
        for aid, raw in db.execute("SELECT asset_id, payload_json FROM media_assets ORDER BY asset_id"):
            if not isinstance(aid, str) or not aid.strip() or len(aid) > 256 or aid in seen:
                raise ValueError("invalid media identity")
            seen.add(aid)
            if raw is None:
                absent.append(aid)
                continue
            try:
                decode_payload(raw)
            except PayloadIntegrityError:
                invalid.append(aid)
            else:
                valid += 1
        return {"schema": "media-payload-audit-v1", "row_count": count,
                "structurally_valid_count": valid, "legacy_null_count": len(absent),
                "invalid_count": len(invalid), "invalid_asset_ids": invalid,
                "legacy_null_asset_ids": absent, "read_only": True,
                "license_validity_verified": False, "publish_authorized": False,
                "repair_authorized": False}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database", type=Path)
    try:
        report = audit_payloads(parser.parse_args(argv).database)
    except (OSError, sqlite3.Error, ValueError, OverflowError):
        print("media payload audit unavailable or invalid", file=sys.stderr)
        return 2
    print(json.dumps(report, ensure_ascii=True, allow_nan=False))
    return 1 if report["invalid_count"] or report["legacy_null_count"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
