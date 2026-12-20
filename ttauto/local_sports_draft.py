"""Review a supplied AI micro-post against one isolated collection, without a provider."""
import argparse
import json
import os
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path

from content_quality import seal_key
from content_quality.release_gate import ReleaseGate
from . import db_guard
from .config import load_config
from .drafts import export_ready_drafts
from .pipeline import ContentPipeline
from .queue import TaskQueue
from .scheduler.runner import build_review_orchestrator
from .single_sports_collect import RSS_DETAIL, RSS_SOURCE, SOURCE, select_source
from . import timeutil
from .writer.approved_client import marked_file
from .writer.model_client import BaseModelClient, ChatResult, ModelSpec
from .writer.service import ContentGenerationService


class LocalDraft(BaseModelClient):
    """Supply only draft text. Facts, approvals and metadata come from the pipeline."""
    name = "local_draft"
    spec = ModelSpec(base_url="", model="AI-draft", api_key="",
                     provider="local_import", source="local_draft")

    def __init__(self, draft):
        if (not isinstance(draft, dict) or set(draft) != {"opening", "body", "tags"}
                or not isinstance(draft["tags"], list)
                or not all(isinstance(s, str) and s.strip()
                           for s in (draft["opening"], draft["body"], *draft["tags"]))):
            raise ValueError("expected opening, body and a list of tags")
        self.text = json.dumps(draft, ensure_ascii=False)

    def chat(self, system, user, *, json_mode=False):
        return ChatResult(ok=True, text=self.text, model=self.spec.model, latency_ms=0,
                          usage={"local_import": True}, finish_reason="stop")


def review_copy(cfg, root, task_id, draft, work):
    client = LocalDraft(draft)
    report = json.loads((root / "collection-report.json").read_text(encoding="utf-8"))
    if (report.get("candidate_count") != 1 or report.get("reason") != "TOPIC_PASS"
            or report.get("task_id") != task_id or cfg.quality.network_verification
            or cfg.media.download_enabled):
        raise ValueError("offline settings and matching single candidate required")
    source = marked_file(root / "tasks.db")
    work.mkdir(mode=0o700)
    dest = work / "tasks.db"
    with closing(db_guard.open_readonly(source)) as src, closing(sqlite3.connect(dest)) as db:
        src.backup(db)
    db_guard.mark_as_test(dest)
    cfg.quality.audit_dir = str(work / "audit")
    cfg.database.path = str(dest)
    with TaskQueue(dest, timezone=cfg.app.timezone).init_db() as queue:
        task = queue.get_task(task_id)
        if (not task or task.status != "COLLECTED" or task.source_url != report["source_url"]
                or task.source not in (SOURCE, RSS_SOURCE)):
            raise ValueError("isolated sports candidate required")
        select_source(cfg, task.source)
        if task.source == RSS_SOURCE:
            if not RSS_DETAIL.fullmatch(task.source_url):
                raise ValueError("unexpected sports article")
        elif not task.source_url.startswith("https://sports.cctv.com/"):
            raise ValueError("unexpected sports article")
        # The selection report describes collection time, not this review.
        instant = timeutil.now(cfg.app.timezone)
        try:
            age = instant - datetime.fromisoformat(task.payload["news"]["published_at"])
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError("missing or invalid sports publication time") from exc
        if not timedelta(0) <= age <= timedelta(hours=24):
            raise ValueError("sports source outside 24-hour window")
        review = build_review_orchestrator(cfg, cfg.app.timezone)
        pipeline = ContentPipeline(cfg, queue, ContentGenerationService(client), review=review,
                                   now=instant.isoformat(timespec="seconds"))
        outcome = pipeline.run_for_task(task_id, "micro_post", eligible_only=True)
        result = dict(outcome=outcome.to_dict(), export=None, model_requests=0,
                      real_publish_executed=False, source="local_draft")
        if outcome.ok:
            seal_key.load(force=True)
            gate = ReleaseGate(review.recorder, task_queue=queue, timezone=cfg.app.timezone,
                               require_media_types=cfg.media.require_media_for,
                               publish_daily_cap=cfg.limits.publish_daily_cap)
            result["export"] = export_ready_drafts(
                queue, work / "export", content_types=["micro_post"], task_id=task_id,
                limit=1, gate=gate)
        with (work / "result.json").open("x", encoding="utf-8") as stream:
            json.dump(result, stream, ensure_ascii=False, indent=2)
        return result


def review_directory(root, task_id, revision):
    """Only retry a completed, unsuccessful local review of the same task."""
    if revision < 1:
        raise ValueError("revision must be positive")

    def directory(number):
        return root / ("local-review" if number == 1 else f"local-review-{number}")

    if revision > 1:
        previous = directory(revision - 1) / "result.json"
        if previous.resolve() != previous or not previous.is_file():
            raise ValueError("previous local review required")
        result = json.loads(previous.read_text(encoding="utf-8"))
        outcome = result["outcome"]
        if (result.get("source") != "local_draft" or outcome.get("task_id") != task_id
                or outcome.get("ok") is not False or result.get("export") is not None
                or outcome.get("final_status") == "READY"):
            raise ValueError("only unsuccessful local drafts can be revised")
    return directory(revision)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", type=Path, required=True)
    parser.add_argument("--task", required=True)
    parser.add_argument("--draft", type=Path, required=True)
    parser.add_argument("--revision", type=int, default=1,
                        help="Use the next number only after a failed draft review")
    args = parser.parse_args()
    root = args.workspace.absolute()
    if root.resolve() != root:
        parser.error("isolated directory required")
    # Run only as a separate CLI process. Never read host model or seal settings.
    for key in list(os.environ):
        if key.startswith("TTAUTO_"):
            del os.environ[key]
    work = review_directory(root, args.task, args.revision)
    os.environ["TTAUTO_SEAL_KEY_DIR"] = str(work / "seal")
    seal_key.reset_cache()
    cfg = load_config(Path(__file__).resolve().parents[1] / "config.yaml", use_env=False)
    result = review_copy(cfg, root, args.task,
                         json.loads(args.draft.read_text(encoding="utf-8-sig")), work)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if (result["export"] or {}).get("count") == 1 else 1


if __name__ == "__main__":
    raise SystemExit(main())
