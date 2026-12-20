"""Real SQLite lease state; operating-system failure probes are isolated."""
import os
import socket
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ttauto.scheduler import runtime as rt
from test_scheduler_lock_atomicity import QueueFixture, State


class TakeoverSafetyTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / 'state.db'
        self.qa, self.qb = QueueFixture(path), QueueFixture(path)
        self.addCleanup(self.qa.pool.close)
        self.addCleanup(self.qb.pool.close)
        self.qa.conn.executescript(rt.STATE_TABLE_SQL)
        self.a = State(self.qa, '2026-12-17T18:00:00+08:00')
        self.b = State(self.qb, '2026-12-17T18:10:00+08:00')

    def test_live_owner_with_expired_heartbeat_blocks_takeover(self):
        self.a.acquire('a')
        self.assertTrue(self.b.lock_is_stale())
        before = self.a.get_all()
        self.assertFalse(self.b.acquire('b').ok)
        self.assertEqual(self.a.get_all(), before)

    def test_stop_requested_does_not_make_live_owner_reclaimable(self):
        self.a.acquire('a')
        self.a.request_stop(expected_owner='a')
        self.assertFalse(self.b.acquire('b').ok)
        self.assertEqual(self.b.get(rt.K_STOP_REQUESTED), '1')

    def test_remote_owner_never_probes_local_pid(self):
        self.a.acquire('a')
        self.a.set(rt.K_HOST, socket.gethostname() + '-remote')
        self.b.stamp = self.a.stamp
        before = self.a.get_all()
        with patch.object(rt.os, 'kill', side_effect=AssertionError('remote PID must not be probed')):
            self.assertFalse(self.b.lock_is_stale())
            self.assertFalse(self.b.acquire('b').ok)
        self.assertEqual(self.a.get_all(), before)

    def test_remote_status_reports_unknown_without_local_probe(self):
        self.a.acquire('a')
        self.a.set(rt.K_HOST, socket.gethostname() + '-remote')
        self.b.stamp = self.a.stamp
        self.qb.db_path = 'fixture.db'
        with patch.object(rt.os, 'kill', side_effect=AssertionError('remote PID must not be probed')):
            info = self.b.status()
        self.assertEqual(info['pid_state'], 'unknown')
        self.assertFalse(info['pid_alive'])
        self.assertTrue(info['running'])

    def test_expired_remote_or_missing_host_blocks_takeover(self):
        self.a.acquire('a')
        for host in (socket.gethostname() + '-remote', ''):
            self.a.set(rt.K_HOST, host)
            before = self.a.get_all()
            self.assertFalse(self.b.acquire('b').ok)
            self.assertEqual(self.a.get_all(), before)

    def test_confirmed_absent_local_pid_allows_takeover(self):
        self.a.acquire('a')
        with patch.object(rt, '_local_pid_state', return_value='absent', create=True):
            result = self.b.acquire('b')
        self.assertTrue(result.ok and result.taken_over)
        self.assertEqual(self.a.get(rt.K_OWNER), 'b')

    def test_unknown_probe_does_not_allow_takeover(self):
        self.a.acquire('a')
        with patch.object(rt, '_local_pid_state', return_value='unknown', create=True):
            self.assertFalse(self.b.acquire('b').ok)

    def test_same_owner_renewal_preserves_stop_request(self):
        self.a.acquire('a')
        self.a.request_stop(expected_owner='a')
        self.assertTrue(self.b.acquire('a').ok)
        self.assertEqual(self.a.get(rt.K_STOP_REQUESTED), '1')
        self.assertEqual(self.a.get(rt.K_HEARTBEAT_AT), self.b.stamp)

    def test_same_owner_with_different_pid_does_not_renew(self):
        self.a.acquire('a')
        before = self.a.get_all()
        self.assertFalse(self.b.acquire('a', pid=os.getpid() + 1).ok)
        self.assertEqual(self.a.get_all(), before)

    def test_explicit_force_remains_override(self):
        self.a.acquire('a')
        self.assertTrue(self.b.acquire('b', force=True).ok)
        self.assertEqual(self.a.get(rt.K_OWNER), 'b')

    def test_local_pid_probe_distinguishes_absence_from_uncertainty(self):
        host = socket.gethostname()
        probe = getattr(rt, '_local_pid_state', None)
        self.assertIsNotNone(probe)
        if os.name == 'nt':
            with patch.object(rt, 'pid_alive', return_value=False):
                self.assertEqual(probe(host, '123'), 'unknown')
        else:
            for exc, state in ((ProcessLookupError(), 'absent'), (PermissionError(), 'unknown'), (OSError(), 'unknown')):
                with self.subTest(state=state), patch.object(rt.os, 'kill', side_effect=exc):
                    self.assertEqual(probe(host, '123'), state)
        self.assertEqual(probe(host, '0'), 'unknown')
        self.assertEqual(probe(host, 'bad'), 'unknown')
        self.assertEqual(probe(host + '-remote', str(os.getpid())), 'unknown')


if __name__ == '__main__':
    unittest.main()
