import io
import json
import sqlite3
import unittest
from contextlib import closing, redirect_stdout, redirect_stderr

from ttauto.operations_backup import copy_archive, verify_backup, main
from ttauto.operations_digest import digest
import test_operations_import


class BackupTests(unittest.TestCase):
    def setUp(self):
        self.fixture = test_operations_import.ImportTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.root, self.db, self.objects = self.fixture.root, self.fixture.db, self.fixture.objects
        self.dest = self.root / "backup"

    def save(self):
        self.fixture.save(self.fixture.bundle())

    def copy(self):
        return copy_archive(self.db, self.objects, self.dest)

    def test_backup_restore_and_digest(self):
        self.save()
        self.fixture.save(self.fixture.bundle("second", day=16, prefix="next-"))
        before = self.db.read_bytes()
        expected = self.fixture.report("2026-12-16")
        result = self.copy()
        self.assertEqual(result["bundle_count"], 2)
        self.assertEqual(result["bill_count"], 10)
        self.assertFalse(result["strategy_eligible"])
        self.assertEqual(self.db.read_bytes(), before)
        restored = self.root / "restored"
        with redirect_stdout(io.StringIO()):
            self.assertEqual(main(["restore", str(self.dest), str(restored)]), 0)
        actual = digest(restored / "history.sqlite", restored / "objects", "a", "2026-12-15", "2026-12-16", "+08:00")
        self.assertEqual(actual, expected)
        self.assertEqual(verify_backup(restored), result)

    def test_empty_archive(self):
        result = self.copy()
        self.assertEqual(result["bundle_count"], 0)
        self.assertEqual(result["required_object_count"], 0)
        self.assertEqual(verify_backup(self.dest), result)

    def test_existing_destination_not_replaced(self):
        self.dest.mkdir()
        marker = self.dest / "keep"
        marker.write_bytes(b"keep")
        with self.assertRaises(FileExistsError):
            self.copy()
        self.assertEqual(marker.read_bytes(), b"keep")

    def test_missing_evidence_refuses_backup(self):
        self.save()
        next(self.objects.iterdir()).unlink()
        with self.assertRaisesRegex(ValueError, "evidence incomplete"):
            self.copy()
        self.assertFalse(self.dest.exists())
        self.assertFalse(list(self.root.glob(".operations-copy-*")))

    def test_corrupt_backup_refuses_restore(self):
        self.save()
        self.copy()
        next((self.dest / "objects").iterdir()).write_bytes(b"bad")
        restored = self.root / "restored"
        with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()):
            self.assertEqual(main(["restore", str(self.dest), str(restored)]), 2)
        self.assertFalse(restored.exists())
        self.assertEqual(out.getvalue(), "")

    def test_report_tamper(self):
        self.save()
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("UPDATE bundles SET report_json='{}'")
        with self.assertRaisesRegex(ValueError, "metadata or report mismatch"):
            self.copy()
        self.assertFalse(self.dest.exists())

    def test_missing_bill_index(self):
        self.save()
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("DELETE FROM bill_keys")
        with self.assertRaisesRegex(ValueError, "bill index mismatch"):
            self.copy()

    def test_wrong_bill_association(self):
        self.save()
        self.fixture.save(self.fixture.bundle("second", day=16, prefix="next-"))
        with closing(sqlite3.connect(self.db)) as db, db:
            bundle_id = db.execute("SELECT bundle_id FROM bundles ORDER BY start_at DESC LIMIT 1").fetchone()[0]
            db.execute("UPDATE bill_keys SET bundle_id=? WHERE record_id='r1'", (bundle_id,))
        with self.assertRaisesRegex(ValueError, "bill association mismatch"):
            self.copy()

    def test_unreferenced_object_not_copied(self):
        self.save()
        (self.objects / "orphan").write_bytes(b"orphan")
        self.copy()
        self.assertFalse((self.dest / "objects" / "orphan").exists())
        (self.dest / "objects" / "extra").write_bytes(b"extra")
        with self.assertRaisesRegex(ValueError, "inventory mismatch"):
            verify_backup(self.dest)

    def test_cli_and_unrelated_db(self):
        self.save()
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(main(["backup", str(self.db), str(self.objects), str(self.dest)]), 0)
        self.assertEqual(json.loads(out.getvalue())["bundle_count"], 1)
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(main(["verify", str(self.dest)]), 0)
        self.assertFalse(json.loads(out.getvalue())["source_authenticity_verified"])
        other = self.root / "other.sqlite"
        with closing(sqlite3.connect(other)) as db:
            db.execute("CREATE TABLE tasks(id TEXT)")
        with self.assertRaisesRegex(ValueError, "not an initialized"):
            copy_archive(other, self.objects, self.root / "other-backup")


if __name__ == "__main__":
    unittest.main()
