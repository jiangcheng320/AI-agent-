import copy
import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ttauto.operations_history import initialize, archive
from ttauto.operations_strategy import strategy_preview, DIAGNOSED_POLICY
from ttauto import operations_strategy as module
from test_archived_work_review import encode
from test_operations_work_review import inputs


class DiagnosedAllocationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = self.root / "history.sqlite"
        self.objects = self.root / "objects"
        self.objects.mkdir()
        initialize(self.db)
        self.plan = {"schema": "strategy-preview-input-v1", "account_id": "a", "daily_target": 5,
                     "baseline": {"article": 2, "micro_post": 2, "video": 1},
                     "floors": {"article": 1, "micro_post": 1, "video": 0},
                     "ceilings": {"article": 3, "micro_post": 3, "video": 2},
                     "unit_cost_bound_fen": {"article": 20, "micro_post": 10, "video": 30},
                     "remaining_budget_fen": 100, "allocation_policy": DIAGNOSED_POLICY}

    def save(self, day, changed=False, negative_receiver=False):
        f, m = inputs()
        start = f"2026-12-{day:02d}"
        end = f"2026-12-{day+1:02d}"
        f.update(start=start, end=start)
        m.update(start=start + "T00:00:00+08:00", end=end + "T00:00:00+08:00")
        old_bills, old_snapshots = f["records"], m["snapshots"]
        f["records"], m["snapshots"] = [], []
        objects, receipts = {}, {}
        def put(ref, data):
            digest = hashlib.sha256(data).hexdigest()
            (self.objects / digest).write_bytes(data)
            objects[ref] = digest
        for index in range(3):
            for bill in old_bills:
                row = dict(bill, work_id=bill["work_id"] + str(index), date=start,
                           record_id=start + bill["record_id"] + str(index))
                row["evidence_ref"] = row["record_id"]
                if bill["work_id"] == "m1" and bill["kind"] == "revenue":
                    row["amount_fen"] = 0 if negative_receiver and index == 0 else 500 + day * 10
                f["records"].append(row)
            for i, obs in enumerate(old_snapshots):
                row = dict(obs, work_id=obs["work_id"] + str(index),
                           observed_at=m["start"] if i % 2 == 0 else m["end"],
                           evidence_ref=start + obs["evidence_ref"] + str(index))
                m["snapshots"].append(row)
            for prefix, kind in (("a1", "article"), ("m1", "micro_post"), ("v1", "video")):
                work = prefix + str(index)
                ref = "receipt:" + work
                put(ref, encode(dict(schema="work-receipt-v1", account_id="a", remote_id=work,
                                     task_id="changed-" + work if changed and prefix == "v1" and index == 0 else "task-" + work,
                                     content_type=kind, status="PUBLISHED", dry_run=False,
                                     origin="platform_export", published_at="2026-12-14T08:00:00+08:00")))
                receipts[work] = ref
        for row in f["records"] + m["snapshots"] + list(f["coverage"].values()):
            ref = row["evidence_ref"]
            put(ref, ref.encode())
        fb, mb = encode(f), encode(m)
        manifest = dict(schema="operations-evidence-v1", account_id="a",
                        finance_sha256=hashlib.sha256(fb).hexdigest(), metrics_sha256=hashlib.sha256(mb).hexdigest(),
                        objects=objects, receipts=receipts)
        archive(self.db, fb, mb, encode(manifest), self.objects)

    def populate(self, **kw):
        for day in (15, 16, 17):
            self.save(day, changed=kw.get("changed", False) and day == 16,
                      negative_receiver=kw.get("negative_receiver", False))

    def preview(self):
        before = self.db.read_bytes(), copy.deepcopy(self.plan)
        result = strategy_preview(self.db, self.objects, "a", "2026-12-15", "2026-12-17", "+08:00", self.plan)
        self.assertEqual(before, (self.db.read_bytes(), self.plan))
        self.assertFalse(result["action_authorized"])
        self.assertFalse(result["applied"])
        return result

    def test_actual_archive_max_saving(self):
        self.populate()
        r = self.preview()
        self.assertEqual(r["transfer"], {"from": "video", "to": "micro_post", "units": 1})
        self.assertEqual(r["declared_cost_bound_after_fen"], 70)
        self.assertEqual(r["cohort_checks"]["video"], "LOCAL_WORK_DIAGNOSIS_CONSISTENT")
        self.assertEqual(len(r["work_diagnosis_sha256"]), 64)
        self.assertEqual(r, self.preview())

    def test_changed_receipt_falls_back_to_comparable_donor(self):
        self.populate(changed=True)
        r = self.preview()
        self.assertEqual(r["cohort_checks"]["video"], "WORK_DIAGNOSIS_INCOMPLETE")
        self.assertEqual(r["transfer"]["from"], "article")

    def test_aggregate_positive_receiver_with_negative_work_blocks(self):
        self.populate(negative_receiver=True)
        r = self.preview()
        self.assertEqual(r["cohort_checks"]["micro_post"], "RECEIVER_HAS_NEGATIVE_WORK_PERIOD")
        self.assertIsNone(r["transfer"])

    def test_legacy_outputs_have_no_new_fields(self):
        self.populate(changed=True)
        self.plan.pop("allocation_policy")
        r = self.preview()
        self.assertEqual(r["transfer"]["from"], "article")
        self.assertNotIn("cohort_checks", r)
        self.assertNotIn("work_diagnosis_sha256", r)
        self.plan["allocation_policy"] = "max_declared_cost_saving_v1"
        self.assertEqual(self.preview()["transfer"]["from"], "video")

    def test_gap_and_budget_still_block(self):
        self.save(15)
        self.save(17)
        self.assertIsNone(self.preview()["transfer"])
        self.save(16)
        self.plan["remaining_budget_fen"] = 89
        self.assertIsNone(self.preview()["transfer"])

    def test_archive_selection_change_refused(self):
        self.populate()
        actual = module.diagnose_works(self.db, self.objects, "a", "2026-12-15", "2026-12-17", "+08:00")
        actual["bundle_ids"][0] = "changed"
        with patch.object(module, "diagnose_works", return_value=actual), self.assertRaisesRegex(ValueError, "selection changed"):
            self.preview()


if __name__ == "__main__":
    unittest.main()
