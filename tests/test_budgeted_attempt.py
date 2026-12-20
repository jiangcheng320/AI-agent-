import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from threading import Barrier
from unittest.mock import Mock

from ttauto.budgeted_attempt import run_offline_attempt
from ttauto.spend_budget import initialize, reserve, reserve_dispatch, settle, snapshot


class BudgetedAttemptTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "budget.sqlite"
        initialize(self.path, "a", "env", 100)
        self.args = self.path, "a", "env"

    def run_attempt(self, callback, key="attempt", bound=30, authorized=True):
        return run_offline_attempt(*self.args, key, "offline", bound, callback, authorized=authorized)

    def test_durable_unknown_before_callback_and_success(self):
        def callback():
            current = snapshot(*self.args)
            self.assertEqual(current["unknown_count"], 1)
            self.assertEqual(current["reserved_fen"], 30)
            self.assertTrue(current["blocked"])
            return {"text": "draft", "actual_fen": 0}
        result = self.run_attempt(callback)
        self.assertEqual(result["adapter_result"]["text"], "draft")
        self.assertFalse(result["billing_reconciled_by_adapter"])
        self.assertFalse(result["payment_authorized"])
        self.assertEqual(snapshot(*self.args)["unknown_count"], 1)

    def test_exception_and_interrupt_do_not_release(self):
        for key, exc in (("one", RuntimeError("failed")), ("two", KeyboardInterrupt())):
            call = Mock(side_effect=exc)
            with self.assertRaises(type(exc)):
                self.run_attempt(call, key)
            call.assert_called_once_with()
            self.assertEqual(snapshot(*self.args)["unknown_count"], 1)
            settle(*self.args, key, actual_fen=0, bill_id=key, evidence_ref="test:bill")

    def test_replay_never_calls_adapter_after_settlement(self):
        self.run_attempt(lambda: "ok")
        settle(*self.args, "attempt", actual_fen=10, bill_id="bill", evidence_ref="test:bill")
        call = Mock()
        with self.assertRaisesRegex(ValueError, "already recorded"):
            self.run_attempt(call)
        call.assert_not_called()
        self.assertEqual(self.run_attempt(lambda: "new", "second")["adapter_result"], "new")

    def test_denied_or_invalid_callback_does_not_dispatch(self):
        call = Mock()
        for auth in (False, 1, "true"):
            with self.assertRaises(ValueError):
                self.run_attempt(call, authorized=auth)
        with self.assertRaises(ValueError):
            self.run_attempt(call, bound=101)
        with self.assertRaises(ValueError):
            self.run_attempt(None)
        call.assert_not_called()
        self.assertEqual(snapshot(*self.args)["reserved_fen"], 0)

    def test_unknown_blocks_legacy_reserve_and_new_dispatch(self):
        reserve_dispatch(*self.args, "lost", "offline", 10, authorized=True)
        call = Mock()
        with self.assertRaises(ValueError):
            self.run_attempt(call)
        with self.assertRaises(ValueError):
            reserve(*self.args, "legacy", "offline", 1, authorized=True)
        call.assert_not_called()
        self.assertEqual(snapshot(*self.args)["unknown_count"], 1)

    def test_concurrent_dispatch_only_one_callback(self):
        barrier = Barrier(8)
        def worker(i):
            callback = Mock(return_value=i)
            barrier.wait(timeout=10)
            try:
                self.run_attempt(callback, key=str(i), bound=10)
            except ValueError:
                pass
            return callback.call_count
        with ThreadPoolExecutor(max_workers=8) as pool:
            self.assertEqual(sum(pool.map(worker, range(8))), 1)
        self.assertEqual(snapshot(*self.args)["unknown_count"], 1)

    def test_overrun_after_dispatch_blocks_new_work(self):
        self.run_attempt(lambda: "ok", bound=10)
        result = settle(*self.args, "attempt", actual_fen=11, bill_id="bill", evidence_ref="test:bill")
        self.assertEqual(result["overrun_count"], 1)
        call = Mock()
        with self.assertRaises(ValueError):
            self.run_attempt(call, "second")
        call.assert_not_called()

    def test_invalid_database_no_callback(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("PRAGMA user_version=99")
        call = Mock()
        with self.assertRaises(ValueError):
            self.run_attempt(call)
        call.assert_not_called()


if __name__ == "__main__":
    unittest.main()
