"""Offline regression for unknown charges and durable pre-send intent."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import requests
import capture_api as capture


class CostUncertaintyTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "ledger.json"
        for key, value in (("CAPTURE_PATH", self.path), ("COST_CAP", 8.0), ("RESERVE_CHAT", 0.5)):
            p = patch.object(capture, key, value)
            p.start()
            self.addCleanup(p.stop)
        self.sender = Mock()
        p = patch.object(requests.Session, "post", self.sender)
        p.start()
        self.addCleanup(p.stop)
        capture.install()

    def post(self, kind="chat/completions"):
        return requests.Session().post("https://example.invalid/" + kind)

    def response(self, data, status=200):
        self.sender.return_value = Mock(status_code=status, json=Mock(return_value=data))

    def assert_unresolved(self):
        spend = capture.compute_spend(capture._load())
        self.assertFalse(spend["cost_complete"])
        self.assertEqual(spend["unknown_cost_calls"], 1)
        self.assertEqual(spend["remaining_yuan"], 0)
        with self.assertRaises(capture.CostLedgerUnavailable):
            self.post()
        self.assertEqual(self.sender.call_count, 1)

    def test_valid_zero_and_aliases(self):
        self.response({"usage": {"prompt_tokens": 0, "output_tokens": 100}})
        self.post()
        spend = capture.compute_spend(capture._load())
        self.assertTrue(spend["cost_complete"])
        self.assertEqual(spend["total_yuan"], 0.003)
        self.assertEqual(len(capture._load()["calls"]), 1)

    def test_intent_written_before_network(self):
        self.response({"usage": {"prompt_tokens": 1, "completion_tokens": 2}})
        def send(*args, **kwargs):
            entry = capture._load()["calls"][0]
            self.assertTrue(entry["cost_pending"])
            self.assertFalse(capture.compute_spend(capture._load())["cost_complete"])
            return self.sender.return_value
        self.sender.side_effect = send
        self.post()
        self.assertTrue(capture.compute_spend(capture._load())["cost_complete"])

    def test_missing_usage_blocks_next_call(self):
        self.response({})
        with self.assertRaises(capture.CostLedgerUnavailable):
            self.post()
        self.assert_unresolved()

    def test_negative_and_invalid_usage(self):
        for value in (-1, True, 1.5, "2", None):
            with self.subTest(value=value):
                spend = capture.compute_spend({"calls": [{"kind": "chat", "http_status": 200, "usage": {"prompt_tokens": value, "completion_tokens": 2}}]})
                self.assertFalse(spend["cost_complete"])
                self.assertEqual(spend["remaining_yuan"], 0)

    def test_conflicting_alias_is_unknown(self):
        self.response({"usage": {"prompt_tokens": 0, "input_tokens": 3, "completion_tokens": 2}})
        with self.assertRaises(capture.CostLedgerUnavailable):
            self.post()
        self.assert_unresolved()

    def test_network_error_leaves_pending(self):
        self.sender.side_effect = requests.Timeout("mock timeout")
        with self.assertRaises(capture.CostLedgerUnavailable):
            self.post()
        self.assertTrue(capture._load()["calls"][0]["cost_pending"])
        self.assert_unresolved()

    def test_failed_http_is_not_free(self):
        self.response({"error": {"code": "mock"}}, 500)
        with self.assertRaises(capture.CostLedgerUnavailable):
            self.post()
        self.assert_unresolved()

    def test_missing_images_is_unknown(self):
        self.response({"data": []})
        with self.assertRaises(capture.CostLedgerUnavailable):
            self.post("images/generations")
        self.assert_unresolved()

    def test_successful_images_known_estimate(self):
        self.response({"data": [{}, {}]})
        self.post("images/generations")
        spend = capture.compute_spend(capture._load())
        self.assertTrue(spend["cost_complete"])
        self.assertEqual(spend["total_yuan"], 0.24)

    def test_final_save_failure_leaves_pending(self):
        self.response({"usage": {"prompt_tokens": 1, "completion_tokens": 2}})
        save = capture._save
        def fail_final(doc):
            if not doc["calls"][0].get("cost_pending"):
                raise capture.CostLedgerUnavailable("mock write failure")
            save(doc)
        with patch.object(capture, "_save", side_effect=fail_final):
            with self.assertRaises(capture.CostLedgerUnavailable):
                self.post()
        self.assertTrue(capture._load()["calls"][0]["cost_pending"])
        self.assert_unresolved()

    def test_pre_send_save_failure_prevents_send(self):
        with patch.object(capture, "_save", side_effect=capture.CostLedgerUnavailable):
            with self.assertRaises(capture.CostLedgerUnavailable):
                self.post()
        self.sender.assert_not_called()

    def test_blocked_request_not_unknown(self):
        with patch.object(capture, "COST_CAP", 0):
            with self.assertRaises(capture.CostCapExceeded):
                self.post()
        self.sender.assert_not_called()
        self.assertTrue(capture.compute_spend(capture._load())["cost_complete"])

    def test_invalid_budget_prevents_send(self):
        for value in (float("nan"), float("inf"), -1):
            with patch.object(capture, "COST_CAP", value):
                with self.assertRaises(capture.CostLedgerUnavailable):
                    self.post()
        self.sender.assert_not_called()


if __name__ == "__main__":
    unittest.main()
