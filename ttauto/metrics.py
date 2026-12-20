"""Offline work-level cumulative counters, with exact interval boundaries."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import sys

from .finance import _text, _unique_object, _invalid_constant

METRICS = ("impressions", "reads", "plays", "likes", "comments", "shares", "favorites")
TYPES = ("article", "micro_post", "video")


def _instant(value):
    text = _text(value, "timestamp")
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if dt.tzinfo is None or "T" not in text:
            raise ValueError("timestamp requires explicit offset and time")
        return dt.astimezone(timezone.utc)
    except (ValueError, OverflowError) as exc:
        raise ValueError("invalid offset-aware timestamp") from exc


def summarize(document):
    """Compare cumulative counters only at exact endpoints; never sum snapshots.

    Unknown, missing and decreasing counters yield no interval delta. The
    report covers supplied works only, not the entire account. No provenance
    claims are independently verified and no ratios or revenue are inferred.
    """
    if not isinstance(document, dict) or document.get("schema") != "metrics-v1":
        raise ValueError("invalid schema")
    account = _text(document.get("account_id"), "account_id")
    source = _text(document.get("source"), "source")
    start, end = _instant(document.get("start")), _instant(document.get("end"))
    if start >= end:
        raise ValueError("invalid interval")
    rows = document.get("snapshots")
    if not isinstance(rows, list):
        raise ValueError("snapshots must be a list")
    works, seen = {}, {}
    duplicates = 0
    for row in rows:
        if not isinstance(row, dict) or row.get("account_id") != account or row.get("source") != source:
            raise ValueError("snapshot account or source mismatch")
        work = _text(row.get("work_id"), "work_id")
        kind = row.get("content_type")
        if kind not in TYPES:
            raise ValueError("invalid content_type")
        observed = _instant(row.get("observed_at"))
        if not start <= observed <= end:
            raise ValueError("snapshot outside interval")
        evidence = _text(row.get("evidence_ref"), "evidence_ref")
        counters = row.get("cumulative")
        if not isinstance(counters, dict) or set(counters) - set(METRICS):
            raise ValueError("invalid counter keys")
        counts = {name: counters.get(name) for name in METRICS}
        if any(v is not None and (type(v) is not int or v < 0) for v in counts.values()):
            raise ValueError("counters must be nonnegative integers or null")
        entry = (kind, counts, evidence)
        key = (work, observed)
        if key in seen:
            if seen[key] != entry:
                raise ValueError("conflicting snapshot at same instant")
            duplicates += 1
            continue
        seen[key] = entry
        data = works.setdefault(work, {"content_type": kind, "snapshots": {}})
        if data["content_type"] != kind:
            raise ValueError("work content_type changed")
        data["snapshots"][observed] = (counts, evidence)

    report = {"schema": "metrics-report-v1", "account_id": account, "source": source,
              "start": start.isoformat(), "end": end.isoformat(),
              "source_authenticity_verified": False, "account_coverage_verified": False,
              "unique_snapshots": len(seen), "duplicate_snapshots": duplicates,
              "works": {}, "observed_work_totals": {}}
    for work, data in sorted(works.items()):
        history = data["snapshots"]
        first = history.get(start)
        last = history.get(end)
        changes, reasons = {}, {}
        for name in METRICS:
            series = [history[t][0][name] for t in sorted(history) if history[t][0][name] is not None]
            if first is None or last is None:
                reason = "missing_endpoint"
            elif first[0][name] is None or last[0][name] is None:
                reason = "unknown_endpoint"
            elif any(b < a for a, b in zip(series, series[1:])):
                reason = "counter_decreased"
            else:
                reason = "ok"
            reasons[name] = reason
            changes[name] = last[0][name] - first[0][name] if reason == "ok" else None
        report["works"][work] = {"content_type": data["content_type"],
            "start_cumulative": first[0] if first else None,
            "end_cumulative": last[0] if last else None,
            "start_evidence_ref": first[1] if first else None,
            "end_evidence_ref": last[1] if last else None,
            "delta": changes, "delta_status": reasons, "snapshots_count": len(history)}
    for name in METRICS:
        values = [work["delta"][name] for work in report["works"].values()]
        known = [value for value in values if value is not None]
        report["observed_work_totals"][name] = {"known_delta_subtotal": sum(known) if known else None,
            "known_works": len(known), "unknown_works": len(values) - len(known),
            "complete_for_supplied_works": bool(values) and len(known) == len(values)}
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("snapshot", type=Path)
    args = parser.parse_args(argv)
    try:
        document = json.loads(args.snapshot.read_text(encoding="utf-8"),
                              object_pairs_hook=_unique_object, parse_constant=_invalid_constant)
        report = summarize(document)
        output = json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False)
    except (OSError, ValueError, TypeError, RecursionError) as exc:
        print(f"invalid snapshot: {exc}", file=sys.stderr)
        return 2
    print(output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
