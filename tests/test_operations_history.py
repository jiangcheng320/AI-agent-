import hashlib
import io
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing, redirect_stdout, redirect_stderr
from pathlib import Path

from ttauto.operations_history import initialize, archive, list_bundles, main
from test_operations import inputs


def encode(value):
    return json.dumps(value, sort_keys=True).encode("utf-8")


class HistoryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = self.root / "history.sqlite"
        self.objects = self.root / "objects"
        self.objects.mkdir()
        initialize(self.db)

    def bundle(self, day=15, prefix="", account="a", offset="+08:00"):
        f, m = inputs()
        start = f"2026-12-{day:02d}"
        end = f"2026-12-{day+1:02d}"
        f.update(start=start, end=start, account_id=account, accounting_offset=offset)
        m.update(start=start + "T00:00:00" + offset, end=end + "T00:00:00" + offset, account_id=account)
        for record in f["records"]:
            record.update(date=start, account_id=account, record_id=prefix + record["record_id"])
        for i, record in enumerate(m["snapshots"]):
            record.update(account_id=account, observed_at=m["start"] if i % 2 == 0 else m["end"])
        refs = {row["evidence_ref"] for row in f["records"] + m["snapshots"]}
        refs.update(row["evidence_ref"] for row in f["coverage"].values())
        objects, receipts = {}, {}
        def put(ref, data):
            digest = hashlib.sha256(data).hexdigest()
            (self.objects / digest).write_bytes(data)
            objects[ref] = digest
        for ref in refs:
            put(ref, ref.encode())
        for work in ("w1", "w2"):
            ref = "receipt:" + work
            put(ref, encode(dict(schema="work-receipt-v1", account_id=account, remote_id=work,
                                 task_id="task-" + work, content_type="micro_post", status="PUBLISHED",
                                 dry_run=False, origin="platform_export", published_at="2026-12-14T08:00:00+08:00")))
            receipts[work] = ref
        fb, mb = encode(f), encode(m)
        manifest = dict(schema="operations-evidence-v1", account_id=account,
                        finance_sha256=hashlib.sha256(fb).hexdigest(), metrics_sha256=hashlib.sha256(mb).hexdigest(),
                        objects=objects, receipts=receipts)
        return fb, mb, encode(manifest)

    def save(self, bundle):
        return archive(self.db, *bundle, self.objects)

    def test_persist_original_bytes_and_unverified_report(self):
        bundle = self.bundle()
        result = self.save(bundle)
        self.assertEqual(result["status"], "archived")
        with closing(sqlite3.connect(self.db)) as db:
            row = db.execute("SELECT finance,metrics,manifest,report_json FROM bundles").fetchone()
            self.assertEqual(row[:3], bundle)
            self.assertFalse(json.loads(row[3])["strategy_eligible"])
            self.assertEqual(db.execute("SELECT count(*) FROM bill_keys").fetchone()[0], 5)
        self.assertEqual(len(list_bundles(self.db)), 1)

    def test_repeat_is_idempotent(self):
        bundle = self.bundle()
        first, second = self.save(bundle), self.save(bundle)
        self.assertEqual(second, dict(status="duplicate", bundle_id=first["bundle_id"]))
        self.assertEqual(len(list_bundles(self.db)), 1)

    def test_changed_same_period_refused(self):
        self.save(self.bundle())
        with self.assertRaisesRegex(ValueError, "overlapping"):
            self.save(self.bundle(prefix="new-"))
        self.assertEqual(len(list_bundles(self.db)), 1)

    def test_adjacent_period_allowed(self):
        self.save(self.bundle())
        self.save(self.bundle(day=16, prefix="next-"))
        self.assertEqual(len(list_bundles(self.db)), 2)

    def test_cross_period_bill_reuse_refused(self):
        self.save(self.bundle())
        with self.assertRaisesRegex(ValueError, "already archived"):
            self.save(self.bundle(day=16))
        with closing(sqlite3.connect(self.db)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM bill_keys").fetchone()[0], 5)
        self.assertEqual(len(list_bundles(self.db)), 1)

    def test_account_namespace(self):
        self.save(self.bundle())
        self.save(self.bundle(account="b"))
        self.assertEqual(len(list_bundles(self.db)), 2)

    def test_offset_change_refused(self):
        self.save(self.bundle())
        with self.assertRaisesRegex(ValueError, "offset changed"):
            self.save(self.bundle(day=16, prefix="next-", offset="+07:00"))

    def test_missing_evidence_refused(self):
        bundle = self.bundle()
        manifest = json.loads(bundle[2])
        (self.objects / manifest["objects"]["local:example"]).unlink()
        with self.assertRaisesRegex(ValueError, "audit incomplete"):
            self.save(bundle)
        self.assertEqual(list_bundles(self.db), [])

    def test_existing_database_not_replaced(self):
        other = self.root / "other.db"
        with closing(sqlite3.connect(other)) as db:
            db.execute("CREATE TABLE tasks(id TEXT)")
        before = other.read_bytes()
        with self.assertRaises(FileExistsError):
            initialize(other)
        with self.assertRaisesRegex(ValueError, "not an initialized"):
            archive(other, *self.bundle(), self.objects)
        self.assertEqual(other.read_bytes(), before)

    def test_cli_and_missing_archive(self):
        paths = [self.root / name for name in ("finance.json", "metrics.json", "manifest.json")]
        for path, data in zip(paths, self.bundle()):
            path.write_bytes(data)
        argv = ["import", str(self.db), *(str(p) for p in paths), str(self.objects)]
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(main(argv), 0)
        self.assertEqual(json.loads(out.getvalue())["status"], "archived")
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(main(["list", str(self.db)]), 0)
        self.assertEqual(len(json.loads(out.getvalue())), 1)
        missing = self.root / "missing.db"
        with redirect_stderr(io.StringIO()):
            self.assertEqual(main(["list", str(missing)]), 2)
        self.assertFalse(missing.exists())


if __name__ == "__main__":
    unittest.main()
