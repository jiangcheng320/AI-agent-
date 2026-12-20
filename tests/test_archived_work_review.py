import hashlib
import io
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing, redirect_stdout, redirect_stderr
from pathlib import Path

from ttauto.operations_history import initialize, archive
from ttauto.operations_archived_work_review import archived_work_review, main
from test_operations_work_review import inputs


def encode(value):
    return json.dumps(value, sort_keys=True).encode("utf-8")


class ArchivedWorkReviewTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = self.root / "history.sqlite"
        self.objects = self.root / "objects"
        self.objects.mkdir()
        initialize(self.db)

    def save(self, day=15):
        f, m = inputs()
        start = f"2026-12-{day:02d}"
        end = f"2026-12-{day+1:02d}"
        f.update(start=start, end=start)
        m.update(start=start + "T00:00:00+08:00", end=end + "T00:00:00+08:00")
        for r in f["records"]:
            r.update(date=start, record_id=start + r["record_id"])
        for i, r in enumerate(m["snapshots"]):
            r["observed_at"] = m["start"] if i % 2 == 0 else m["end"]
        objects, receipts = {}, {}
        def put(ref, data):
            digest = hashlib.sha256(data).hexdigest()
            (self.objects / digest).write_bytes(data)
            objects[ref] = digest
        for row in f["records"] + m["snapshots"] + list(f["coverage"].values()):
            ref = row["evidence_ref"]
            put(ref, ref.encode())
        for work, kind in (("a1", "article"), ("m1", "micro_post"), ("v1", "video")):
            ref = "receipt:" + work
            put(ref, encode(dict(schema="work-receipt-v1", account_id="a", remote_id=work,
                                 task_id="task-" + work, content_type=kind, status="PUBLISHED",
                                 dry_run=False, origin="platform_export", published_at="2026-12-14T08:00:00+08:00")))
            receipts[work] = ref
        fb, mb = encode(f), encode(m)
        manifest = dict(schema="operations-evidence-v1", account_id="a",
                        finance_sha256=hashlib.sha256(fb).hexdigest(), metrics_sha256=hashlib.sha256(mb).hexdigest(),
                        objects=objects, receipts=receipts)
        return archive(self.db, fb, mb, encode(manifest), self.objects)["bundle_id"], manifest

    def report(self, end="2026-12-15", account="a"):
        return archived_work_review(self.db, self.objects, account, "2026-12-15", end, "+08:00")

    def test_real_archive_and_read_only(self):
        bundle, manifest = self.save()
        before = self.db.read_bytes()
        r = self.report()
        self.assertTrue(r["archived_period_coverage_complete"])
        self.assertTrue(r["local_bundle_audit_passed"])
        self.assertFalse(r["action_authorized"])
        self.assertFalse(r["work_identity_verified"])
        p = r["period_reviews"][0]
        self.assertEqual(p["bundle_id"], bundle)
        self.assertEqual(p["review"]["negative_balance_review_order"], ["v1", "a1"])
        self.assertEqual(p["review"]["works"][0]["local_receipt"], {
            "status": "local_receipt_match", "evidence_ref": "receipt:a1",
            "sha256": manifest["objects"]["receipt:a1"]})
        self.assertEqual(self.db.read_bytes(), before)

    def test_multiple_periods_not_merged(self):
        a, _ = self.save()
        b, _ = self.save(16)
        r = self.report(end="2026-12-16")
        self.assertEqual([p["bundle_id"] for p in r["period_reviews"]], [a, b])
        self.assertTrue(r["archived_period_coverage_complete"])
        self.assertIsNone(r["cross_period_work_ranking"])

    def test_missing_period_not_zero(self):
        self.save()
        r = self.report(end="2026-12-16")
        self.assertFalse(r["archived_period_coverage_complete"])
        self.assertEqual(len(r["missing_intervals"]), 1)
        self.assertEqual(len(r["period_reviews"]), 1)

    def test_empty_account(self):
        self.save()
        r = self.report(account="b")
        self.assertEqual(r["period_reviews"], [])
        self.assertFalse(r["local_bundle_audit_passed"])

    def test_tampered_receipt_refused(self):
        _, m = self.save()
        (self.objects / m["objects"]["receipt:a1"]).write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError, "no longer consistent"):
            self.report()

    def test_tampered_report_refused(self):
        self.save()
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("UPDATE bundles SET report_json='{}'")
        with self.assertRaisesRegex(ValueError, "report or metadata mismatch"):
            self.report()

    def test_cli_exit_and_no_partial_output(self):
        self.save()
        argv = [str(self.db), str(self.objects), "a", "2026-12-15", "2026-12-16", "+08:00"]
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(main(argv), 1)
        self.assertFalse(json.loads(out.getvalue())["archived_period_coverage_complete"])
        with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()):
            self.assertEqual(main(argv[:-1] + ["bad"]), 2)
        self.assertEqual(out.getvalue(), "")


if __name__ == "__main__":
    unittest.main()
