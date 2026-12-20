import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from ttauto.queue import store


class CommitRecoveryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = patch.dict(os.environ, {'TTAUTO_DB_ROLE': 'test'})
        env.start()
        self.addCleanup(env.stop)
        self.path = Path(tmp.name).resolve() / 'queue.sqlite'
        self.q = store.TaskQueue(self.path, journal_mode='DELETE', busy_timeout_ms=20)
        self.addCleanup(self.q.close)
        c = self.q.conn
        c.execute('PRAGMA foreign_keys=ON')
        c.execute('CREATE TABLE parent(id INTEGER PRIMARY KEY)')
        c.execute('CREATE TABLE child(pid INTEGER REFERENCES parent(id) DEFERRABLE INITIALLY DEFERRED)')
        c.execute('CREATE TABLE sample(id INTEGER PRIMARY KEY)')

    def assert_reusable(self):
        self.assertFalse(self.q.conn.in_transaction)
        self.assertNotIn(id(self.q.conn), store._ACTIVE_AUTHORIZERS)
        with self.q._tx() as c:
            c.execute('INSERT INTO sample VALUES(2)')
        self.assertEqual(self.q.conn.execute('SELECT id FROM sample').fetchall()[0][0], 2)
        self.assertEqual(self.q.conn.execute('SELECT count(*) FROM sample').fetchone()[0], 1)

    def test_deferred_constraint_failure_rolls_back_all_writes(self):
        with self.assertRaises(sqlite3.IntegrityError):
            with self.q._tx() as c:
                c.execute('INSERT INTO sample VALUES(1)')
                c.execute('INSERT INTO child VALUES(99)')
        self.assertFalse(self.q.conn.in_transaction)
        self.assertEqual(self.q.conn.execute('SELECT count(*) FROM child').fetchone()[0], 0)
        self.assert_reusable()

    def test_busy_commit_rolls_back_and_releases_writer_lock(self):
        with closing(sqlite3.connect(self.path, isolation_level=None, timeout=0.02)) as reader:
            reader.execute('BEGIN')
            reader.execute('SELECT * FROM sample').fetchall()
            try:
                with self.assertRaises(sqlite3.OperationalError) as exc:
                    with self.q._tx() as c:
                        c.execute('INSERT INTO sample VALUES(1)')
                self.assertIn('locked', str(exc.exception).lower())
                self.assertFalse(self.q.conn.in_transaction)
            finally:
                reader.execute('ROLLBACK')
        with closing(sqlite3.connect(self.path, isolation_level=None, timeout=0.02)) as other:
            other.execute('BEGIN IMMEDIATE')
            self.assertEqual(other.execute('SELECT count(*) FROM sample').fetchone()[0], 0)
            other.execute('ROLLBACK')
        self.assert_reusable()

    def test_successful_commit(self):
        with self.q._tx() as c:
            c.execute('INSERT INTO sample VALUES(2)')
        self.assertFalse(self.q.conn.in_transaction)
        self.assertEqual(self.q.conn.execute('SELECT count(*) FROM sample').fetchone()[0], 1)
        self.assertNotIn(id(self.q.conn), store._ACTIVE_AUTHORIZERS)

    def test_body_failure_still_rolls_back(self):
        with self.assertRaises(ValueError):
            with self.q._tx() as c:
                c.execute('INSERT INTO sample VALUES(1)')
                raise ValueError('fixture')
        self.assert_reusable()

    def test_transaction_control_still_refused(self):
        with self.assertRaises(store.TransactionControlRefused):
            with self.q._tx() as c:
                c.execute('INSERT INTO sample VALUES(1)')
                c.execute('COMMIT -- forbidden')
        self.assert_reusable()


if __name__ == '__main__':
    unittest.main()
