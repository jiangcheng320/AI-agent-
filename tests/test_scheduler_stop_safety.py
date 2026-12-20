"""Exercise stop-command boundaries with independent real SQLite connections."""
import argparse
import sqlite3
import tempfile
import unittest
from contextlib import contextmanager, redirect_stdout, redirect_stderr
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from ttauto import cli
from ttauto.scheduler import runtime as rt
from ttauto.sqliteconn import ThreadLocalSQLite


class Queue:
    def __init__(self, path):
        self.db_path = path
        self.pool = ThreadLocalSQLite(self.open)

    def open(self):
        db = sqlite3.connect(self.db_path, isolation_level=None, timeout=2)
        db.row_factory = sqlite3.Row
        return db

    @property
    def conn(self):
        return self.pool.conn

    def init_db(self):
        return self

    def close(self):
        self.pool.close()

    @contextmanager
    def _tx(self):
        db = self.conn
        db.execute('BEGIN IMMEDIATE')
        try:
            yield db
            db.execute('COMMIT')
        except BaseException:
            if db.in_transaction:
                db.execute('ROLLBACK')
            raise


class State(rt.SchedulerState):
    def init_db(self):
        return self

    def _now(self):
        return '2026-12-17T18:00:00+08:00'


class StopSafetyTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / 'test.db'
        self.qa, self.qb = Queue(path), Queue(path)
        self.addCleanup(self.qa.close)
        self.addCleanup(self.qb.close)
        self.qa.conn.executescript(rt.STATE_TABLE_SQL)
        self.a = State(self.qa)
        self.b = State(self.qb)
        self.clock = 0.0
        self.on_sleep = lambda: None
        self.config = SimpleNamespace(app=SimpleNamespace(timezone='Asia/Shanghai'),
                                      scheduler=SimpleNamespace(lock_stale_seconds=180))

    def sleep(self, seconds):
        self.clock += seconds
        self.on_sleep()

    def stop(self, *, force=False, state_class=State):
        fake_time = SimpleNamespace(monotonic=lambda: self.clock, time=lambda: self.clock, sleep=self.sleep)
        with patch('ttauto.scheduler.SchedulerState', state_class), \
                patch.object(cli, 'load_config', return_value=self.config), \
                patch.object(cli, '_build_queue', return_value=self.qa), \
                patch.object(cli, 'time', fake_time), \
                patch.object(cli.subprocess, 'run') as kill, \
                redirect_stdout(StringIO()), redirect_stderr(StringIO()):
            code = cli.cmd_scheduler_stop(argparse.Namespace(config='fixture', timeout=1, force=force))
            kill.assert_not_called()
            return code

    def test_stopped_state_is_read_only(self):
        before = self.b.get_all()
        self.assertEqual(self.stop(), cli.EXIT_OK)
        self.assertEqual(self.b.get_all(), before)

    def test_stop_request_rejects_replaced_owner(self):
        self.a.acquire('a')
        self.b.acquire('b', force=True)
        before = self.b.get_all()
        self.assertFalse(self.a.request_stop(expected_owner='a'))
        self.assertEqual(self.b.get_all(), before)

    def test_stop_request_rolls_back_partial_write(self):
        self.a.acquire('a')
        before = self.b.get_all()
        self.qa.conn.execute("CREATE TRIGGER deny_stop BEFORE INSERT ON scheduler_state WHEN NEW.key='stop_requested_by' BEGIN SELECT RAISE(ABORT, 'fixture'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            self.a.request_stop(by='fixture')
        self.assertFalse(self.qa.conn.in_transaction)
        self.assertEqual(self.b.get_all(), before)

    def test_takeover_between_snapshot_and_request_is_not_stopped(self):
        self.a.acquire('a')
        other = self.b
        class RacingState(State):
            def request_stop(self, **kwargs):
                other.acquire('b', force=True)
                return super().request_stop(**kwargs)
        self.assertEqual(self.stop(state_class=RacingState), cli.EXIT_ERROR)
        self.assertEqual(self.b.get(rt.K_OWNER), 'b')
        self.assertEqual(self.b.get(rt.K_STOP_REQUESTED), '0')

    def test_takeover_while_waiting_returns_error_and_preserves_new_owner(self):
        self.a.acquire('a')
        self.on_sleep = lambda: self.b.acquire('b', force=True)
        self.assertEqual(self.stop(force=True), cli.EXIT_ERROR)
        self.assertEqual(self.b.get(rt.K_OWNER), 'b')
        self.assertEqual(self.b.get(rt.K_STOP_REQUESTED), '0')

    def test_stale_heartbeat_is_not_confirmed_exit(self):
        self.a.acquire('a')
        self.a.set(rt.K_HEARTBEAT_AT, '2026-12-17T00:00:00+08:00')
        self.assertEqual(self.stop(), cli.EXIT_ERROR)
        self.assertEqual(self.b.get(rt.K_OWNER), 'a')
        self.assertEqual(self.b.get(rt.K_STATUS), rt.RUNNING)

    def test_force_timeout_retains_lock_without_killing_process(self):
        self.a.acquire('a')
        self.assertEqual(self.stop(force=True), cli.EXIT_ERROR)
        self.assertEqual(self.b.get(rt.K_OWNER), 'a')
        self.assertEqual(self.b.get(rt.K_STOP_REQUESTED), '1')

    def test_confirmed_release_is_success(self):
        self.a.acquire('a')
        def complete():
            self.assertEqual(self.b.get(rt.K_STOP_REQUESTED), '1')
            self.b.release('a')
        self.on_sleep = complete
        self.assertEqual(self.stop(), cli.EXIT_OK)
        self.assertEqual(self.b.get(rt.K_STATUS), rt.STOPPED)
        self.assertEqual(self.b.get(rt.K_OWNER), '')


if __name__ == '__main__':
    unittest.main()
