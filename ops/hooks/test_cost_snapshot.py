"""Offline regression for cost reporting and admission; no network or live paths."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from cost_snapshot import cost_stop_required, estimated_cost_delta, read_cost_snapshot


class CostSnapshotTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "ledger.json"
        self.compute = Mock(return_value={"total_yuan": 1.25, "cap_yuan": 8.0,
                                          "cost_complete": True, "unknown_cost_calls": 0,
                                          "remaining_yuan": 6.75})

    def write(self, doc):
        self.path.write_text(json.dumps(doc), encoding="utf-8")

    def test_missing_is_unknown_not_free(self):
        result = read_cost_snapshot(self.path, self.compute)
        self.assertEqual(result["cost_status"], "MISSING_LEDGER")
        self.assertIsNone(result["total_yuan"])
        self.assertTrue(cost_stop_required(result))
        self.compute.assert_not_called()
        self.assertFalse(self.path.exists())

    def test_corrupt_is_unknown_and_unchanged(self):
        self.path.write_bytes(b"{broken")
        result = read_cost_snapshot(self.path, self.compute)
        self.assertEqual(result["cost_status"], "UNREADABLE_LEDGER")
        self.assertTrue(cost_stop_required(result))
        self.assertEqual(self.path.read_bytes(), b"{broken")

    def test_permission_error_is_not_zero(self):
        with patch.object(Path, "read_text", side_effect=PermissionError):
            result = read_cost_snapshot(self.path, self.compute)
        self.assertIsNone(result["total_yuan"])
        self.assertTrue(cost_stop_required(result))

    def test_bad_structure_rejected(self):
        for doc in ([], {}, {"calls": None}, {"calls": [1]}):
            with self.subTest(doc=doc):
                self.write(doc)
                self.assertEqual(read_cost_snapshot(self.path, self.compute)["cost_status"], "INVALID_LEDGER")
        self.compute.assert_not_called()

    def test_cached_cost_ignored_and_no_write(self):
        doc = {"calls": [{"kind": "chat"}], "spend": {"total_yuan": 0}}
        self.write(doc)
        before = self.path.read_bytes()
        result = read_cost_snapshot(self.path, self.compute)
        self.compute.assert_called_once_with(doc)
        self.assertEqual(result["total_yuan"], 1.25)
        self.assertEqual(result["cost_status"], "ESTIMATED")
        self.assertFalse(cost_stop_required(result))
        self.assertEqual(self.path.read_bytes(), before)

    def test_pending_hides_total_but_preserves_known_subtotal(self):
        self.write({"calls": [{"cost_pending": True}]})
        self.compute.return_value.update(cost_complete=False, unknown_cost_calls=1)
        result = read_cost_snapshot(self.path, self.compute)
        self.assertIsNone(result["total_yuan"])
        self.assertEqual(result["known_estimated_yuan"], 1.25)
        self.assertEqual(result["unknown_cost_calls"], 1)
        self.assertTrue(cost_stop_required(result))

    def test_valid_empty_ledger_can_be_zero(self):
        self.write({"calls": []})
        self.compute.return_value.update(total_yuan=0)
        result = read_cost_snapshot(self.path, self.compute)
        self.assertEqual(result["total_yuan"], 0)
        self.assertFalse(cost_stop_required(result))

    def test_invalid_estimates_fail_closed(self):
        self.write({"calls": []})
        for field, value in (("total_yuan", -1), ("total_yuan", float("nan")),
                             ("cap_yuan", float("inf")), ("unknown_cost_calls", True),
                             ("cost_complete", "true"), ("unknown_cost_calls", 1)):
            with self.subTest(field=field, value=value):
                original = self.compute.return_value.copy()
                self.compute.return_value[field] = value
                self.assertTrue(cost_stop_required(read_cost_snapshot(self.path, self.compute)))
                self.compute.return_value = original

    def test_compute_exception_fails_closed(self):
        self.write({"calls": []})
        self.compute.side_effect = OverflowError
        self.assertEqual(read_cost_snapshot(self.path, self.compute)["cost_status"], "INVALID_ESTIMATE")

    def test_exhausted_budget_stops(self):
        self.write({"calls": []})
        self.compute.return_value.update(total_yuan=9)
        result = read_cost_snapshot(self.path, self.compute)
        self.assertEqual(result["remaining_yuan"], 0)
        self.assertTrue(cost_stop_required(result))

    def test_delta_never_assumes_zero_for_missing(self):
        self.assertEqual(estimated_cost_delta(1.25, 1.5), 0.25)
        self.assertEqual(estimated_cost_delta(0, 0), 0)
        for a, b in ((None, 1), (1, None), (2, 1), (-1, 2), (0, float("inf")), (True, 1)):
            self.assertIsNone(estimated_cost_delta(a, b))

    def test_invalid_snapshot_not_admitted(self):
        for snapshot in ({}, {"cost_complete": True}, {"cost_complete": True, "remaining_yuan": "8"}):
            self.assertTrue(cost_stop_required(snapshot))


if __name__ == "__main__":
    unittest.main()
