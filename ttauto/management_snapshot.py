"""Read-only management snapshot of explicitly selected local data sources."""
import argparse
from collections import Counter
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import sys

from .finance import _date, _text, _unique_object, _invalid_constant
from .operations import _offset
from .operations_history import _connect
from .management_finance import finance_summary
from .management_media import media_section, media_view
from .management_interruption import interruption_section, interruption_view
from .management_experiments import experiment_summary
from .operations_archived_trends import archived_trends
from .spend_evidence import audit_settlements

TYPES = ("article", "micro_post", "video")
MAX_TASKS = 10000
MAX_PAYLOAD_BYTES = 64 * 1024 * 1024
STATUSES = frozenset("COLLECTED SELECTED CONTENT_GENERATED QUALITY_PASSED READY RUNNING PUBLISHING PUBLISHED FAILED BLOCKED UNKNOWN TOPIC_REVIEW GENERATING FACT_CHECKING QUALITY_CHECKING COMPLIANCE_CHECKING MEDIA_CHECKING SECOND_REVIEW REVISION_REQUIRED NEEDS_HUMAN REJECTED FAIL_CLOSED".split())


def _queue(path, day, tz=None):
    # Use existing production and release classifications, not a new approval gate.
    from .scheduler.production_stats import generation_day, video_cohort, resolve_production_type, local_ready_candidate
    from content_quality.video_release_hold import audit_release_states, release_hold
    with closing(_connect(path, "ro")) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        db.row_factory = sqlite3.Row
        if db.execute("SELECT count(*) FROM tasks").fetchone()[0] > MAX_TASKS:
            raise ValueError("queue snapshot exceeds task limit")
        size = db.execute("SELECT coalesce(sum(length(CAST(payload_json AS BLOB))),0) FROM tasks").fetchone()[0]
        if size > MAX_PAYLOAD_BYTES:
            raise ValueError("queue snapshot exceeds payload limit")
        rows = db.execute("SELECT task_id,trend_id,status,content_type,payload_json FROM tasks").fetchall()
        by_status = Counter(row["status"] if row["status"] in STATUSES else "UNRECOGNIZED" for row in rows)
        generated = dict.fromkeys(TYPES, 0)
        ready = dict.fromkeys(TYPES[:2], 0)
        malformed = unclassified = 0
        valid = []
        for row in rows:
            try:
                payload = json.loads(row["payload_json"] or "{}", object_pairs_hook=_unique_object,
                                     parse_constant=_invalid_constant)
                if not isinstance(payload, dict):
                    raise ValueError("invalid payload")
            except (ValueError, TypeError, RecursionError):
                malformed += 1
                continue
            valid.append(row)
            kind = resolve_production_type(row, payload)
            gen = payload.get("generation")
            if isinstance(gen, dict) and gen.get("ok") is True and generation_day(gen.get("generated_at"), tz) == day:
                if kind in generated:
                    generated[kind] += 1
                else:
                    unclassified += 1
            if local_ready_candidate(row, payload) and not release_hold(row["content_type"], payload):
                ready[kind] += 1
        risk = audit_release_states(db)
        return {"scope": "selected_queue_all_accounts_not_verified", "task_count": len(rows),
                "by_status": dict(by_status), "generation_day": day, "generated_scripts_by_type": generated,
                "generated_unclassified": unclassified, "invalid_payload_count": malformed,
                "local_ready_candidates_by_type": ready, "video_production": video_cohort(valid, day, tz),
                "active_release_risk_by_status": risk["by_status"], "held_release_count": len(risk["held_tasks"]),
                "publication_verified": False}


def _finance(path, objects, account, start, end, offset):
    return finance_summary(path, objects, account, start, end, offset)


def _budget(path, objects, account, envelope):
    r = audit_settlements(path, objects, account, envelope)
    return {"budget_snapshot": r["budget_snapshot"], "attempt_count": len(r["records"]),
            "evidence_status_counts": dict(Counter(x["evidence_status"] for x in r["records"])),
            "complete_locally_matched_cost_fen": r["complete_locally_matched_cost_fen"],
            "all_attempts_locally_reconciled": r["all_attempts_locally_reconciled"],
            "provider_billing_verified": False}


def _strategy(path, objects, account, start, end, offset):
    r = archived_trends(path, objects, account, start, end, offset)
    trend = r["trend_report"]
    return {"archived_period_coverage_complete": r["archived_period_coverage_complete"],
            "review_signals_by_type": None if trend is None else [
                {"content_type": g["label"][0], "signal": g["signal"], "limitations": g["limitations"]}
                for g in trend["by_content_type"]],
            "review_signals_by_category": None if trend is None else [
                {"category": g["label"][0], "signal": g["signal"], "limitations": g["limitations"]}
                for g in trend["by_category"]], "action_authorized": False}


