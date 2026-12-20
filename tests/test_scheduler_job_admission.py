"""Job admission against a real SQLite state, with a runner boundary fixture."""
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from ttauto.scheduler import runtime as rt
from ttauto.scheduler.daemon import SchedulerDaemon
from test_scheduler_lock_atomicity import QueueFixture, State


class SchedulerJobAdmissionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / 'state.db'
        self.qa, self.qb = QueueFixture(path), QueueFixture(path)
        self.addCleanup(self.qa.pool.close)
        self.addCleanup(self.qb.pool.close)
        self.qa.conn.executescript(rt.STATE_TABLE_SQL)
        self.a = State(self.qa, '2026-12-17T18:00:00+08:00')
        self.b = State(self.qb, '2026-12-17T18:00:01+08:00')
        self.a.acquire('a')
        self.a.record_run = Mock()
        cfg = SimpleNamespace(app=SimpleNamespace(timezone='Asia/Shanghai'), scheduler=SimpleNamespace(
            max_run_retries=2, backoff_base_seconds=0, job_timeout_seconds=1, collect_on_daily=False))
        self.runner = SimpleNamespace(sched=self.a, worker_id='a', collector_service=object(),
                                      run_once=Mock(), _collect=Mock(return_value=None))
        self.runner.run_once.side_effect = self.run_once
        self.daemon = SchedulerDaemon(cfg, self.runner)

    def run_once(self, *, use_lock=True, **kwargs):
        # Model the actual DailyRunner's default acquisition and finally release.
        if use_lock:
            self.a.acquire('a')
            self.a.release('a')
        return SimpleNamespace(run_id='fixture', aborted=False, model_calls=0)

    def test_daily_preserves_daemon_owner_lock(self):
        self.daemon._daily_tick()
        self.runner.run_once.assert_called_once_with(mode='dry_run', collect=False, trigger='daily', use_lock=False)
        self.assertEqual(self.b.get(rt.K_OWNER), 'a')
        self.assertEqual(self.b.get(rt.K_STATUS), rt.RUNNING)
        self.assertFalse(self.b.acquire('b').ok)

    def test_replaced_owner_blocks_daily_before_heartbeat(self):
        self.b.acquire('b', force=True)
        before = self.b.get_all()
        self.daemon._daily_tick()
        self.runner.run_once.assert_not_called()
        self.a.record_run.assert_not_called()
        self.assertTrue(self.daemon._stop_event.is_set())
        self.assertEqual(self.b.get_all(), before)

    def test_replaced_owner_blocks_collect(self):
        self.b.acquire('b', force=True)
        self.daemon._collect_tick()
        self.runner._collect.assert_not_called()
        self.assertTrue(self.daemon._stop_event.is_set())

    def test_persisted_stop_blocks_daily(self):
        self.b.request_stop(expected_owner='a')
        self.daemon._daily_tick()
        self.runner.run_once.assert_not_called()
        self.a.record_run.assert_not_called()
        self.assertEqual(self.b.get(rt.K_STOP_REQUESTED), '1')

    def test_retry_rechecks_owner_in_worker(self):
        def fail(**kwargs):
            self.b.acquire('b', force=True)
            raise OSError('fixture')
        self.runner.run_once.side_effect = fail
        self.daemon._daily_tick()
        self.assertEqual(self.runner.run_once.call_count, 1)
        self.a.record_run.assert_not_called()
        self.assertEqual(self.b.get(rt.K_OWNER), 'b')

    def test_read_error_denies_execution_and_latches_stop(self):
        with patch.object(self.a, 'get_all', side_effect=OSError('fixture')):
            self.daemon._daily_tick()
        self.runner.run_once.assert_not_called()
        self.a.record_run.assert_not_called()
        self.assertTrue(self.daemon._stop_event.is_set())
        self.daemon._collect_tick()
        self.runner._collect.assert_not_called()

    def test_missing_stop_flag_denies_execution(self):
        self.a.set(rt.K_STOP_REQUESTED, '')
        self.daemon._collect_tick()
        self.runner._collect.assert_not_called()
        self.assertTrue(self.daemon._stop_event.is_set())

    def test_authorized_collect_runs(self):
        self.daemon._collect_tick()
        self.runner._collect.assert_called_once_with()
        self.assertEqual(self.b.get(rt.K_OWNER), 'a')

    def test_heartbeat_error_latches_stop(self):
        with patch.object(self.a, 'heartbeat', side_effect=OSError('fixture')):
            self.daemon._heartbeat_tick()
        self.assertTrue(self.daemon._stop_event.is_set())
        self.daemon._daily_tick()
        self.runner.run_once.assert_not_called()


if __name__ == '__main__':
    unittest.main()
