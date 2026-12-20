import hashlib
import io
import json
import sqlite3
import unittest
from contextlib import closing, redirect_stdout, redirect_stderr

from ttauto.operations_digest import digest, main
import test_operations_history


class DigestTests(unittest.TestCase):
    def setUp(self):
        self.fixture = test_operations_history.HistoryTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.db, self.objects = self.fixture.db, self.fixture.objects

    def save(self, *args, **kwargs):
        return self.fixture.save(self.fixture.bundle(*args, **kwargs))

    def report(self, start="2026-12-15", end="2026-12-15", account="a"):
        return digest(self.db, self.objects, account, start, end, "+08:00")

    def test_single_day_and_read_only(self):
        self.save()
        before = self.db.read_bytes()
        r = self.report()
        self.assertTrue(r["archived_period_coverage_complete"])
        self.assertEqual(r["declared_reconciled_net_fen"], 900)
        self.assertEqual(r["traffic"]["reads"]["continuous_supplied_work_delta"], 240)
        self.assertFalse(r["strategy_eligible"])
        self.assertEqual(self.db.read_bytes(), before)

    def test_missing_day_not_zero(self):
        self.save()
        r = self.report(end="2026-12-16")
        self.assertEqual(len(r["missing_intervals"]), 1)
        self.assertIsNone(r["declared_reconciled_net_fen"])
        self.assertEqual(r["declared_finance_subtotals"]["revenue"]["actual_fen"], 1500)
        self.assertIsNone(r["traffic"]["reads"]["continuous_supplied_work_delta"])

    def test_empty_account_not_zero(self):
        self.save()
        r = self.report(account="b")
        self.assertIsNone(r["declared_finance_subtotals"]["cost"]["actual_fen"])
        self.assertIsNone(r["declared_reconciled_net_fen"])
        self.assertEqual(r["bundle_ids"], [])

    def test_adjacent_counter_conflict(self):
        self.save()
        self.save(day=16, prefix="next-")
        r = self.report(end="2026-12-16")
        self.assertTrue(r["archived_period_coverage_complete"])
        self.assertEqual(r["declared_reconciled_net_fen"], 1800)
        self.assertEqual(r["traffic"]["reads"]["known_period_subtotal"], 480)
        self.assertIsNone(r["traffic"]["reads"]["continuous_supplied_work_delta"])
        self.assertTrue(any(i["metric"] == "reads" for i in r["boundary_issues"]))

    def test_adjacent_continuous_counters(self):
        self.save()
        fb, mb, manifest = self.fixture.bundle(day=16, prefix="next-")
        m = json.loads(mb)
        for record, count in zip(m["snapshots"], (140, 160, 210, 240)):
            record["cumulative"]["reads"] = count
        mb = json.dumps(m, sort_keys=True).encode("utf-8")
        manifest = json.loads(manifest)
        manifest["metrics_sha256"] = hashlib.sha256(mb).hexdigest()
        self.fixture.save((fb, mb, json.dumps(manifest, sort_keys=True).encode("utf-8")))
        r = self.report(end="2026-12-16")
        self.assertEqual(r["traffic"]["reads"]["continuous_supplied_work_delta"], 290)
        self.assertTrue(r["traffic"]["reads"]["continuous_for_supplied_works"])

    def test_incomplete_finance_does_not_become_profit(self):
        fb, mb, manifest = self.fixture.bundle()
        f = json.loads(fb)
        f["coverage"]["cost"]["complete"] = False
        fb = json.dumps(f, sort_keys=True).encode("utf-8")
        manifest = json.loads(manifest)
        manifest["finance_sha256"] = hashlib.sha256(fb).hexdigest()
        self.fixture.save((fb, mb, json.dumps(manifest, sort_keys=True).encode("utf-8")))
        r = self.report()
        self.assertTrue(r["archived_period_coverage_complete"])
        self.assertIsNone(r["declared_reconciled_net_fen"])

    def test_tampered_stored_report(self):
        self.save()
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("UPDATE bundles SET report_json='{}'")
        with self.assertRaisesRegex(ValueError, "report or metadata mismatch"):
            self.report()

    def test_tampered_input_bytes(self):
        self.save()
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("UPDATE bundles SET finance=?", (b"{}",))
        with self.assertRaisesRegex(ValueError, "digest mismatch"):
            self.report()

    def test_missing_external_evidence(self):
        bundle = self.fixture.bundle()
        self.fixture.save(bundle)
        manifest = json.loads(bundle[2])
        (self.objects / manifest["objects"]["local:example"]).unlink()
        with self.assertRaisesRegex(ValueError, "no longer consistent"):
            self.report()

    def test_cli_empty_and_invalid(self):
        argv = [str(self.db), str(self.objects), "a", "2026-12-15", "2026-12-15", "+08:00"]
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(main(argv), 1)
        self.assertFalse(json.loads(out.getvalue())["archived_period_coverage_complete"])
        with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()):
            self.assertEqual(main(argv[:-1] + ["bad"]), 2)
        self.assertEqual(out.getvalue(), "")


