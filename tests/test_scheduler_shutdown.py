"""Shutdown orchestration using actual threads and isolated SQLite; no live scheduler."""
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from ttauto.scheduler.daemon import SchedulerDaemon
from ttauto.sqliteconn import ThreadLocalSQLite


class StateFixture:
    def __init__(self, pool):
        self.pool = pool
        self.pool.conn.execute('CREATE TABLE state (key TEXT PRIMARY KEY, value TEXT)')
        self.releases = []

    def set(self, key, value):
        self.pool.conn.execute('INSERT OR REPLACE INTO state VALUES (?, ?)', (key, value))

    def get(self, key):
        row = self.pool.conn.execute('SELECT value FROM state WHERE key=?', (key,)).fetchone()
        return row[0] if row else None

    def acquire(self, owner, *, force=False):
        self.set('owner', owner)
        self.set('stop', '0')
        return SimpleNamespace(ok=True)

    def clear_stop(self):
        self.set('stop', '0')

    def heartbeat(self, owner):
        return self.get('owner') == owner

    def stop_requested(self):
        return self.get('stop') == '1'

    def release(self, owner):
        self.releases.append(owner)
        cur = self.pool.conn.execute('DELETE FROM state WHERE key=? AND value=?', ('owner', owner))
        return cur.rowcount == 1


class SchedulerShutdownTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / 'state.db'
        self.pool = ThreadLocalSQLite(lambda: sqlite3.connect(path, isolation_level=None, timeout=2))
        self.addCleanup(self.pool.close)
        self.state = StateFixture(self.pool)
        config = SimpleNamespace(app=SimpleNamespace(timezone='Asia/Shanghai'), scheduler=SimpleNamespace(
            max_run_retries=2, backoff_base_seconds=0, job_timeout_seconds=0))
        runner = SimpleNamespace(sched=self.state, worker_id='owner')
        self.daemon = SchedulerDaemon(config, runner)
        p = patch.object(self.daemon, 'describe_plan', return_value=dict(timezone='Asia/Shanghai',
            daily_time='07:30', collect_enabled=False, collect_interval_minutes=30, max_model_calls_per_run=0))
        p.start()
        self.addCleanup(p.stop)

    def test_waits_for_worker_and_keeps_owner_until_drain(self):
        started, release_work, draining = threading.Event(), threading.Event(), threading.Event()
        errors, codes, waits = [], [], []
        daemon, state, pool = self.daemon, self.state, self.pool
        class Scheduler:
            running = False
            def get_job(self, name):
                return None
            def start(self):
                self.running = True
                def worker():
                    try:
                        pool.conn.execute('SELECT 1')
                        started.set()
                        if not release_work.wait(5):
                            raise RuntimeError('fixture timeout')
                    except BaseException as exc:
                        errors.append(exc)
                self.worker = threading.Thread(target=worker)
                self.worker.start()
                if not started.wait(5):
                    raise RuntimeError('fixture startup timeout')
                state.set('stop', '1')
                daemon._heartbeat_tick()
            def shutdown(self, *, wait):
                waits.append(wait)
                draining.set()
                self.running = False
                if wait:
                    self.worker.join(5)
                    if self.worker.is_alive():
                        raise RuntimeError('fixture drain timeout')
        sched = Scheduler()
        def build(*, blocking):
            daemon._blocking_scheduler = sched
            return sched
        def serve():
            try:
                codes.append(daemon.serve())
            except BaseException as exc:
                errors.append(exc)
        with patch.object(daemon, 'build', side_effect=build):
            control = threading.Thread(target=serve)
            control.start()
            try:
                self.assertTrue(draining.wait(5))
                self.assertEqual(state.get('owner'), 'owner')
                self.assertTrue(control.is_alive())
            finally:
                release_work.set()
                control.join(5)
                if hasattr(sched, 'worker'):
                    sched.worker.join(5)
        self.assertFalse(control.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(codes, [0])
        self.assertEqual(waits, [True])
        self.assertIsNone(state.get('owner'))
        self.assertEqual(self.pool.thread_count, 1)

    def test_build_failure_releases_unstarted_owner(self):
        with patch.object(self.daemon, 'build', side_effect=RuntimeError('fixture build failure')):
            self.assertEqual(self.daemon.serve(), 2)
        self.assertIsNone(self.state.get('owner'))
        self.assertEqual(self.state.releases, ['owner'])

    def test_failed_shutdown_keeps_owner_and_nonzero_exit(self):
        daemon = self.daemon
        class Scheduler:
            running = True
            def get_job(self, name): return None
            def start(self): daemon._shutdown('fixture stop')
            def shutdown(self, *, wait): raise RuntimeError('fixture shutdown failure')
        sched = Scheduler()
        def build(*, blocking):
            daemon._blocking_scheduler = sched
            return sched
        with patch.object(daemon, 'build', side_effect=build):
            self.assertEqual(daemon.serve(), 2)
        self.assertEqual(self.state.get('owner'), 'owner')
        self.assertEqual(self.state.releases, [])

    def test_retry_does_not_repeat_after_stop(self):
        calls = []
        def fail():
            calls.append(1)
            self.daemon._shutdown('fixture stop')
            raise ValueError('fixture failure')
        with self.assertRaises(Exception):
            self.daemon._retry(fail, 'fixture')
        self.assertEqual(calls, [1])

    def test_stop_flag_prevents_new_ticks(self):
        self.daemon._shutdown('fixture stop')
        with patch.object(self.daemon, '_retry') as retry:
            self.daemon._daily_tick()
            self.daemon._collect_tick()
        retry.assert_not_called()

    def test_owner_taken_over_is_not_released(self):
        daemon, state = self.daemon, self.state
        class Scheduler:
            running = True
            def get_job(self, name): return None
            def start(self):
                state.set('owner', 'other')
                daemon._heartbeat_tick()
            def shutdown(self, *, wait): self.running = False
        sched = Scheduler()
        def build(*, blocking):
            daemon._blocking_scheduler = sched
            return sched
        with patch.object(daemon, 'build', side_effect=build):
            self.assertEqual(daemon.serve(), 2)
        self.assertEqual(state.get('owner'), 'other')


if __name__ == '__main__':
    unittest.main()
