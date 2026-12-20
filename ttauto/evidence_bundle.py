"""Build a portable local evidence bundle from explicitly mapped export files."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import shutil
import sys
import tempfile

from .evidence_audit import _decode, _digest, _read, audit
from .finance import _text
from .operations import analyze

MAX_TOTAL_BYTES = 128 * 1024 * 1024
MAX_REFERENCES = 2048


def _category_extras(report, mapping, required):
    """Allow only optional category:<known work_id> references beyond required evidence."""
    supplied = set(mapping)
    required = set(required)
    extras = supplied - required
    allowed = {"category:" + work for work in report["works"]}
    if not required or not required <= supplied or len(supplied) > MAX_REFERENCES or extras - allowed:
        raise ValueError("unexpected or missing evidence references")
    return extras


def _validate_category_objects(report, mapping, root, extras):
    for ref in sorted(extras):
        sha = mapping[ref]
        raw = _read(root / sha)
        if _digest(raw) != sha:
            raise ValueError("category evidence digest mismatch")
        data = _decode(raw)
        if (not isinstance(data, dict) or data.get("schema") != "work-category-evidence-v1"
                or data.get("account_id") != report["account_id"] or data.get("work_id") != ref[len("category:"):]
                or len(_text(data.get("category"), "category")) > 80):
            raise ValueError("category evidence identity mismatch")


def build(finance_bytes, metrics_bytes, index_bytes, source_dir, destination):
    """Preserve original bytes, validate in staging, publish a new directory only.

    Local paths must be private, trusted and stationary. No platform authenticity
    or authorization is inferred from the input, index, or generated manifest.
    """
    finance, metrics, index = map(_decode, (finance_bytes, metrics_bytes, index_bytes))
    report = analyze(finance, metrics)
    if not isinstance(index, dict) or index.get("schema") != "evidence-files-v1":
        raise ValueError("invalid evidence file index")
    if index.get("account_id") != report["account_id"]:
        raise ValueError("index account mismatch")
    files, receipts = index.get("files"), index.get("receipts")
    if not isinstance(files, dict) or not isinstance(receipts, dict):
        raise ValueError("missing file or receipt mapping")
    if set(receipts) != set(report["works"]):
        raise ValueError("receipt mapping must cover exactly the supplied works")
    refs = {r["evidence_ref"] for r in finance["records"] + metrics["snapshots"]}
    refs.update(finance["coverage"][k]["evidence_ref"] for k in ("revenue", "cost")
                if finance["coverage"][k]["complete"])
    refs.update(_text(ref, "receipt reference") for ref in receipts.values())
    extras = _category_extras(report, files, refs)
    refs.update(extras)
    source, dest = Path(source_dir), Path(destination)
    if source.is_symlink() or not source.is_dir():
        raise ValueError("invalid source directory")
    if dest.exists() or dest.is_symlink():
        raise FileExistsError("destination already exists")
    if not dest.parent.is_dir() or dest.parent.is_symlink():
        raise ValueError("invalid destination parent")
    for filename in files.values():
        name = _text(filename, "filename")
        if name in (".", "..") or any(c in name for c in ("/", "\\", ":", "\x00")):
            raise ValueError("evidence filename must be a single local basename")
    stage = Path(tempfile.mkdtemp(prefix=".evidence-", dir=dest.parent))
    try:
        objects = stage / "objects"
        objects.mkdir(mode=0o700)
        mapping, total, cached = {}, 0, {}
        for ref in sorted(refs):
            filename = files[ref]
            if filename not in cached:
                raw = _read(source / filename)
                total += len(raw)
                if total > MAX_TOTAL_BYTES:
                    raise ValueError("evidence total exceeds limit")
                sha = _digest(raw)
                target = objects / sha
                if not target.exists():
                    target.write_bytes(raw)
                cached[filename] = sha
            mapping[ref] = cached[filename]
        manifest = {"schema": "operations-evidence-v1", "account_id": report["account_id"],
                    "finance_sha256": _digest(finance_bytes), "metrics_sha256": _digest(metrics_bytes),
                    "objects": mapping, "receipts": receipts}
        checked = audit(finance_bytes, metrics_bytes, manifest, objects)["local_evidence_audit"]
        if not (checked["all_required_digests_match"] and checked["all_supplied_work_receipts_match"]):
            raise ValueError("local evidence audit incomplete")
        _validate_category_objects(report, mapping, objects, extras)
        for name, raw in (("finance.json", finance_bytes), ("metrics.json", metrics_bytes),
                          ("source_index.json", index_bytes),
                          ("manifest.json", json.dumps(manifest, ensure_ascii=False, sort_keys=True,
                                                       allow_nan=False).encode("utf-8"))):
            (stage / name).write_bytes(raw)
        if dest.exists() or dest.is_symlink():
            raise FileExistsError("destination already exists")
        stage.rename(dest)
    finally:
        if stage.exists():
            shutil.rmtree(stage)
    return {"status": "prepared", "references": len(mapping), "objects": len(set(mapping.values())),
            "source_authenticity_verified": False, "strategy_eligible": False}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("finance", "metrics", "index", "source_dir", "destination"):
        parser.add_argument(name, type=Path)
    args = parser.parse_args(argv)
    try:
        result = build(_read(args.finance), _read(args.metrics), _read(args.index),
                       args.source_dir, args.destination)
    except (OSError, ValueError, TypeError, OverflowError, RecursionError) as exc:
        print(f"bundle refused: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False, allow_nan=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
