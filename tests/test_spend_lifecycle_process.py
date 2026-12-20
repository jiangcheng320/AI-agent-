"""Exercise the actual offline cost ledger across process termination and reconciliation."""
import hashlib
import json
import os
from pathlib import Path, WindowsPath
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from unittest.mock import Mock

from ttauto.budgeted_attempt import run_offline_attempt
from ttauto.spend_budget import initialize, snapshot, reserve
from ttauto.spend_evidence import audit_settlements, settle_from_evidence


class SpendLifecycleTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = self.root / ('cost%3F#.sqlite' if isinstance(self.root, WindowsPath) else 'cost?#.sqlite')
        self.objects = self.root / 'objects'
        self.objects.mkdir()
        self.args = self.db, 'account', 'envelope'
        initialize(*self.args, 100)

    def dispatch(self, callback, key='one', bound=30):
        return run_offline_attempt(*self.args, key, 'offline', bound, callback, authorized=True)

    def bill(self, key='one', amount=12, provider='offline', bill_id='bill-one'):
        raw = json.dumps(dict(schema='spend-bill-v1', currency='CNY', account_id='account',
            envelope_id='envelope', attempt_id=key, provider=provider,
            bill_id=bill_id, actual_fen=amount)).encode('utf-8')
        digest = hashlib.sha256(raw).hexdigest()
        (self.objects / digest).write_bytes(raw)
        return digest

    def settle(self, digest, key='one'):
        return settle_from_evidence(self.db, self.objects, 'account', 'envelope', key, digest)

    def audit(self):
        return audit_settlements(self.db, self.objects, 'account', 'envelope')

    def test_process_exit_during_adapter_retains_charge_hold(self):
        marker = self.root / 'callback-entered'
        script = '''import os, sys
from pathlib import Path
from ttauto.budgeted_attempt import run_offline_attempt
from ttauto.spend_budget import snapshot
path, marker = map(Path, sys.argv[1:])
def callback():
    assert snapshot(path, 'account', 'envelope')['unknown_count'] == 1
    Path(marker).write_text('entered', encoding='utf-8')
    os._exit(23)
run_offline_attempt(path, 'account', 'envelope', 'one', 'offline', 30, callback, authorized=True)
'''
        env = os.environ.copy()
        env['PYTHONPATH'] = str(Path(__file__).resolve().parents[1])
        result = subprocess.run([sys.executable, '-B', '-c', script, str(self.db), str(marker)],
                                env=env, capture_output=True, timeout=15)
        self.assertEqual(result.returncode, 23, result.stderr.decode(errors='replace'))
        self.assertEqual(marker.read_text(), 'entered')
        self.assertEqual(snapshot(*self.args)['reserved_fen'], 30)
        self.assertEqual(snapshot(*self.args)['unknown_count'], 1)
        call = Mock()
        for key in ('one', 'two'):
            with self.assertRaises(ValueError):
                self.dispatch(call, key)
        call.assert_not_called()
        self.assertIsNone(self.audit()['complete_locally_matched_cost_fen'])
        digest = self.bill()
        self.assertEqual(self.settle(digest)['remaining_admission_fen'], 88)
        self.assertEqual(self.audit()['complete_locally_matched_cost_fen'], 12)
        with self.assertRaises(ValueError):
            self.dispatch(call)
        call.assert_not_called()
        self.dispatch(call, 'two')
        call.assert_called_once_with()
        self.assertEqual(self.audit()['locally_matched_subtotal_fen'], 12)
        self.assertIsNone(self.audit()['complete_locally_matched_cost_fen'])
        self.settle(self.bill('two', 5, bill_id='bill-two'), 'two')
        self.assertEqual(self.audit()['complete_locally_matched_cost_fen'], 17)
        self.assertEqual(snapshot(*self.args)['remaining_admission_fen'], 83)

    def test_corrupt_attempt_identity_blocks_admission_and_audit(self):
        self.dispatch(lambda: None)
        self.settle(self.bill())
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("UPDATE attempts SET attempt_id='' WHERE attempt_id='one'")
        self.assert_corrupt_ledger_denied()

    def test_corrupt_provider_identity_blocks_admission_and_audit(self):
        self.dispatch(lambda: None)
        self.settle(self.bill())
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("UPDATE attempts SET provider=' offline ' WHERE attempt_id='one'")
        self.assert_corrupt_ledger_denied()

    def assert_corrupt_ledger_denied(self):
        before = self.db.read_bytes()
        call = Mock()
        with self.assertRaises(ValueError):
            snapshot(*self.args)
        with self.assertRaises(ValueError):
            self.audit()
        with self.assertRaises(ValueError):
            self.dispatch(call, 'two')
        with self.assertRaises(ValueError):
            reserve(*self.args, 'three', 'offline', 1, authorized=True)
        call.assert_not_called()
        self.assertEqual(before, self.db.read_bytes())

    def test_invalid_evidence_keeps_hold_until_matching_bill(self):
        self.dispatch(lambda: {'actual_fen': 0})
        before = snapshot(*self.args)
        with self.assertRaises(ValueError):
            self.settle(self.bill(provider='wrong'))
        self.assertEqual(snapshot(*self.args), before)
        digest = self.bill(amount=0)
        self.settle(digest)
        self.assertEqual(self.audit()['complete_locally_matched_cost_fen'], 0)
        (self.objects / digest).write_bytes(b'damaged')
        result = self.audit()
        self.assertIsNone(result['complete_locally_matched_cost_fen'])
        self.assertFalse(result['provider_billing_verified'])
        self.assertFalse(result['payment_authorized'])

    def test_overrun_after_evidence_settlement_freezes_future_work(self):
        self.dispatch(lambda: None, bound=10)
        self.settle(self.bill(amount=11))
        result = self.audit()
        self.assertEqual(result['complete_locally_matched_cost_fen'], 11)
        self.assertEqual(result['budget_snapshot']['overrun_count'], 1)
        self.assertTrue(result['budget_snapshot']['blocked'])
        call = Mock()
        with self.assertRaises(ValueError):
            self.dispatch(call, 'two')
        call.assert_not_called()


if __name__ == '__main__':
    unittest.main()
