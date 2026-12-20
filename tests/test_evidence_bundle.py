import io
import json
import unittest
from contextlib import redirect_stdout, redirect_stderr
from unittest.mock import patch

from ttauto.evidence_bundle import build, main
from ttauto.operations_history import archive
from ttauto.operations_digest import digest
import test_operations_history


class BundleTests(unittest.TestCase):
    def setUp(self):
        self.fixture = test_operations_history.HistoryTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.root = self.fixture.root
        self.source = self.fixture.objects
        self.dest = self.root / "bundle"
        self.fb, self.mb, raw = self.fixture.bundle()
        manifest = json.loads(raw)
        self.index = dict(schema="evidence-files-v1", account_id="a",
                          files=manifest["objects"], receipts=manifest["receipts"])

    def prepare(self):
        return build(self.fb, self.mb, json.dumps(self.index).encode(), self.source, self.dest)

    def test_end_to_end_archive_and_digest(self):
        result = self.prepare()
        self.assertFalse(result["strategy_eligible"])
        self.assertEqual((self.dest / "finance.json").read_bytes(), self.fb)
        self.assertEqual((self.dest / "metrics.json").read_bytes(), self.mb)
        self.assertEqual(json.loads((self.dest / "source_index.json").read_bytes()), self.index)
        for sha in self.index["files"].values():
            self.assertEqual((self.source / sha).read_bytes(), (self.dest / "objects" / sha).read_bytes())
        archive(self.fixture.db, self.fb, self.mb, (self.dest / "manifest.json").read_bytes(), self.dest / "objects")
        report = digest(self.fixture.db, self.dest / "objects", "a", "2026-12-15", "2026-12-15", "+08:00")
        self.assertEqual(report["declared_reconciled_net_fen"], 900)
        self.assertFalse(report["source_authenticity_verified"])

    def test_missing_or_extra_mapping(self):
        old = self.index["files"].pop("local:example")
        with self.assertRaises(ValueError):
            self.prepare()
        self.index["files"]["local:example"] = old
        self.index["files"]["unused"] = old
        with self.assertRaises(ValueError):
            self.prepare()
        self.assertFalse(self.dest.exists())

    def test_traversal_rejected(self):
        for name in ("../escape", "/absolute", "C:\\file", "a\\b", ".."):
            self.index["files"]["local:example"] = name
            with self.assertRaises(ValueError):
                self.prepare()
        self.assertFalse(self.dest.exists())

    def test_missing_file_cleans_staging(self):
        (self.source / self.index["files"]["local:example"]).unlink()
        with self.assertRaises(ValueError):
            self.prepare()
        self.assertFalse(self.dest.exists())
        self.assertEqual(list(self.root.glob(".evidence-*")), [])

    def test_bad_receipt_refused(self):
        ref = self.index["receipts"]["w1"]
        (self.source / self.index["files"][ref]).write_bytes(b"{}")
        with self.assertRaisesRegex(ValueError, "audit incomplete"):
            self.prepare()
        self.assertFalse(self.dest.exists())

    def test_existing_destination_preserved(self):
        self.dest.mkdir()
        marker = self.dest / "keep"
        marker.write_bytes(b"original")
        with self.assertRaises(FileExistsError):
            self.prepare()
        self.assertEqual(marker.read_bytes(), b"original")

    def test_size_limit(self):
        with patch("ttauto.evidence_bundle.MAX_TOTAL_BYTES", 1):
            with self.assertRaisesRegex(ValueError, "exceeds limit"):
                self.prepare()
        self.assertFalse(self.dest.exists())

    def test_bad_account_or_missing_receipt_mapping(self):
        self.index["account_id"] = "other"
        with self.assertRaises(ValueError):
            self.prepare()
        self.index["account_id"] = "a"
        del self.index["receipts"]["w1"]
        with self.assertRaises(ValueError):
            self.prepare()

    def test_cli(self):
        paths = [self.root / name for name in ("f.json", "m.json", "index.json")]
        for path, raw in zip(paths, (self.fb, self.mb, json.dumps(self.index).encode())):
            path.write_bytes(raw)
        argv = [str(p) for p in (*paths, self.source, self.dest)]
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(main(argv), 0)
        self.assertEqual(json.loads(out.getvalue())["status"], "prepared")
        with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()):
            self.assertEqual(main(argv), 2)
        self.assertEqual(out.getvalue(), "")


if __name__ == "__main__":
    unittest.main()
