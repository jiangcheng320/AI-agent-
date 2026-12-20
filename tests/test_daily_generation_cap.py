"""Daily all-format capacity must be enforced before a model call."""
import unittest
from contextlib import redirect_stdout, redirect_stderr
import io
from ttauto import cli
from unittest.mock import patch

import test_sports_replay
from ttauto.scheduler.quota import DailyQuota
from ttauto.pipeline import PipelineOutcome
from ttauto.scheduler.runner import DailyRunner
from ttauto.writer.model_client import MockModelClient
from ttauto.writer.service import ContentGenerationService


class DailyGenerationCapTests(unittest.TestCase):
    def setUp(self):
        self.f = test_sports_replay.SportsReplayTests()
        self.addCleanup(self.f.doCleanups)
        self.f.setUp()
        self.f.cfg.limits.daily_target = 1
        self.client = MockModelClient([test_sports_replay.SAMPLE])
        self.runner = DailyRunner(self.f.cfg, self.f.q, ContentGenerationService(self.client),
                                  media_registry=self.f.registry, media_service=self.f.media)
        self.runner.pipeline.now = self.f.clock.isoformat()

    def record(self, kind="article", ok=True, day="2026-11-22"):
        self.f.q.create_task(task_type="hotspot", dedup_key="historical-produced-"+kind,
                             title="已生成的历史夹具", content_type=kind,
                             payload={"content": {"content_type": kind, "title":"旧稿", "body":"历史夹具"},
                                      "generation":{"ok":ok,"generated_at":day+"T01:00:00+08:00"}},
                             status="QUALITY_PASSED")

    def run_day(self):
        return self.runner.run_once(content_types=["micro_post"], collect=False,
                                    eligible_only=True, max_calls=10, max_tasks=10)

    def test_missing_generation_timestamp_does_not_open_an_extra_slot(self):
        self.f.q.create_task(task_type="hotspot", dedup_key="unknown-time",
                             title="缺时间的历史夹具", content_type="article",
                             payload={"generation": {"ok": True}}, status="QUALITY_PASSED")
        report = self.run_day()
        self.assertFalse(report.aborted, report.abort_reason)
        self.assertEqual(self.client.calls, [])

    def test_cross_format_cap_prevents_any_model_dispatch(self):
        self.record()
        report = self.run_day()
        self.assertFalse(report.aborted, report.abort_reason)
        self.assertEqual(self.client.calls, [])
        self.assertEqual(report.skipped["daily_generation_cap_reached"], 1)
        self.assertFalse(report.quota_satisfied)
        self.assertEqual(report.counters_after["generation_cap"], 1)
        self.assertEqual(report.counters_after["generation_admission_remaining"], 0)
        self.assertGreater(report.fulfillment["micro_post"]["generation_shortfall"], 0)

    def manual(self):
        args = cli.build_parser().parse_args(["generate", "--type", "micro_post",
                                              "--per-type", "9", "--eligible-only"])
        from ttauto.pipeline import ContentPipeline
        def historical_pipeline(*args, **kwargs):
            return ContentPipeline(*args, now=self.f.clock.isoformat(), **kwargs)
        with patch("ttauto.pipeline.ContentPipeline", side_effect=historical_pipeline), \
             patch.object(cli, "load_config", return_value=self.f.cfg), \
             patch.object(cli, "setup_logging"), \
             patch("ttauto.writer.model_client.build_model_client", return_value=self.client), \
             patch("ttauto.reports.save_pipeline_run", return_value={"markdown": "test"}), \
             redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            return cli.cmd_generate(args)

    def test_manual_cannot_take_scheduler_lock(self):
        self.assertTrue(self.runner.sched.acquire("scheduler").ok)
        self.assertEqual(self.manual(), cli.EXIT_ERROR)
        self.assertEqual(self.runner.sched.get("owner"), "scheduler")
        self.assertEqual(self.client.calls, [])

    def test_manual_observes_unknown_generation_and_releases_lock(self):
        self.record(ok=None)
        self.assertEqual(self.manual(), cli.EXIT_ERROR)
        self.assertEqual(self.client.calls, [])
        self.assertEqual(self.runner.sched.get("status"), "STOPPED")

    def test_manual_success_consumes_scheduled_capacity(self):
        self.assertEqual(self.manual(), cli.EXIT_OK)
        self.assertEqual(len(self.client.calls), 1)
        self.assertEqual(self.run_day().skipped["daily_generation_cap_reached"], 1)
        self.assertEqual(len(self.client.calls), 1)

    def test_manual_respects_format_deficit(self):
        self.f.cfg.limits.daily_target = 10
        self.f.cfg.limits.micro_post_target = 0
        self.assertEqual(self.manual(), cli.EXIT_ERROR)
        self.assertEqual(self.client.calls, [])

    def test_batch_rechecks_stop_and_counts_attempts(self):
        pipe = self.runner.pipeline
        fail = PipelineOutcome(task_id="test", content_type="micro_post", ok=False)
        with patch.object(pipe, "run_for_task", return_value=fail) as run:
            report = pipe.run_batch(content_types=["micro_post"] * 3,
                                    active=iter([True, False]).__next__, max_attempts=3)
            self.assertTrue(report["stopped"])
            self.assertEqual(run.call_count, 1)
            report = pipe.run_batch(content_types=["micro_post"] * 3,
                                    deficits={"micro_post": 1}, max_attempts=3)
            self.assertEqual(report["total"], 1)
            report = pipe.run_batch(content_types=["micro_post"] * 3, max_attempts=1)
            self.assertEqual(report["total"], 1)

    def test_zero_cap_rejects_even_with_positive_type_targets(self):
        self.f.cfg.limits.daily_target = 0
        report = self.run_day()
        self.assertFalse(report.aborted, report.abort_reason)
        self.assertEqual(self.client.calls, [])
        self.assertFalse(report.quota_satisfied)
        self.assertEqual(report.counters_after["generation_admission_remaining"], 0)

    def test_yesterday_does_not_consume_today_and_restart_preserves_cap(self):
        self.record(day="2026-11-21")
        first = self.run_day()
        self.assertFalse(first.aborted, first.abort_reason)
        self.assertEqual(len(self.client.calls), 1)
        self.assertEqual(first.counters_after["generation_admission_remaining"], 0)
        self.runner = DailyRunner(self.f.cfg, self.f.q, ContentGenerationService(self.client),
                                  media_registry=self.f.registry, media_service=self.f.media)
        self.runner.pipeline.now = self.f.clock.isoformat()
        second = self.run_day()
        self.assertFalse(second.aborted, second.abort_reason)
        self.assertEqual(len(self.client.calls), 1)
        self.assertEqual(second.skipped["daily_generation_cap_reached"], 1)

    def test_unknown_generation_occupies_capacity(self):
        self.record(ok=None)
        report = self.run_day()
        self.assertEqual(report.counters_after["generation_unverified"], 1)
        self.assertEqual(self.client.calls, [])
        self.assertEqual(report.counters_after["generation_admission_remaining"], 0)

    def test_total_above_type_sum_does_not_expand(self):
        q = DailyQuota(article=1, micro_post=1, video=0, daily_target=10)
        self.assertEqual(q.generation_cap, 2)
        q = DailyQuota.from_config(self.f.cfg)
        self.assertEqual(q.total, 17)
        self.assertEqual(q.generation_cap, 1)


    def test_one_run_does_not_overdispatch_after_failed_attempt(self):
        self.f.q.create_task(task_type="hotspot", dedup_key="other-candidate",
                             title="另一个候选夹具")
        # Only the generation boundary is substituted; claim/lease and admission
        # use the actual SQLite queue and locked runner.
        result = PipelineOutcome(task_id=self.f.task.task_id, content_type="micro_post",
                                 ok=False, stage="generation", reason="fixture failure")
        with patch.object(self.runner.pipeline, "review_topic", return_value={"passed":True}), \
                patch.object(self.runner.pipeline, "run_for_task", return_value=result) as dispatch:
            report = self.runner.run_once(content_types=["micro_post"], collect=False,
                                          max_calls=10, max_tasks=10)
        self.assertFalse(report.aborted, report.abort_reason)
        dispatch.assert_called_once()
        self.assertEqual(report.model_calls, 1)
        self.assertEqual(report.skipped["daily_generation_cap_reached"], 1)
        self.assertEqual(report.counters_after["generation_admission_remaining"], 1)
