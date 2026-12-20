"""Offline integrity audit for normalized operations inputs; never authenticates a platform."""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import re
import sys

from .finance import _text, _unique_object, _invalid_constant
from .metrics import _instant, TYPES
from .operations import analyze

MAX_BYTES = 16 * 1024 * 1024


def _decode(data):
    return json.loads(data.decode("utf-8"), object_pairs_hook=_unique_object,
                      parse_constant=_invalid_constant)


def _read(path):
    if path.is_symlink() or not path.is_file():
        raise ValueError("not a regular evidence file")
    with path.open("rb") as stream:
        data = stream.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise ValueError("evidence file too large")
    return data


def _digest(data):
    return hashlib.sha256(data).hexdigest()


def _hash(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value):
        raise ValueError("invalid SHA256")
    return value


def audit(finance_bytes, metrics_bytes, manifest, object_dir):
    """Check bytes against a supplied manifest and compare declared receipt identity.

    The manifest is not trusted or signed. A match is local consistency only.
    No result is eligible for automated strategy or publishing.
    """
    finance, metrics = _decode(finance_bytes), _decode(metrics_bytes)
    report = analyze(finance, metrics)
    if not isinstance(manifest, dict) or manifest.get("schema") != "operations-evidence-v1":
        raise ValueError("invalid evidence manifest")
    if manifest.get("account_id") != report["account_id"]:
        raise ValueError("manifest account mismatch")
    for name, data in (("finance_sha256", finance_bytes), ("metrics_sha256", metrics_bytes)):
        if _hash(manifest.get(name)) != _digest(data):
            raise ValueError("snapshot digest mismatch")
    objects, receipts = manifest.get("objects"), manifest.get("receipts")
    if not isinstance(objects, dict) or not isinstance(receipts, dict):
        raise ValueError("missing evidence mappings")
    for ref, digest in objects.items():
        _text(ref, "evidence reference")
        _hash(digest)
    if set(receipts) - set(report["works"]):
        raise ValueError("receipt for unknown work")
    for ref in receipts.values():
        _text(ref, "receipt reference")
    root = Path(object_dir)
    if root.is_symlink() or not root.is_dir():
        raise ValueError("invalid evidence directory")
    refs = {row["evidence_ref"] for row in finance["records"]}
    refs.update(row["evidence_ref"] for row in metrics["snapshots"])
    refs.update(finance["coverage"][kind]["evidence_ref"] for kind in ("revenue", "cost")
                if finance["coverage"][kind]["complete"])
    refs.update(receipts.values())
    statuses, receipt_data = {}, {}
    receipt_refs = set(receipts.values())
    for ref in sorted(refs):
        digest = objects.get(ref)
        if digest is None:
            statuses[ref] = "not_manifested"
            continue
        try:
            data = _read(root / digest)
        except (OSError, ValueError):
            statuses[ref] = "missing_or_unreadable"
            continue
        if _digest(data) != digest:
            statuses[ref] = "digest_mismatch"
            continue
        statuses[ref] = "digest_match"
        if ref in receipt_refs:
            try:
                receipt_data[ref] = _decode(data)
            except (ValueError, RecursionError):
                receipt_data[ref] = None
    identity, tasks = {}, {}
    for work, item in report["works"].items():
        ref = receipts.get(work)
        receipt = receipt_data.get(ref)
        status = "missing_receipt" if ref is None else "receipt_not_consistent"
        if isinstance(receipt, dict):
            try:
                task = _text(receipt.get("task_id"), "task_id")
                published = _instant(receipt.get("published_at"))
                if (receipt.get("schema") == "work-receipt-v1"
                        and receipt.get("account_id") == report["account_id"]
                        and receipt.get("remote_id") == work
                        and receipt.get("content_type") in TYPES
                        and (item["content_type"] is None or receipt["content_type"] == item["content_type"])
                        and receipt.get("status") == "PUBLISHED"
                        and receipt.get("dry_run") is False
                        and receipt.get("origin") == "platform_export"
                        and published <= _instant(report["end"])):
                    status = "local_receipt_match"
                    tasks.setdefault(task, []).append(work)
            except (ValueError, TypeError):
                pass
        identity[work] = {"status": status, "evidence_ref": ref}
    for group in tasks.values():
        if len(group) > 1:
            for work in group:
                identity[work]["status"] = "conflicting_task_identity"
    report["local_evidence_audit"] = {
        "manifest_authenticity_verified": False,
        "snapshot_digests_match": True,
        "references": statuses,
        "all_required_digests_match": bool(refs) and all(s == "digest_match" for s in statuses.values()),
        "work_receipts": identity,
        "all_supplied_work_receipts_match": bool(identity) and all(
            item["status"] == "local_receipt_match" for item in identity.values()),
    }
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("finance", "metrics", "manifest", "object_dir"):
        parser.add_argument(name, type=Path)
    args = parser.parse_args(argv)
    try:
        report = audit(_read(args.finance), _read(args.metrics), _decode(_read(args.manifest)), args.object_dir)
        output = json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False)
    except (OSError, ValueError, TypeError, OverflowError, RecursionError) as exc:
        print(f"invalid evidence bundle: {exc}", file=sys.stderr)
        return 2
    print(output)
    checked = report["local_evidence_audit"]
    return 0 if checked["all_required_digests_match"] and checked["all_supplied_work_receipts_match"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
