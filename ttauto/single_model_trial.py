"""Explicit isolated one-request trial; no collection, assets, or publishing."""
import argparse
import getpass
import json
import os
from pathlib import Path
from urllib.parse import urlsplit

from content_quality import seal_key
from content_quality.release_gate import ReleaseGate
from . import db_guard, spend_budget
from .config import load_config
from .drafts import export_ready_drafts
from .pipeline import ContentPipeline, qualification_block, news_body_requirement, topic_from_task
from .queue import TaskQueue, topic_review
from .scheduler.runner import build_review_orchestrator
from .timeutil import now_iso
from .writer.approved_client import ApprovedSingleTaskBudget, MODELS, marked_file
from .writer.service import ContentGenerationService


def validate_config(cfg):
    if (cfg.app.mode != "dry_run" or not cfg.quality.enabled or not cfg.llm.enabled
            or "micro_post" in cfg.media.require_media_for):
        raise ValueError("dry_run, quality, text model and media-free micro-post required")


def prepare(cfg, queue, task_id):
    validate_config(cfg)
    marked_file(queue.db_path)
    task = queue.get_task(task_id)
    url = urlsplit(task.source_url or "") if task else None
    if (task is None or task.source != "cctv_sports" or task.status not in ("COLLECTED", "SELECTED")
            or task.content_type not in ("", None, "micro_post")
            or url.scheme != "https" or url.hostname != "sports.cctv.com"
            or qualification_block(task) or news_body_requirement(topic_from_task(task), "micro_post")):
        raise ValueError("eligible sports micro-post source required")
    topic_review.ensure_pass(queue, task, config=cfg)
    if task.status == "COLLECTED":
        queue.update_status(task_id, "SELECTED", payload={"content_type": "micro_post"})
    _, revision = queue.bind_generation_type(task_id, "micro_post", queue.get_content_revision(task_id))
    return revision


def run_trial(cfg, queue, budget, export_dir):
    validate_config(cfg)
    budget.require_scope(queue, cfg.app.mode, "micro_post")
    seal_key.load(force=True)
    review = build_review_orchestrator(cfg, cfg.app.timezone)
    pipeline = ContentPipeline(cfg, queue, ContentGenerationService(None, timezone=cfg.app.timezone),
                               review=review, approved_budget=budget, now=now_iso(cfg.app.timezone))
    outcome = pipeline.run_for_task(budget.task_id, "micro_post", eligible_only=True)
    gate = ReleaseGate(review.recorder, task_queue=queue, timezone=cfg.app.timezone,
                       require_media_types=cfg.media.require_media_for,
                       publish_daily_cap=cfg.limits.publish_daily_cap)
    exported = export_ready_drafts(queue, export_dir, content_types=["micro_post"],
                                  task_id=budget.task_id, limit=1, gate=gate) if outcome.ok else None
    return {"outcome": outcome.to_dict(), "export": exported, "receipt": budget._receipt,
            "budget": spend_budget.snapshot(budget.path, budget.account, budget.envelope),
            "real_publish_executed": False, "actual_cost_verified": False}


def local_dir(root, name):
    path = root / name
    if path.is_symlink() or (path.exists() and not path.is_dir()):
        raise ValueError("unsafe trial directory")
    path.mkdir(mode=0o700, exist_ok=True)
    return path


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("prepare", "run"))
    parser.add_argument("--workspace", required=True, type=Path)
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--task", required=True)
    parser.add_argument("--account", required=True)
    parser.add_argument("--envelope", required=True)
    parser.add_argument("--cap-fen", required=True, type=int)
    parser.add_argument("--model", choices=MODELS, default=MODELS[0])
    parser.add_argument("--max-tokens", type=int, default=1024)
    parser.add_argument("--revision")
    parser.add_argument("--snapshot-sha256")
    parser.add_argument("--approve-one-call", action="store_true")
    parser.add_argument("--confirm-provider-cap", action="store_true")
    args = parser.parse_args(argv)
    root = args.workspace.absolute()
    if not root.is_dir() or root.resolve() != root:
        parser.error("existing isolated non-symlink workspace required")
    if not 128 <= args.max_tokens <= 2048:
        parser.error("max-tokens must be 128..2048")
    spend_budget._amount(args.cap_fen, positive=True)
    cfg = load_config(args.config, use_env=False)
    validate_config(cfg)
    qpath = marked_file(root / "tasks.db")
    bpath = root / "trial-budget.db"
    plan_path = root / "trial-plan.json"
    cfg.quality.audit_dir = str(local_dir(root, "trial-audit"))
    os.environ.pop("TTAUTO_SEAL_KEY_FILE", None)
    os.environ["TTAUTO_SEAL_KEY_DIR"] = str(local_dir(root, "trial-seal"))
    seal_key.reset_cache()
    with TaskQueue(qpath).init_db() as queue:
        if args.action == "prepare":
            if (bpath.exists() or bpath.is_symlink() or db_guard.marker_path(bpath).exists()
                    or plan_path.exists() or plan_path.is_symlink()):
                parser.error("trial envelope already exists; never reset to retry")
            revision = prepare(cfg, queue, args.task)
            spend_budget.initialize(bpath, args.account, args.envelope, args.cap_fen)
            db_guard.mark_as_test(bpath)
            result = dict(task_id=args.task, revision_id=revision.revision_id,
                          snapshot_sha256=revision.snapshot_sha256, account=args.account,
                          envelope=args.envelope, cap_fen=args.cap_fen, model=args.model,
                          max_tokens=args.max_tokens, request_sent=False)
            with plan_path.open("x", encoding="utf-8") as handle:
                json.dump(result, handle, ensure_ascii=False)
                handle.flush()
                os.fsync(handle.fileno())
        else:
            if not (args.approve_one_call and args.confirm_provider_cap and args.revision and args.snapshot_sha256):
                parser.error("explicit approval, externally enforced provider cap and prepared revision required")
            expected = dict(task_id=args.task, revision_id=args.revision,
                            snapshot_sha256=args.snapshot_sha256, account=args.account,
                            envelope=args.envelope, cap_fen=args.cap_fen, model=args.model,
                            max_tokens=args.max_tokens, request_sent=False)
            if (plan_path.is_symlink() or not plan_path.is_file()
                    or json.loads(plan_path.read_text(encoding="utf-8")) != expected):
                parser.error("prepared plan mismatch")
            current = queue.get_content_revision(args.task)
            if current is None or (current.revision_id, current.snapshot_sha256) != (args.revision, args.snapshot_sha256):
                parser.error("prepared revision mismatch")
            report = spend_budget.snapshot(marked_file(bpath), args.account, args.envelope)
            if report["blocked"] or report["cap_fen"] != args.cap_fen:
                parser.error("budget unavailable")
            budget = ApprovedSingleTaskBudget(path=bpath, account=args.account, envelope=args.envelope,
                task_id=args.task, revision_id=args.revision, snapshot_sha256=args.snapshot_sha256,
                model=args.model, cap_fen=args.cap_fen, max_tokens=args.max_tokens,
                api_key=getpass.getpass("Dedicated provider key (not saved): "),
                receipt_dir=local_dir(root, "trial-receipts"),
                approved=args.approve_one_call, provider_cap_confirmed=args.confirm_provider_cap)
            result = run_trial(cfg, queue, budget, local_dir(root, "trial-export"))
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if args.action == "prepare" or (result["export"] or {}).get("count") == 1 else 1


if __name__ == "__main__":
    raise SystemExit(main())
