import hashlib
import io
import json
import sqlite3
import unittest
from contextlib import closing, redirect_stdout, redirect_stderr

from ttauto.operations_archived_trends import archived_trends, main
import test_operations_history
from test_operations_trends import period


def encode(value):
    return json.dumps(value, sort_keys=True).encode("utf-8")


class ArchivedTrendsTests(unittest.TestCase):
    def setUp(self):
        fixture = test_operations_history.HistoryTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.f = fixture

    def bundle(self, day, amount, *, category=True, wrong_identity=False):
        entry = period(day, amount)
        f, m = entry["finance"], entry["metrics"]
        objects, receipts = {}, {}
        def put(ref, raw):
            digest = hashlib.sha256(raw).hexdigest()
            (self.f.objects / digest).write_bytes(raw)
            objects[ref] = digest
        refs = {r["evidence_ref"] for r in f["records"] + m["snapshots"]}
        refs.update(r["evidence_ref"] for r in f["coverage"].values())
        for ref in refs:
            put(ref, ref.encode())
        for work in ("w1", "w2", "w3"):
            ref = "receipt:" + work
            put(ref, encode(dict(schema="work-receipt-v1", account_id="a", remote_id=work,
                                 task_id="task-" + work, content_type="micro_post", status="PUBLISHED",
                                 dry_run=False, origin="platform_export", published_at="2026-12-14T08:00:00+08:00")))
            receipts[work] = ref
            if category:
                put("category:" + work, encode(dict(schema="work-category-evidence-v1", account_id="a",
                                                    work_id="wrong" if wrong_identity else work, category="科技")))
        fb, mb = encode(f), encode(m)
        manifest = dict(schema="operations-evidence-v1", account_id="a", finance_sha256=hashlib.sha256(fb).hexdigest(),
                        metrics_sha256=hashlib.sha256(mb).hexdigest(), objects=objects, receipts=receipts)
        return fb, mb, encode(manifest)

    def save(self, day, amount, **kwargs):
        return self.f.save(self.bundle(day, amount, **kwargs))

    def report(self, start="2026-12-15", end="2026-12-17", account="a"):
        return archived_trends(self.f.db, self.f.objects, account, start, end, "+08:00")

    def test_real_archive_to_trend_and_read_only(self):
        ids = [self.save(day, n)["bundle_id"] for day, n in ((15, 10), (16, 20), (17, 30))]
        before = self.f.db.read_bytes()
        result = self.report()
        self.assertTrue(result["archived_period_coverage_complete"])
        self.assertEqual(result["bundle_ids"], ids)
        trend = result["trend_report"]
        self.assertEqual(trend["by_category"][0]["signal"], "REVIEW_POSITIVE_IMPROVING_BALANCE")
        self.assertEqual(trend["periods"][0]["bundle_id"], ids[0])
        self.assertEqual(len(trend["periods"][0]["category_evidence"]), 3)
        self.assertFalse(result["action_authorized"])
        self.assertEqual(self.f.db.read_bytes(), before)

    def test_gap_and_empty_range_no_signals(self):
        self.save(16, 1)
        for result in (self.report(), self.report(account="b")):
            self.assertFalse(result["archived_period_coverage_complete"])
            self.assertIsNone(result["trend_report"])
            self.assertTrue(result["missing_intervals"])

    def test_missing_category_remains_unknown(self):
        for day in (15, 16, 17):
            self.save(day, day, category=False)
        trend = self.report()["trend_report"]
        self.assertEqual(trend["by_category"][0]["signal"], "INSUFFICIENT_COMPARABLE_DATA")
        self.assertIn("unclassified_segment", trend["by_category"][0]["limitations"])
        self.assertEqual(trend["by_content_type"][0]["signal"], "REVIEW_POSITIVE_IMPROVING_BALANCE")

    def test_tampered_category_object(self):
        bundle = self.bundle(15, 1)
        self.f.save(bundle)
        manifest = json.loads(bundle[2])
        (self.f.objects / manifest["objects"]["category:w1"]).write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError, "category evidence digest"):
            self.report(end="2026-12-15")

    def test_wrong_category_identity(self):
        self.save(15, 1, wrong_identity=True)
        with self.assertRaisesRegex(ValueError, "category evidence identity"):
            self.report(end="2026-12-15")

    def test_tampered_original_evidence(self):
        bundle = self.bundle(15, 1)
        self.f.save(bundle)
        manifest = json.loads(bundle[2])
        (self.f.objects / manifest["objects"]["local:example"]).unlink()
        with self.assertRaisesRegex(ValueError, "no longer consistent"):
            self.report(end="2026-12-15")

    def test_tampered_report(self):
        self.save(15, 1)
        with closing(sqlite3.connect(self.f.db)) as conn, conn:
            conn.execute("UPDATE bundles SET report_json='{}'")
        with self.assertRaisesRegex(ValueError, "report or metadata mismatch"):
            self.report(end="2026-12-15")

    def test_cli_empty_and_complete(self):
        argv = [str(self.f.db), str(self.f.objects), "a", "2026-12-15", "2026-12-15", "+08:00"]
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(main(argv), 1)
        self.assertIsNone(json.loads(out.getvalue())["trend_report"])
        self.save(15, 1)
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(main(argv), 0)
        self.assertTrue(json.loads(out.getvalue())["archived_period_coverage_complete"])
        with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()):
            self.assertEqual(main(argv[:-1] + ["bad"]), 2)
        self.assertEqual(out.getvalue(), "")


if __name__ == "__main__":
    unittest.main()
