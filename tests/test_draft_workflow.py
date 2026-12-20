"""Offline generation selection, trusted review and export regression."""
import io
from datetime import datetime
import tempfile
import unittest
from contextlib import redirect_stdout, redirect_stderr
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from content_quality.release_gate import ReleaseGate
from ttauto import cli, db_guard
from ttauto.config import load_config
from ttauto.drafts import export_ready_drafts
from ttauto.pipeline import ContentPipeline
from ttauto.queue import TaskQueue
from ttauto.reports import render_daily_report
from ttauto.scheduler.runner import DailyRunner
import test_task_review_binding as binding


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        path = self.root / "tasks.db"
        db_guard.mark_as_test(path)
        self.queue = TaskQueue(path).init_db()
        self.addCleanup(self.queue.close)
        self.cfg = load_config(Path(__file__).resolve().parents[1] / "config.yaml", use_env=False)
        self.cfg.database.path = str(path)
        self.cfg.media.dir = str(self.root / "media")
        self.cfg.quality.audit_dir = str(self.root / "audit")
        self.gen = Mock()
        self.pipeline = ContentPipeline(self.cfg, self.queue, self.gen)

    def task(self, tid, title, **kwargs):
        return self.queue.create_task(task_id=tid, title=title, task_type="news",
                                      dedup_key=tid, **kwargs)[0]

    def test_skip_before_attempt_and_fill_first_slot(self):
        self.task("t1", "基金定投和股票推荐策略", payload={"content": {"tags": ["体育"]}})
        for n in range(101):
            self.task(f"unknown-{n}", "未知条目")
        self.task("t3", "欧冠决赛比分与进球回放")
        with patch.object(self.pipeline, "run_for_task") as run:
            run.return_value = SimpleNamespace(ok=False, final_status="", to_dict=lambda: {})
            report = self.pipeline.run_batch(content_types=["micro_post"], eligible_only=True)
            run.assert_called_once_with("t3", "micro_post", eligible_only=True)
            self.assertEqual(sum(report["qualification_skipped"].values()), 102)

    def test_archived_sports_to_queue_and_expiry(self):
        import hashlib
        import json
        from ttauto.collector.http import HttpResult
        from ttauto.collector.news import NewsCollectorService, enqueue_news_result
        from ttauto.queue import topic_review
        root = Path(__file__).parent / "fixtures/cctv_snapshots"
        manifest = json.loads((root / "MANIFEST.json").read_text(encoding="utf-8"))
        routes = {}
        for item in manifest["files"]:
            if item["source"] == "cctv_sports":
                data = (root / item["fixture"]).read_bytes()
                self.assertEqual(hashlib.sha256(data).hexdigest(), item["fixture_sha256"])
                routes[item["url"]] = data

        class Offline:
            def get(self, url, *, allow_redirects=True):
                if allow_redirects:
                    raise AssertionError("unexpected redirect policy")
                return HttpResult(url=url, status=200, content_type="text/html",
                                  body=routes[url], elapsed_seconds=0.01, final_url="")

        source = next(src for src in self.cfg.news.sources if src.name == "cctv_sports")
        service = NewsCollectorService(http=Offline(), min_content_length=120, sleeper=lambda _: None)
        batch = service.collect([source], limit=2)
        self.assertEqual(enqueue_news_result(self.queue, batch)["enqueued"], 2)
        for task in self.queue.list_tasks():
            def check(stamp):
                return topic_review.review_task(task, config=self.cfg, now=stamp)
            self.assertTrue(check("2026-11-22T05:00:00+08:00")["passed"])
            expired = check("2026-12-18T08:00:00+08:00")
            self.assertFalse(expired["passed"])
            self.assertIn("TOPIC_STALE", expired["finding_codes"])
        with patch.object(topic_review, "_review_clock", return_value=datetime.fromisoformat(
                "2026-12-18T08:00:00+08:00")):
            report = self.pipeline.run_batch(content_types=["micro_post"], eligible_only=True)
        self.assertEqual(report["qualification_skipped"], {"TOPIC_FRESHNESS_UNCONFIRMED": 2})
        self.gen.generate.assert_not_called()

    def test_export_cli_returns_reasons_for_rejected_ready(self):
        f = self.prepared(False)
        self.cfg.database.path = str(f.q.db_path)
        self.cfg.quality.audit_dir = str(f.rec.root)
        args = cli.build_parser().parse_args(["export", "--out", str(self.root), "--json"])
        with patch.object(cli, "load_config", return_value=self.cfg), redirect_stdout(io.StringIO()) as out:
            self.assertEqual(cli.cmd_export(args), cli.EXIT_ERROR)
        self.assertIn("task_revision_bound", out.getvalue())

    def test_documented_video_scope_does_not_enable_any_channel(self):
        from ttauto.publisher.channels import check_channels
        report = check_channels(self.cfg, queue=self.queue, project_dir=self.root)
        self.assertIn("不支持微头条", report.by_type("micro_post").api_available)
        self.assertIn("小视频发布文档", report.by_type("video").api_available)
        self.assertFalse(any(c.can_publish_now for c in report.channels))

    def test_publish_mode_refuses_restricted_before_model(self):
        self.task("x", "中央政治局召开会议")
        self.cfg.app.mode = "publish"
        result = self.pipeline.run_for_task("x", "micro_post")
        self.assertEqual(result.stage, "topic_qualification")
        self.gen.generate.assert_not_called()
        self.assertEqual(self.queue.get_task("x").status, "COLLECTED")

    def test_cli_generation_uses_real_review_orchestrator(self):
        args = cli.build_parser().parse_args(["generate", "--type", "micro_post", "--eligible-only"])
        client = SimpleNamespace(spec=SimpleNamespace(safe={}))
        real = ContentPipeline.run_batch
        seen = []
        def inspect(pipeline, **kwargs):
            seen.append(pipeline.review.recorder.root)
            self.assertTrue(kwargs["eligible_only"])
            return real(pipeline, **kwargs)
        with patch.object(cli, "load_config", return_value=self.cfg), \
             patch.object(cli, "setup_logging"), \
             patch.object(cli, "_build_queue", return_value=self.queue), \
             patch("ttauto.writer.model_client.build_model_client", return_value=client), \
             patch("ttauto.media.ark_image_generator.build_illustrator", return_value=None), \
             patch.object(ContentPipeline, "run_batch", inspect), \
             patch("ttauto.reports.save_pipeline_run", return_value={"markdown": "fixture"}), \
             redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            self.assertEqual(cli.cmd_generate(args), cli.EXIT_ERROR)
            self.assertEqual(seen, [self.root / "audit"])

    def test_runner_does_not_consume_budget_for_ineligible_topics(self):
        self.task("x", "基金定投和股票推荐策略")
        with patch("ttauto.media.ark_image_generator.build_illustrator", return_value=None), \
             patch("ttauto.reports.generator.REPORTS_DIR", self.root / "reports"):
            runner = DailyRunner(self.cfg, self.queue, self.gen)
            report = runner.run_once(content_types=["micro_post"], max_calls=1, eligible_only=True)
        self.assertFalse(report.aborted, report.abort_reason)
        self.assertEqual(report.skipped["TOPIC_QUAL_FINANCE"], 1)
        self.assertEqual(report.model_calls, 0)
        self.gen.generate.assert_not_called()
        self.assertFalse(report.real_publish_executed)

    def test_daily_report_does_not_claim_success_from_absent_data(self):
        text = render_daily_report({"run_id": "run-X", "aborted": True, "abort_reason": "stop"})
        self.assertIn("run-X", text)
        self.assertIn("stop", text)
        self.assertNotIn("配额已满足", text)

    def prepared(self, bind=True):
        fixture = binding.TaskReviewBindingTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.ready(bind=bind)
        return fixture

    def test_unbound_ready_is_skipped(self):
        f = self.prepared(False)
        result = export_ready_drafts(f.q, self.root, gate=f.gate)
        self.assertEqual(result["count"], 0)
        self.assertIn("task_revision_bound", result["skipped"][0]["reason"])
        self.assertEqual(f.q.get_task(f.tid).status, "READY")
        self.assertEqual(list(Path(result["out_dir"]).iterdir()), [Path(result["index"])])

    def test_zero_cap_cannot_be_overridden(self):
        f = self.prepared()
        gate = ReleaseGate(f.rec, task_queue=f.q, publish_daily_cap=0)
        for remaining in [None, 10]:
            self.assertIn("publish_cap_available", gate.check_by_task_id(
                f.tid, publish_cap_remaining=remaining).failed_check_names())

    def test_recheck_before_export_and_keep_batches_separate(self):
        f = self.prepared()
        with patch.object(f.gate, "_final_evidence_review", return_value=[]), \
             patch("content_quality.topic_qualification.gate_checks_for_task", return_value=[]), \
             patch("content_quality.algorithm_boundary.gate_checks_for_publish", return_value=[]):
            result = export_ready_drafts(f.q, self.root, gate=f.gate)
            self.assertEqual(result["count"], 1, result)
            self.assertIn(f.content["body"], Path(result["items"][0]["path"]).read_text(encoding="utf-8"))
            self.assertFalse(result["real_publish_executed"])
            f.q.conn.execute("UPDATE tasks SET title='changed'")
            result2 = export_ready_drafts(f.q, self.root, gate=f.gate)
            self.assertEqual(result2["count"], 0)
            self.assertNotEqual(result2["out_dir"], result["out_dir"])

    def test_change_after_gate_prevents_export(self):
        f = self.prepared()
        passed = f.check()
        self.assertTrue(passed.ok)
        def change(_):
            f.q.conn.execute("UPDATE tasks SET title='changed'")
            return passed
        with patch.object(f.gate, "check_by_task_id", side_effect=change):
            result = export_ready_drafts(f.q, self.root, gate=f.gate)
            self.assertEqual(result["count"], 0)
            self.assertEqual(result["skipped"][0]["reason"], "TASK_CHANGED")
