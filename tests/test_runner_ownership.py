"""Runner checkpoint tests; real SQLite ownership state, business boundaries mocked."""
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from ttauto.scheduler import runtime as rt
from ttauto.scheduler.runner import DailyRunner
from test_scheduler_lock_atomicity import QueueFixture, State


class RunnerOwnershipTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.report_dir = Path(tmp.name) / 'reports'
        p = patch('ttauto.reports.generator.REPORTS_DIR', self.report_dir)
        p.start()
        self.addCleanup(p.stop)
        self.qa = QueueFixture(Path(tmp.name) / 'state.db')
        self.qb = QueueFixture(Path(tmp.name) / 'state.db')
        self.addCleanup(self.qa.pool.close)
        self.addCleanup(self.qb.pool.close)
        self.qa.conn.executescript(rt.STATE_TABLE_SQL)
        self.a = State(self.qa, '2026-12-17T18:00:00+08:00')
        self.b = State(self.qb, '2026-12-17T18:00:01+08:00')
        self.a.acquire('a')
        self.runner = object.__new__(DailyRunner)
        r = self.runner
        r.timezone = 'Asia/Shanghai'
        r.config = SimpleNamespace(
            limits=SimpleNamespace(article_target=2, micro_post_target=0, video_target=0, daily_target=2),
            scheduler=SimpleNamespace(max_model_calls_per_run=3,
            max_tasks_per_run=3, lock_stale_seconds=180, job_timeout_seconds=10))
        r.worker_id = 'a'
        r.sched = self.a
        r.review_orchestrator = None
        r.media_registry = None
        r.publish_daily_cap = 10
        r.publish_channel = Mock(return_value='BLOCKED')
        r.queue = Mock()
        r.queue.recover_interrupted.return_value = {}
        r.queue.list_claimable.return_value = [SimpleNamespace(task_id='t1', title='fixture', payload={})]
        r.queue.claim_for_processing.return_value = True
        r.pipeline = Mock()
        r.pipeline.review_topic.return_value = {'passed': True}
        r.pipeline.run_for_task.return_value.to_dict.return_value = {'generation_ok': True}
        r._collect = Mock(return_value={})
        r._snapshot = Mock()
        r._finalize = Mock(side_effect=lambda report, **kwargs: report)
        counters = SimpleNamespace(quota_satisfied=False, generation_admission_remaining=2, deficit=lambda t: 2, to_dict=lambda: {})
        p = patch('ttauto.scheduler.runner.compute_daily_counters', return_value=counters)
        p.start()
        self.addCleanup(p.stop)

    def run_once(self, **kwargs):
        return self.runner.run_once(use_lock=False, content_types=['article'], **kwargs)

    def takeover(self):
        self.b.acquire('b', force=True)

    def assert_aborted(self, report):
        self.assertTrue(report.aborted)
        self.assertTrue(report.abort_reason)
        self.runner._finalize.assert_not_called()
        self.assertEqual(len(list(self.report_dir.glob('interruption-audit/event-*/event.json'))), 1)

    def test_borrowed_lock_missing_blocks_recovery(self):
        self.takeover()
        self.assert_aborted(self.run_once())
        self.runner.queue.recover_interrupted.assert_not_called()

    def test_stop_after_recovery_blocks_collection(self):
        self.runner.queue.recover_interrupted.side_effect = lambda: self.b.request_stop(expected_owner='a')
        self.assert_aborted(self.run_once(collect=True))
        self.runner._collect.assert_not_called()

    def test_takeover_after_review_blocks_claim(self):
        def review(*args):
            self.takeover()
            return {'passed': True}
        self.runner.pipeline.review_topic.side_effect = review
        self.assert_aborted(self.run_once())
        self.runner.queue.claim_for_processing.assert_not_called()

    def test_takeover_after_claim_blocks_pipeline_and_releases_claim(self):
        def claim(*args, **kwargs):
            self.takeover()
            return True
        self.runner.queue.claim_for_processing.side_effect = claim
        report = self.run_once()
        self.assert_aborted(report)
        self.assertEqual(report.model_calls, 0)
        self.runner.pipeline.run_for_task.assert_not_called()
        self.runner.queue.release_processing_claim.assert_called_once_with('t1', worker_id='a')

    def test_takeover_during_pipeline_preserves_attempt_count_and_result(self):
        outcome = self.runner.pipeline.run_for_task.return_value
        def generate(*args):
            self.takeover()
            return outcome
        self.runner.pipeline.run_for_task.side_effect = generate
        report = self.run_once()
        self.assert_aborted(report)
        self.assertEqual(report.model_calls, 1)
        self.assertEqual(len(report.outcomes), 1)
        self.runner._snapshot.assert_not_called()

    def test_state_read_error_blocks_work(self):
        with patch.object(self.a, 'get_all', side_effect=OSError('fixture')):
            self.assert_aborted(self.run_once())
        self.runner.queue.recover_interrupted.assert_not_called()

    def test_failed_acquire_does_not_write_other_owner_run_record(self):
        self.takeover()
        report = self.runner.run_once(content_types=['article'])
        self.assert_aborted(report)
        self.runner.queue.recover_interrupted.assert_not_called()

    def test_valid_borrowed_owner_keeps_lock(self):
        report = self.run_once()
        self.assertFalse(report.aborted)
        self.runner.pipeline.run_for_task.assert_called_once()
        self.assertEqual(self.b.get(rt.K_OWNER), 'a')


if __name__ == '__main__':
    unittest.main()
