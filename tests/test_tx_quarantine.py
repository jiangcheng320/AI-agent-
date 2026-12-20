import os
import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from ttauto.queue import store
from ttauto.sqliteconn import ThreadLocalSQLite


class FaultConnection(sqlite3.Connection):
    fault = None

    def execute(self, sql, *args):
        if sql == 'COMMIT' and self.fault == 'commit_after_success':
            super().execute(sql, *args)
            raise sqlite3.OperationalError('injected lost commit acknowledgement')
        if sql == 'COMMIT' and self.fault == 'commit_and_rollback':
            raise sqlite3.OperationalError('injected commit failure')
        if sql == 'ROLLBACK' and self.fault in ('commit_and_rollback', 'rollback'):
            raise sqlite3.OperationalError('injected rollback failure')
        return super().execute(sql, *args)


class QuarantineTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        env = patch.dict(os.environ, {'TTAUTO_DB_ROLE': 'test'})
        env.start()
        self.addCleanup(env.stop)
        self.path = Path(temp.name).resolve() / 'queue.sqlite'
        self.q = store.TaskQueue(self.path, journal_mode='DELETE')
        self.q._db = ThreadLocalSQLite(lambda: sqlite3.connect(
            self.path, isolation_level=None, factory=FaultConnection))
        self.addCleanup(self.q.close)
        self.c = self.q.conn
        self.c.execute('CREATE TABLE sample(id INTEGER PRIMARY KEY)')

    def assert_quarantined(self, rows):
        with self.assertRaises(store.TransactionEndedEarly):
            _ = self.q.conn
        with self.assertRaises(store.TransactionEndedEarly):
            with self.q._tx():
                self.fail('must not run')
        with self.assertRaises(sqlite3.ProgrammingError):
            self.c.execute('SELECT 1')
        self.assertNotIn(id(self.c), store._ACTIVE_AUTHORIZERS)
        observed = []
        def worker():
            try:
                _ = self.q.conn
            except store.TransactionEndedEarly:
                observed.append('blocked')
        thread = threading.Thread(target=worker)
        thread.start()
        thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertEqual(observed, ['blocked'])
        with closing(sqlite3.connect(self.path)) as other:
            self.assertEqual(other.execute('SELECT count(*) FROM sample').fetchone()[0], rows)
        self.q.close()
        with self.assertRaises(store.TransactionEndedEarly):
            _ = self.q.conn

    def test_commit_result_unknown_does_not_retry(self):
        self.c.fault = 'commit_after_success'
        with self.assertRaises(store.TransactionEndedEarly):
            with self.q._tx() as conn:
                conn.execute('INSERT INTO sample VALUES(1)')
        self.assert_quarantined(1)

    def test_commit_and_rollback_failure_quarantines(self):
        self.c.fault = 'commit_and_rollback'
        with self.assertRaises(store.TransactionEndedEarly):
            with self.q._tx() as conn:
                conn.execute('INSERT INTO sample VALUES(1)')
        self.assert_quarantined(0)

    def test_body_and_rollback_failure_quarantines(self):
        self.c.fault = 'rollback'
        with self.assertRaises(store.TransactionEndedEarly):
            with self.q._tx() as conn:
                conn.execute('INSERT INTO sample VALUES(1)')
                raise ValueError('body failure')
        self.assert_quarantined(0)

    def test_confirmed_rollback_remains_usable(self):
        with self.assertRaises(ValueError):
            with self.q._tx() as conn:
                conn.execute('INSERT INTO sample VALUES(1)')
                raise ValueError('body failure')
        self.assertIs(self.q.conn, self.c)
        with self.q._tx() as conn:
            conn.execute('INSERT INTO sample VALUES(2)')
        self.assertEqual(self.c.execute('SELECT id FROM sample').fetchone()[0], 2)


if __name__ == '__main__':
    unittest.main()
