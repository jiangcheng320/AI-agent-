import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing
from pathlib import Path

from ttauto.sqliteconn import ThreadLocalSQLite


class ConnectionLifecycleTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / 'test.db'
        with closing(self.open()) as db:
            db.execute('CREATE TABLE entries (value TEXT)')
        self.pool = ThreadLocalSQLite(self.open)
        self.addCleanup(self.pool.close)

    def open(self):
        return sqlite3.connect(self.path, isolation_level=None, timeout=0.2)

    def worker(self, fn):
        errors = []
        def work():
            try:
                fn()
            except BaseException as exc:
                errors.append(exc)
        thread = threading.Thread(target=work)
        thread.start()
        thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])

    def test_borrowed_transaction_is_thread_local_and_restored_on_failure(self):
        original = self.pool.conn
        proxy = object()
        with self.assertRaisesRegex(ValueError, 'rollback'):
            with self.pool.borrow_transaction(proxy, original):
                self.assertIs(self.pool.conn, proxy)
                self.worker(lambda: self.assertIsNot(self.pool.conn, proxy))
                with self.assertRaises(RuntimeError):
                    self.pool.close_current_thread()
                with self.assertRaises(RuntimeError):
                    self.pool.close()
                with self.assertRaises(RuntimeError):
                    with self.pool.borrow_transaction(proxy, original):
                        self.fail('nested proxy accepted')
                raise ValueError('rollback')
        self.assertIs(self.pool.conn, original)
        self.assertEqual(self.pool.thread_count, 1)

    def test_active_unrelated_transaction_cannot_be_displaced(self):
        db = self.pool.conn
        db.execute('BEGIN')
        with closing(self.open()) as owner, self.assertRaises(RuntimeError):
            with self.pool.borrow_transaction(object(), owner):
                self.fail('unrelated transaction was hidden')
        self.assertIs(self.pool.conn, db)
        self.assertTrue(db.in_transaction)
        db.rollback()

    def test_worker_exit_closes_even_when_connection_reference_retained(self):
        refs = []
        def write():
            db = self.pool.conn
            db.execute('BEGIN IMMEDIATE')
            db.execute("INSERT INTO entries VALUES ('uncommitted')")
            refs.append(db)
        self.worker(write)
        self.assertEqual(self.pool.thread_count, 0)
        with self.assertRaises(sqlite3.ProgrammingError):
            refs[0].execute('SELECT 1')
        with closing(self.open()) as db:
            self.assertEqual(db.execute('SELECT * FROM entries').fetchall(), [])
            db.execute("INSERT INTO entries VALUES ('recovered')")

    def test_repeated_workers_do_not_accumulate_connections(self):
        for _ in range(12):
            self.worker(lambda: self.pool.conn.execute('SELECT 1').fetchone())
            self.assertEqual(self.pool.thread_count, 0)

    def test_close_refuses_live_foreign_owner(self):
        ready, release = threading.Event(), threading.Event()
        errors = []
        def work():
            try:
                db = self.pool.conn
                ready.set()
                if not release.wait(5):
                    raise RuntimeError('fixture timed out')
                self.assertIs(self.pool.conn, db)
                db.execute('SELECT 1')
            except BaseException as exc:
                errors.append(exc)
        own = self.pool.conn
        thread = threading.Thread(target=work)
        thread.start()
        try:
            self.assertTrue(ready.wait(5))
            self.assertEqual(self.pool.thread_count, 2)
            with self.assertRaises(RuntimeError):
                self.pool.close()
            self.assertEqual(self.pool.thread_count, 2)
            self.assertIs(self.pool.conn, own)
        finally:
            release.set()
            thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(self.pool.thread_count, 1)
        self.pool.close()
        self.assertEqual(self.pool.thread_count, 0)

    def test_explicit_current_close_rolls_back_and_reopens(self):
        first = self.pool.conn
        first.execute('BEGIN IMMEDIATE')
        first.execute("INSERT INTO entries VALUES ('uncommitted')")
        self.pool.close_current_thread()
        self.assertEqual(self.pool.thread_count, 0)
        with self.assertRaises(sqlite3.ProgrammingError):
            first.execute('SELECT 1')
        self.assertIsNot(self.pool.conn, first)
        self.assertEqual(self.pool.conn.execute('SELECT * FROM entries').fetchall(), [])

    def test_committed_worker_data_survives(self):
        self.worker(lambda: self.pool.conn.execute("INSERT INTO entries VALUES ('committed')"))
        self.assertEqual(self.pool.thread_count, 0)
        self.assertEqual(self.pool.conn.execute('SELECT * FROM entries').fetchall(), [('committed',)])

    def test_opener_failure_does_not_register_connection(self):
        def fail():
            raise OSError('fixture')
        pool = ThreadLocalSQLite(fail)
        with self.assertRaises(OSError):
            _ = pool.conn
        self.assertEqual(pool.thread_count, 0)
        pool.close()

    def test_explicit_close_failure_retains_tracking(self):
        class FailingClose:
            def __init__(self):
                self.db = self_open()
                self.fail = True
            def close(self):
                if self.fail:
                    raise sqlite3.OperationalError('fixture')
                self.db.close()
        self_open = self.open
        pool = ThreadLocalSQLite(FailingClose)
        conn = pool.conn
        try:
            with self.assertRaises(sqlite3.OperationalError):
                pool.close_current_thread()
            self.assertEqual(pool.thread_count, 1)
            self.assertIs(pool.conn, conn)
        finally:
            conn.fail = False
            conn.db.close()
            pool.close_current_thread()
        self.assertEqual(pool.thread_count, 0)


if __name__ == '__main__':
    unittest.main()
