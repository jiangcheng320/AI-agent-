"""Real SQLite concurrency; queue transaction and time are isolated fixtures."""
import sqlite3
import tempfile
import threading
import unittest
from contextlib import contextmanager
from pathlib import Path

from ttauto.scheduler import runtime as rt
from ttauto.sqliteconn import ThreadLocalSQLite


class QueueFixture:
    def __init__(self, path):
        self.pool = ThreadLocalSQLite(lambda: self.open(path))

    @staticmethod
    def open(path):
        conn = sqlite3.connect(path, isolation_level=None, timeout=3)
        conn.row_factory = sqlite3.Row
        return conn

    @property
    def conn(self):
        return self.pool.conn

    @contextmanager
    def _tx(self):
        conn = self.conn
        conn.execute('BEGIN IMMEDIATE')
        try:
            yield conn
            conn.execute('COMMIT')
        except BaseException:
            if conn.in_transaction:
                conn.execute('ROLLBACK')
            raise


class State(rt.SchedulerState):
    def __init__(self, queue, stamp):
        super().__init__(queue)
        self.stamp = stamp

    def _now(self):
        return self.stamp

    def init_db(self):
        # Schema initialized by fixture before racing lock operations.
        return self


class SchedulerLockAtomicityTests(unittest.TestCase):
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

    def race(self, key, first, second):
        read, resume, second_started, second_done = (threading.Event() for _ in range(4))
        original = self.a.get
        values, errors = {}, []
        def paused(k, default=None):
            value = original(k, default)
            if k == key and not read.is_set():
                read.set()
                if not resume.wait(5):
                    raise RuntimeError('fixture timeout')
            return value
        self.a.get = paused
        def run(name, fn):
            try:
                if name == 'b':
                    second_started.set()
                values[name] = fn()
            except BaseException as exc:
                errors.append(exc)
            finally:
                if name == 'b':
                    second_done.set()
        a = threading.Thread(target=run, args=('a', first))
        b = threading.Thread(target=run, args=('b', second))
        a.start()
        try:
            self.assertTrue(read.wait(5))
            b.start()
            self.assertTrue(second_started.wait(5))
            second_done.wait(0.2)
        finally:
            resume.set()
            a.join(5)
            if b.ident is not None:
                b.join(5)
            self.a.get = original
        self.assertFalse(a.is_alive() or b.is_alive())
        self.assertEqual(errors, [])
        return values

    def test_simultaneous_acquire_has_one_winner(self):
        results = self.race(rt.K_STATUS, lambda: self.a.acquire('a'), lambda: self.b.acquire('b'))
        self.assertEqual(sum(r.ok for r in results.values()), 1)
        self.assertEqual(self.a.get(rt.K_OWNER), 'a' if results['a'].ok else 'b')

    def test_release_cannot_clear_concurrent_takeover(self):
        self.assertTrue(self.a.acquire('a').ok)
        self.race(rt.K_OWNER, lambda: self.a.release('a'), lambda: self.b.acquire('b', force=True))
        self.assertEqual(self.b.get(rt.K_OWNER), 'b')
        self.assertEqual(self.b.get(rt.K_STATUS), rt.RUNNING)
        self.assertFalse(self.a.release('a'))

    def test_heartbeat_cannot_overwrite_concurrent_takeover(self):
        self.assertTrue(self.a.acquire('a').ok)
        self.race(rt.K_OWNER, lambda: self.a.heartbeat('a'), lambda: self.b.acquire('b', force=True))
        self.assertEqual(self.b.get(rt.K_OWNER), 'b')
        self.assertEqual(self.b.get(rt.K_HEARTBEAT_AT), self.b.stamp)
        self.assertFalse(self.a.heartbeat('a'))

    def test_failed_acquire_preserves_all_rows(self):
        before = self.a.get_all()
        self.qa.conn.execute("CREATE TRIGGER deny_owner BEFORE INSERT ON scheduler_state WHEN NEW.key='owner' BEGIN SELECT RAISE(ABORT, 'fixture'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            self.a.acquire('a')
        self.assertFalse(self.qa.conn.in_transaction)
        self.assertEqual(self.b.get_all(), before)
        self.qa.conn.execute('DROP TRIGGER deny_owner')
        self.assertTrue(self.a.acquire('a').ok)

    def test_failed_release_preserves_all_rows(self):
        self.assertTrue(self.a.acquire('a').ok)
        before = self.a.get_all()
        self.qa.conn.execute("CREATE TRIGGER deny_owner BEFORE UPDATE ON scheduler_state WHEN NEW.key='owner' BEGIN SELECT RAISE(ABORT, 'fixture'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            self.a.release('a')
        self.assertFalse(self.qa.conn.in_transaction)
        self.assertEqual(self.b.get_all(), before)
        self.qa.conn.execute('DROP TRIGGER deny_owner')
        self.assertTrue(self.a.release('a'))

    def test_empty_owner_does_not_admit_named_heartbeat_or_release(self):
        self.assertTrue(self.a.acquire('a').ok)
        self.a.set(rt.K_OWNER, '')
        before = self.a.get_all()
        self.assertFalse(self.a.heartbeat('a'))
        self.assertFalse(self.a.heartbeat(''))
        self.assertFalse(self.a.release('a'))
        self.assertEqual(self.b.get_all(), before)


if __name__ == '__main__':
    unittest.main()
