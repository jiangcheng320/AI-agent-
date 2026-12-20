"""Generate one COLLECTED/SELECTED task via official ContentPipeline.run_for_task.

Orchestration glue only: no illustrator (images go through illustrate-promote),
no cq orchestrator (same as official `python main.py generate`).
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

if __name__ == "__main__":
    from activation import require_live_hooks_path

    require_live_hooks_path(__file__)

REPO = Path("/workspace/daily_run/repo_632cd35")
os.chdir(REPO)
sys.path.insert(0, str(REPO))

from ttauto.config import load_config  # noqa: E402
from ttauto.cli import _build_queue, _build_media_service, _assert_queue_write_allowed  # noqa: E402
from ttauto.logging_setup import setup_logging  # noqa: E402
from ttauto.pipeline import ContentPipeline  # noqa: E402
from ttauto.writer.model_client import ModelNotConfigured, build_model_client  # noqa: E402
from ttauto.writer.service import ContentGenerationService  # noqa: E402


def main() -> int:
    if len(sys.argv) < 2:
        print("usage: run_generate_one.py TASK_ID [content_type]", file=sys.stderr)
        return 2
    task_id = sys.argv[1]
    content_type = sys.argv[2] if len(sys.argv) > 2 else "article"
    cfg_path = os.environ.get("TTAUTO_CONFIG", str(REPO / "config.yaml"))
    config = load_config(cfg_path)
    if not config.is_dry_run:
        print("拒绝执行：当前不是 dry_run", file=sys.stderr)
        return 1
    _assert_queue_write_allowed(config)
    setup_logging(config.app.log_level, force=True)

    key = os.environ.get("TTAUTO_LLM_API_KEY") or ""
    print("KEY_LEN", len(key))
    print("KEY_PRINTABLE", bool(key) and key.isascii() and all(0x21 <= ord(c) <= 0x7E for c in key))
    if not key:
        print("ModelNotConfigured", file=sys.stderr)
        return 1

    try:
        client = build_model_client(config)
    except ModelNotConfigured as exc:
        print(f"ModelNotConfigured: {exc}", file=sys.stderr)
        return 1
    print("模型：" + json.dumps(client.spec.safe, ensure_ascii=False))

    queue = _build_queue(config)
    queue.init_db()
    recover = queue.recover_interrupted()
    registry, media_service = _build_media_service(config)
    generator = ContentGenerationService(
        client, timezone=config.app.timezone, prompt_version=config.llm.prompt_version
    )
    pipeline = ContentPipeline(
        config, queue, generator, media_service, illustrator=None, review=None
    )
    outcome = pipeline.run_for_task(task_id, content_type)
    report = {
        "task_id": task_id,
        "content_type": content_type,
        "mode": config.app.mode,
        "recover": recover,
        "outcome": outcome.to_dict() if hasattr(outcome, "to_dict") else dict(outcome.__dict__),
    }
    task = queue.get_task(task_id)
    if task is not None:
        report["task_status"] = task.status
        report["task_title"] = task.title
        report["last_error"] = task.last_error
    queue.close()
    registry.close()
    dest = Path(os.environ.get("TTAUTO_GENERATE_REPORT", "/workspace/daily_run/logs/generate_one.json"))
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))
    ok = bool((report.get("outcome") or {}).get("ok")) or report.get("task_status") == "QUALITY_PASSED"
    # run_for_task returns ok=false when waiting for media (QUALITY_PASSED) — that is expected
    if report.get("task_status") == "QUALITY_PASSED":
        return 0
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
