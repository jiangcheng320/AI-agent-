import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from threading import Barrier

from ttauto.spend_budget import initialize, reserve, settle, snapshot


class SpendBudgetTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / 'budget.sqlite'
        initialize(self.path, 'account', 'envelope', 100)
        self.args = self.path, 'account', 'envelope'

    def reserve(self, key='a', bound=60, **kwargs):
        return reserve(*self.args, key, 'provider', bound, **dict(authorized=True, **kwargs))

    def test_no_overwrite_identity_or_unapproved_reserve(self):
        with self.assertRaises(FileExistsError):
            initialize(self.path, 'account', 'envelope', 1000)
        with self.assertRaises(ValueError):
            snapshot(self.path, 'other', 'envelope')
        for flag in (False, 1, 'true'):
            with self.assertRaises(ValueError):
                reserve(*self.args, 'a', 'provider', 60, authorized=flag)
        self.assertEqual(snapshot(*self.args)['reserved_fen'], 0)

    def test_reservation_reopen_and_replay(self):
        self.reserve()
        self.assertEqual(snapshot(*self.args)['remaining_admission_fen'], 40)
        with self.assertRaisesRegex(ValueError, 'already recorded'):
            self.reserve()
        with self.assertRaisesRegex(ValueError, 'budget admission'):
            self.reserve('b', 41)
        self.assertEqual(self.reserve('b', 40)['remaining_admission_fen'], 0)

    def test_unknown_freezes_and_resolves(self):
        self.reserve()
        result = settle(*self.args, 'a')
        self.assertEqual(result['unknown_count'], 1)
        self.assertEqual(result['reserved_fen'], 60)
        self.assertEqual(result['remaining_admission_fen'], 0)
        with self.assertRaises(ValueError):
            self.reserve('b', 1)
        result = settle(*self.args, 'a', actual_fen=30, bill_id='bill', evidence_ref='local:bill')
        self.assertEqual(result['remaining_admission_fen'], 70)
        self.assertFalse(result['payment_authorized'])
        self.assertFalse(result['provider_billing_verified'])

    def test_explicit_zero_bill_and_no_replacement(self):
        self.reserve()
        kwargs = dict(actual_fen=0, bill_id='bill', evidence_ref='local:bill')
        result = settle(*self.args, 'a', **kwargs)
        self.assertEqual(result['remaining_admission_fen'], 100)
        self.assertEqual(settle(*self.args, 'a', **kwargs), result)
        with self.assertRaises(ValueError):
            settle(*self.args, 'a')
        with self.assertRaises(ValueError):
            settle(*self.args, 'a', **dict(kwargs, actual_fen=1))

    def test_overrun_preserved_and_frozen(self):
        self.reserve(bound=20)
        result = settle(*self.args, 'a', actual_fen=21, bill_id='bill', evidence_ref='local:bill')
        self.assertEqual(result['declared_settled_fen'], 21)
        self.assertEqual(result['overrun_count'], 1)
        self.assertTrue(result['blocked'])
        with self.assertRaises(ValueError):
            self.reserve('b', 1)

    def test_duplicate_bill_atomic_rollback(self):
        self.reserve('a', 20)
        self.reserve('b', 20)
        kwargs = dict(actual_fen=10, bill_id='bill', evidence_ref='local:bill')
        settle(*self.args, 'a', **kwargs)
        before = snapshot(*self.args)
        with self.assertRaises(sqlite3.IntegrityError):
            settle(*self.args, 'b', **kwargs)
        self.assertEqual(snapshot(*self.args), before)

    def test_concurrent_admission(self):
        barrier = Barrier(8)
        def attempt(i):
            barrier.wait(timeout=10)
            try:
                self.reserve(str(i), 30)
                return True
            except ValueError:
                return False
        with ThreadPoolExecutor(max_workers=8) as executor:
            results = list(executor.map(attempt, range(8)))
        self.assertEqual(sum(results), 3)
        self.assertEqual(snapshot(*self.args)['reserved_fen'], 90)

    def test_invalid_amounts_and_missing_database(self):
        for amount in (True, 0, -1, 1.5, None, 10**13):
            with self.assertRaises(ValueError):
                self.reserve(bound=amount)
        missing = self.path.with_name('missing.sqlite')
        with self.assertRaises(ValueError):
            reserve(missing, 'account', 'envelope', 'a', 'provider', 1, authorized=True)
        self.assertFalse(missing.exists())

    def test_read_only_snapshot_and_invalid_state(self):
        self.reserve()
        before = self.path.read_bytes()
        snapshot(*self.args)
        self.assertEqual(self.path.read_bytes(), before)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE attempts SET actual_fen=10")
        with self.assertRaises(ValueError):
            snapshot(*self.args)


if __name__ == '__main__':
    unittest.main()
