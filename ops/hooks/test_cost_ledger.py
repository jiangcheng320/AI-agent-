"""Offline cost-ledger safety regression; no provider or production access."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import requests
import capture_api as capture


class CostLedgerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "ledger.json"
        self.patch = patch.object(capture, "CAPTURE_PATH", self.path)
        self.patch.start()
        self.addCleanup(self.patch.stop)

    def test_missing_ledger_is_first_run(self):
        self.assertEqual(capture._load(), {"calls": []})

    def test_valid_history_preserved(self):
        doc = {"calls": [{"kind": "chat", "usage": {"prompt_tokens": 100}}]}
        capture._save(doc)
        self.assertEqual(capture._load(), doc)

    def test_invalid_history_never_becomes_empty(self):
        for raw in (b'{bad', b'\xff', b'[]', b'{}', b'{"calls":null}', b'{"calls":[1]}'):
            with self.subTest(raw=raw):
                self.path.write_bytes(raw)
                with self.assertRaises(capture.CostLedgerUnavailable):
                    capture._load()
                self.assertEqual(self.path.read_bytes(), raw)

    def test_permission_error_is_not_first_run(self):
        with patch.object(Path, "read_text", side_effect=PermissionError):
            with self.assertRaises(capture.CostLedgerUnavailable):
                capture._load()

    def test_corrupt_ledger_blocks_provider_before_send(self):
        self.path.write_text("not json")
        with patch.object(requests.Session, "post") as sender:
            capture.install()
            for suffix in ("chat/completions", "images/generations"):
                with self.subTest(suffix=suffix):
                    with self.assertRaises(capture.CostLedgerUnavailable):
                        requests.Session().post("https://example.invalid/" + suffix)
            sender.assert_not_called()
        self.assertEqual(self.path.read_text(), "not json")

    def test_atomic_replace_failure_preserves_previous_history(self):
        original = {"calls": [{"kind": "chat"}]}
        capture._save(original)
        before = self.path.read_bytes()
        with patch.object(capture.os, "replace", side_effect=OSError):
            with self.assertRaises(capture.CostLedgerUnavailable):
                capture._save({"calls": []})
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])

    def test_invalid_serialization_does_not_truncate(self):
        capture._save({"calls": []})
        before = self.path.read_bytes()
        with self.assertRaises(capture.CostLedgerUnavailable):
            capture._save({"calls": [object()]})
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])


if __name__ == "__main__":
    unittest.main()
