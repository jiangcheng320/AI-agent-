import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import unittest
from unittest.mock import patch

import test_tx_quarantine
from ttauto.queue import store


class PersistentTests(unittest.TestCase):
    def setUp(self):
        f = test_tx_quarantine.QuarantineTests()
        f.setUp()
        self.addCleanup(f.doCleanups)
        self.f = f
        self.marker = f.path.with_name(f.path.name + '.ttauto-txn-quarantine')

    def trigger(self):
        self.f.c.fault = 'commit_after_success'
        with self.assertRaises(store.TransactionEndedEarly):
            with self.f.q._tx() as conn:
                conn.execute('INSERT INTO sample VALUES(1)')

    def test_restart_and_separate_process_blocked(self):
        self.trigger()
        self.assertTrue(self.marker.is_file())
        self.f.q.close()
        with store.TaskQueue(self.f.path) as new:
            with self.assertRaises(store.TransactionEndedEarly):
                _ = new.conn
        code = ('import sys; from ttauto.queue import store\n'
                'q = store.TaskQueue(sys.argv[1])\n'
                'try: q.conn\n'
                'except store.TransactionEndedEarly: sys.exit(17)\n'
                'sys.exit(1)\n')
        r = subprocess.run([sys.executable, '-B', '-c', code, str(self.f.path)],
                           capture_output=True, timeout=10)
        self.assertEqual(r.returncode, 17, r.stderr.decode(errors='replace'))

    def test_confirmed_rollback_has_no_persistent_marker(self):
        with self.assertRaises(ValueError):
            with self.f.q._tx() as conn:
                conn.execute('INSERT INTO sample VALUES(1)')
                raise ValueError('fixture')
        self.assertFalse(self.marker.exists())
        with store.TaskQueue(self.f.path) as new:
            self.assertEqual(new.conn.execute('SELECT count(*) FROM sample').fetchone()[0], 0)

    def test_existing_marker_content_is_not_changed(self):
        self.marker.write_bytes(b'previous incident')
        before = self.marker.read_bytes()
        with self.assertRaises(store.TransactionEndedEarly):
            _ = self.f.q.conn
        self.assertEqual(self.marker.read_bytes(), before)
        self.marker.unlink()
        with self.assertRaises(store.TransactionEndedEarly):
            _ = self.f.q.conn

    def test_dangling_marker_link_blocks_without_following(self):
        target = self.marker.with_name('missing-target')
        try:
            self.marker.symlink_to(target)
        except OSError:
            self.skipTest('symlink unavailable')
        with self.assertRaises(store.TransactionEndedEarly):
            _ = self.f.q.conn
        self.assertFalse(target.exists())

    def test_persistence_failure_keeps_instance_blocked(self):
        with patch.object(store.os, 'open', side_effect=PermissionError('fixture')):
            self.f.c.fault = 'commit_after_success'
            with self.assertRaisesRegex(store.TransactionEndedEarly, '持久化失败'):
                with self.f.q._tx() as conn:
                    conn.execute('INSERT INTO sample VALUES(1)')
        self.assertFalse(self.marker.exists())
        with self.assertRaises(store.TransactionEndedEarly):
            _ = self.f.q.conn
        with self.assertRaises(sqlite3.ProgrammingError):
            self.f.c.execute('SELECT 1')


if __name__ == '__main__':
    unittest.main()
