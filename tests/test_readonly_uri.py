import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from ttauto import db_guard
from ttauto.queue import TaskQueue


class ReadOnlyUriTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()

    def make_db(self, name, value):
        path = self.root / name
        with closing(sqlite3.connect(path)) as db, db:
            db.execute('CREATE TABLE sample(value TEXT)')
            db.execute('INSERT INTO sample VALUES(?)', (value,))
        return path

    def assert_selected(self, path, expected):
        before = path.read_bytes()
        with closing(db_guard.open_readonly(path)) as db:
            self.assertEqual(db.execute('SELECT value FROM sample').fetchone()[0], expected)
            with self.assertRaises(sqlite3.OperationalError):
                db.execute("INSERT INTO sample VALUES('forbidden')")
        with TaskQueue(path, read_only=True) as queue:
            self.assertEqual(queue.conn.execute('SELECT value FROM sample').fetchone()[0], expected)
            self.assertEqual(queue.conn.execute('PRAGMA query_only').fetchone()[0], 1)
            with self.assertRaises(sqlite3.OperationalError):
                queue.conn.execute("INSERT INTO sample VALUES('forbidden')")
        self.assertEqual(path.read_bytes(), before)

    def test_plain_unicode_and_space(self):
        self.assert_selected(self.make_db('中文 space.sqlite', 'wanted'), 'wanted')

    def test_literal_percent_does_not_select_decoded_neighbor(self):
        wanted = self.make_db('a%20b.sqlite', 'wanted')
        other = self.make_db('a b.sqlite', 'other')
        before = other.read_bytes()
        self.assert_selected(wanted, 'wanted')
        self.assertEqual(other.read_bytes(), before)

    def test_hash_does_not_select_truncated_neighbor(self):
        wanted = self.make_db('a#b.sqlite', 'wanted')
        other = self.make_db('a', 'other')
        before = other.read_bytes()
        self.assert_selected(wanted, 'wanted')
        self.assertEqual(other.read_bytes(), before)

    @unittest.skipIf(os.name == 'nt', 'Windows forbids question marks in filenames')
    def test_question_mark_not_uri_query(self):
        self.assert_selected(self.make_db('a?b.sqlite', 'wanted'), 'wanted')

    def test_missing_encoded_path_does_not_open_neighbor(self):
        other = self.make_db('a b.sqlite', 'other')
        missing = self.root / 'a%20b.sqlite'
        before = other.read_bytes()
        with self.assertRaises(sqlite3.OperationalError):
            with closing(db_guard.open_readonly(missing)):
                pass
        with TaskQueue(missing, read_only=True) as queue:
            with self.assertRaises(db_guard.DatabasePathError):
                _ = queue.conn
        self.assertFalse(missing.exists())
        self.assertEqual(other.read_bytes(), before)


if __name__ == '__main__':
    unittest.main()