def _section(read):
    try:
        return {"status": "READ_OK", "data": read()}
    except (OSError, sqlite3.Error, ValueError, TypeError, OverflowError, RecursionError, ImportError, KeyError):
        # Do not expose absolute paths, SQL, or exception messages to a future UI.
        return {"status": "UNAVAILABLE_OR_INVALID", "data": None}


def management_snapshot(*, queue_path, archive_path, archive_objects, budget_path, budget_objects,
                        account_id, envelope_id, day, start_date, end_date, accounting_offset, proposal_registry=None, media_path=None, interruption_report_dir=None):
    account = _text(account_id, "account_id")
    _text(envelope_id, "envelope_id")
    _date(day)
    if _date(start_date) > _date(end_date):
        raise ValueError("invalid date range")
    tz = _offset(accounting_offset)
    sections = {"production": _section(lambda: _queue(queue_path, day, tz)),
                "finance": _section(lambda: _finance(archive_path, archive_objects, account, start_date, end_date, accounting_offset)),
                "budget": _section(lambda: _budget(budget_path, budget_objects, account, envelope_id)),
                "strategy": _section(lambda: _strategy(archive_path, archive_objects, account, start_date, end_date, accounting_offset))}
    alerts = [name.upper() + "_UNAVAILABLE" for name, section in sections.items() if section["data"] is None]
    p, f, b, s = (sections[name]["data"] for name in ("production", "finance", "budget", "strategy"))
    if p is not None:
        if p["held_release_count"]:
            alerts.append("ACTIVE_RELEASE_HOLDS")
        if p["invalid_payload_count"] or p["generated_unclassified"] or p["by_status"].get("UNRECOGNIZED"):
            alerts.append("QUEUE_DATA_ISSUES")
    if f is not None and (not f["archived_period_coverage_complete"] or f["declared_reconciled_net_fen"] is None):
        alerts.append("FINANCE_INCOMPLETE")
    if b is not None:
        if b["budget_snapshot"]["blocked"]:
            alerts.append("BUDGET_ADMISSION_BLOCKED")
        if b["attempt_count"] and not b["all_attempts_locally_reconciled"]:
            alerts.append("BILL_EVIDENCE_INCOMPLETE")
    if s is not None and not s["archived_period_coverage_complete"]:
        alerts.append("STRATEGY_HISTORY_INCOMPLETE")
    report = {"schema": "management-snapshot-v1", "account_id": account, "generation_day": day,
            "start_date": start_date, "end_date": end_date, "accounting_offset": accounting_offset,
            "sections": sections, "alerts": alerts, "read_only": True,
            "cross_source_atomic": False, "queue_account_identity_verified": False,
            "budget_in_finance_reconciled": False, "runtime_health_verified": False,
            "publish_authorized": False, "payment_authorized": False, "action_authorized": False}
    if proposal_registry is not None:
        section = _section(lambda: experiment_summary(proposal_registry, archive_path, archive_objects,
                                                       account, start_date, end_date, accounting_offset))
        report["experiment_review"] = section
        if section["data"] is None:
            alerts.append("EXPERIMENT_REVIEW_UNAVAILABLE")
        else:
            counts = section["data"]["signal_counts"]
            if counts["REVIEW_STOP"]:
                alerts.append("EXPERIMENT_STOP_REVIEW")
            if counts["INSUFFICIENT_OBSERVATION"]:
                alerts.append("EXPERIMENT_OBSERVATION_INCOMPLETE")
    if media_path is not None:
        report["media_health"] = media_section(media_path)
        _, media_alerts = media_view(report["media_health"])
        alerts.extend(media_alerts)
    if interruption_report_dir is not None:
        report["interruption_audit"] = interruption_section(interruption_report_dir)
        _, interruption_alerts = interruption_view(report["interruption_audit"])
        alerts.extend(interruption_alerts)
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("queue_path", "archive_path", "archive_objects", "budget_path", "budget_objects"):
        parser.add_argument(name, type=Path)
    for name in ("account_id", "envelope_id", "day", "start_date", "end_date", "accounting_offset"):
        parser.add_argument(name)
    parser.add_argument("--proposal-registry", type=Path)
    parser.add_argument("--media-path", type=Path)
    parser.add_argument("--interruption-report-dir", type=Path)
    try:
        report = management_snapshot(**vars(parser.parse_args(argv)))
        output = json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False)
    except (ValueError, TypeError, OverflowError, RecursionError):
        print("invalid management snapshot request", file=sys.stderr)
        return 2
    print(output)
    return 1 if report["alerts"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
