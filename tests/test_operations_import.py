import io
import json
import sqlite3
import unittest
from contextlib import closing, redirect_stdout, redirect_stderr
from pathlib import Path
from unittest.mock import patch

from ttauto.evidence_bundle import build
from ttauto.operations_history import list_bundles
from ttauto.operations_import import import_bundle, main, render_digest
from ttauto.operations_digest import digest
import test_operations_history


class ImportTests(unittest.TestCase):
    def setUp(self):
        self.fixture = test_operations_history.HistoryTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.root, self.db = self.fixture.root, self.fixture.db
        self.objects = self.root / "shared"
        self.objects.mkdir()

    def bundle(self, name="bundle", **kwargs):
        fb, mb, raw = self.fixture.bundle(**kwargs)
        manifest = json.loads(raw)
        index = dict(schema="evidence-files-v1", account_id=manifest["account_id"],
                     files=manifest["objects"], receipts=manifest["receipts"])
        dest = self.root / name
        build(fb, mb, json.dumps(index).encode(), self.fixture.objects, dest)
        return dest

    def save(self, bundle):
        return import_bundle(self.db, bundle, self.objects)

    def report(self, end="2026-12-15"):
        return digest(self.db, self.objects, "a", "2026-12-15", end, "+08:00")

    def test_two_bundles_share_objects_and_report(self):
        first = self.bundle()
        result = self.save(first)
        self.assertEqual(result["status"], "archived")
        second = self.bundle("second", day=16, prefix="next-")
        self.assertEqual(self.save(second)["status"], "archived")
        expected = {p.name: p.read_bytes() for bundle in (first, second) for p in (bundle / "objects").iterdir()}
        self.assertEqual({p.name: p.read_bytes() for p in self.objects.iterdir()}, expected)
        report = self.report("2026-12-16")
        self.assertEqual(report["declared_reconciled_net_fen"], 1800)
        self.assertIsNone(report["traffic"]["reads"]["continuous_supplied_work_delta"])
        self.assertIn("18.00 元", render_digest(report))
        self.assertIn("阅读连续增量：未知", render_digest(report))
        self.assertFalse(result["strategy_eligible"])

    def test_repeat_import(self):
        bundle = self.bundle()
        self.save(bundle)
        before = {p.name: p.read_bytes() for p in self.objects.iterdir()}
        self.assertEqual(self.save(bundle)["status"], "duplicate")
        self.assertEqual(len(list_bundles(self.db)), 1)
        self.assertEqual({p.name: p.read_bytes() for p in self.objects.iterdir()}, before)

    def test_corrupt_existing_object_not_replaced(self):
        bundle = self.bundle()
        victim = next((bundle / "objects").iterdir()).name
        (self.objects / victim).write_bytes(b"bad")
        with self.assertRaises(ValueError):
            self.save(bundle)
        self.assertEqual((self.objects / victim).read_bytes(), b"bad")
        self.assertEqual(len(list(self.objects.iterdir())), 1)
        self.assertEqual(list_bundles(self.db), [])

    def test_invalid_bundle_has_no_side_effects(self):
        bundle = self.bundle()
        next((bundle / "objects").iterdir()).unlink()
        with self.assertRaises(ValueError):
            self.save(bundle)
        self.assertEqual(list(self.objects.iterdir()), [])
        self.assertEqual(list_bundles(self.db), [])

    def test_unrelated_database_refused_before_copy(self):
        other = self.root / "other.sqlite"
        with closing(sqlite3.connect(other)) as db:
            db.execute("CREATE TABLE tasks(id TEXT)")
        before = other.read_bytes()
        with self.assertRaises(ValueError):
            import_bundle(other, self.bundle(), self.objects)
        self.assertEqual(other.read_bytes(), before)
        self.assertEqual(list(self.objects.iterdir()), [])

    def test_overlap_preserves_old_data(self):
        self.save(self.bundle())
        with self.assertRaisesRegex(ValueError, "overlapping"):
            self.save(self.bundle("changed", prefix="new-"))
        self.assertEqual(len(list_bundles(self.db)), 1)
        self.assertEqual(self.report()["declared_reconciled_net_fen"], 900)

    def test_copy_failure_leaves_no_archive_or_temp_file(self):
        bundle = self.bundle()
        with patch("ttauto.operations_import.os.link", side_effect=OSError("copy failed")):
            with self.assertRaises(OSError):
                self.save(bundle)
        self.assertEqual(list_bundles(self.db), [])
        self.assertEqual(list(self.objects.iterdir()), [])

    def test_missing_period_plain_report(self):
        self.save(self.bundle())
        text = render_digest(self.report("2026-12-16"))
        self.assertIn("归档期间：有缺口", text)
        self.assertIn("期间余额（未验证）：未知", text)
        self.assertIn("缺失区间数：1", text)

    def test_cli_and_read_only_report(self):
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(main(["import", str(self.db), str(self.bundle()), str(self.objects)]), 0)
        self.assertEqual(json.loads(out.getvalue())["status"], "archived")
        before = self.db.read_bytes()
        args = ["report", str(self.db), str(self.objects), "a", "2026-12-15", "2026-12-15", "+08:00"]
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(main(args), 0)
        self.assertIn("9.00 元", out.getvalue())
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(main(args + ["--json"]), 0)
        self.assertFalse(json.loads(out.getvalue())["strategy_eligible"])
        self.assertEqual(self.db.read_bytes(), before)
        with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()):
            self.assertEqual(main(args[:-1] + ["bad"]), 2)
        self.assertEqual(out.getvalue(), "")


if __name__ == "__main__":
    unittest.main()
