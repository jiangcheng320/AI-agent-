import hashlib
import io
import json
import unittest
from contextlib import redirect_stdout, redirect_stderr
from unittest.mock import patch

from ttauto.operations_work_diagnosis import diagnose_works, main
import test_archived_work_review as fixture


class WorkDiagnosisTests(unittest.TestCase):
    def setUp(self):
        self.f = fixture.ArchivedWorkReviewTests()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)

    def save(self, day, edit=None, receipt_change=False):
        original = fixture.inputs
        def modified():
            f, m = original()
            if edit:
                edit(f, m)
            return f, m
        # Change the supplied evidence bytes before the real archive audits them.
        original_archive = fixture.archive
        def store(path, fb, mb, manifest_bytes, objects):
            if receipt_change:
                manifest = json.loads(manifest_bytes)
                ref = "receipt:a1"
                receipt = json.loads((objects / manifest["objects"][ref]).read_bytes())
                receipt["task_id"] = "changed-task"
                raw = fixture.encode(receipt)
                digest = hashlib.sha256(raw).hexdigest()
                (objects / digest).write_bytes(raw)
                manifest["objects"][ref] = digest
                manifest_bytes = fixture.encode(manifest)
            return original_archive(path, fb, mb, manifest_bytes, objects)
        with patch.object(fixture, "inputs", modified), patch.object(fixture, "archive", store):
            self.f.save(day)

    def report(self, end="2026-12-17"):
        return diagnose_works(self.f.db, self.f.objects, "a", "2026-12-15", end, "+08:00")

    def test_three_periods_persistent_negative(self):
        for day in (15, 16, 17):
            self.save(day)
        before = self.f.db.read_bytes()
        r = self.report()
        self.assertEqual(r["persistent_negative_review_order"], ["v1", "a1"])
        rows = {w["work_id"]: w for w in r["works"]}
        self.assertEqual(rows["v1"]["declared_attributed_balance_fen"], -1200)
        self.assertIn("REVIEW_SETTLEMENT_OR_MONETIZATION_WITH_RECORDED_COST", rows["v1"]["review_checks"])
        self.assertEqual(rows["m1"]["signal"], "OBSERVE_NO_PERSISTENT_NEGATIVE_BALANCE")
        self.assertFalse(r["action_authorized"])
        self.assertFalse(r["traffic_continuity_verified"])
        self.assertEqual(self.f.db.read_bytes(), before)

    def test_gap_and_short_history(self):
        self.save(15)
        self.save(17)
        r = self.report()
        self.assertEqual(r["persistent_negative_review_order"], [])
        self.assertIn("incomplete_period_coverage", r["limitations"])
        self.assertIn("too_few_periods", r["limitations"])

    def test_receipt_change_refuses_work_comparison(self):
        self.save(15)
        self.save(16, receipt_change=True)
        self.save(17)
        r = self.report()
        self.assertEqual(r["persistent_negative_review_order"], ["v1"])
        self.assertIn("work_receipt_or_type_changed", r["works"][0]["limitations"])

    def test_unknown_cost_blocks_diagnosis(self):
        self.save(15)
        self.save(16, lambda f, m: f["records"][1].update(state="unknown", amount_fen=None))
        self.save(17)
        r = self.report()
        self.assertEqual(r["persistent_negative_review_order"], [])
        self.assertTrue(all(w["declared_attributed_balance_fen"] is None for w in r["works"]))

    def test_one_positive_period_not_persistent(self):
        self.save(15)
        self.save(16, lambda f, m: f["records"][0].update(amount_fen=900))
        self.save(17)
        self.assertEqual(self.report()["persistent_negative_review_order"], ["v1"])

    def test_zero_traffic_review_not_causal(self):
        def zero(f, m):
            m["snapshots"][1]["cumulative"]["reads"] = 10
        for day in (15, 16, 17):
            self.save(day, zero)
        r = self.report()
        self.assertIn("REVIEW_ZERO_OBSERVED_TRAFFIC", r["works"][0]["review_checks"])
        self.assertFalse(r["causal_effect_verified"])

    def test_cli_missing_and_tamper(self):
        self.save(15)
        argv = [str(self.f.db), str(self.f.objects), "a", "2026-12-15", "2026-12-17", "+08:00"]
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(main(argv), 1)
        self.assertEqual(json.loads(out.getvalue())["persistent_negative_review_order"], [])
        for obj in self.f.objects.iterdir():
            obj.write_bytes(b"damaged")
        with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()):
            self.assertEqual(main(argv), 2)
        self.assertEqual(out.getvalue(), "")


if __name__ == "__main__":
    unittest.main()
