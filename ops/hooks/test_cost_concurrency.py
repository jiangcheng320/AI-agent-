"""Offline shared-ledger lock tests; subprocesses never send HTTP."""
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import requests
import capture_api as capture


class CostConcurrencyTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "ledger.json"
        for key, value in (("CAPTURE_PATH", self.path), ("COST_CAP", 8.0), ("RESERVE_CHAT", 0.5)):
            p = patch.object(capture, key, value)
            p.start()
            self.addCleanup(p.stop)
        self.sender = Mock(return_value=Mock(status_code=200, json=Mock(return_value={
            "usage": {"prompt_tokens": 1, "completion_tokens": 2}})))
        p = patch.object(requests.Session, "post", self.sender)
        p.start()
        self.addCleanup(p.stop)
        capture.install()

    def child(self, code):
        env = dict(os.environ, TTAUTO_API_CAPTURE=str(self.path), TTAUTO_COST_CAP_YUAN="8",
                   TTAUTO_RESERVE_CHAT_YUAN="0.5")
        result = subprocess.run([sys.executable, "-c", code], cwd=Path(capture.__file__).parent,
                                env=env, capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip()

    def test_same_process_contention_refuses_before_send(self):
        with capture._ledger_lock():
            with self.assertRaises(capture.CostLedgerUnavailable):
                requests.Session().post("https://example.invalid/chat/completions")
        self.sender.assert_not_called()
        self.assertFalse(self.path.exists())

    def test_cross_process_contention_refuses_before_send(self):
        with capture._ledger_lock():
            output = self.child('''import capture_api as c
import requests
from unittest.mock import patch
with patch.object(requests.Session, "post") as sender:
    c.install()
    try:
        requests.Session().post("https://example.invalid/chat/completions")
    except c.CostLedgerUnavailable:
        sender.assert_not_called()
        print("BLOCKED")
    else:
        raise AssertionError("contention not blocked")
''')
        self.assertEqual(output, "BLOCKED")
        self.assertFalse(self.path.exists())

    def test_crashed_process_releases_os_lock(self):
        self.child('''import capture_api as c
import os
with c._ledger_lock():
    os._exit(0)
''')
        lock_path = self.path.with_name(self.path.name + ".lock")
        self.assertTrue(lock_path.is_file())
        with capture._ledger_lock():
            capture._save({"calls": []})
        self.assertEqual(capture._load(), {"calls": []})

    def test_pending_blocks_other_paid_process_but_preserves_other_records(self):
        def send(*args, **kwargs):
            output = self.child('''import capture_api as c
import requests
from unittest.mock import Mock, patch
with patch.object(requests.Session, "post", return_value=Mock(status_code=200, json=Mock(return_value={}))) as sender:
    c.install()
    try:
        requests.Session().post("https://example.invalid/chat/completions")
    except c.CostLedgerUnavailable:
        sender.assert_not_called()
    else:
        raise AssertionError("unresolved paid request not blocked")
    requests.Session().post("https://example.invalid/other")
    assert sender.call_count == 1
    print("PRESERVED")
''')
            self.assertEqual(output, "PRESERVED")
            return self.sender.return_value
        self.sender.side_effect = send
        requests.Session().post("https://example.invalid/chat/completions")
        doc = capture._load()
        self.assertEqual([r["kind"] for r in doc["calls"]], ["chat", "unknown"])
        self.assertTrue(doc["spend"]["cost_complete"])
        self.assertEqual(doc["spend"]["prompt_tokens"], 1)
        self.assertEqual(self.sender.call_count, 1)

    def test_lock_open_failure_refuses_before_send(self):
        with patch.object(Path, "open", side_effect=PermissionError):
            with self.assertRaises(capture.CostLedgerUnavailable):
                requests.Session().post("https://example.invalid/chat/completions")
        self.sender.assert_not_called()


if __name__ == "__main__":
    unittest.main()
