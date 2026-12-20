import copy
import hashlib
import json
import unittest

from ttauto.operations_strategy import strategy_preview
import test_operations_archived_trends
from test_operations_trends import period
from test_operations_archived_trends import encode


class StrategyTests(unittest.TestCase):
    def setUp(self):
        f = test_operations_archived_trends.ArchivedTrendsTests()
        f.setUp()
        self.addCleanup(f.doCleanups)
        self.f = f
        self.plan = {"schema": "strategy-preview-input-v1", "account_id": "a", "daily_target": 5,
                     "baseline": {"article": 2, "micro_post": 2, "video": 1},
                     "floors": {"article": 1, "micro_post": 1, "video": 0},
                     "ceilings": {"article": 3, "micro_post": 3, "video": 2},
                     "unit_cost_bound_fen": {"article": 20, "micro_post": 10, "video": 30},
                     "remaining_budget_fen": 100}

    def populate(self, receiver="micro_post"):
        for day in (15, 16, 17):
            fb, mb, manifest = self.f.bundle(day, day)
            f, m, manifest = json.loads(fb), json.loads(mb), json.loads(manifest)
            # w1..w3 positive and increasing; v1..v3 negative each period.
            donor = "article" if receiver != "article" else "micro_post"
            extra = period(day, -day, works=("v1", "v2", "v3"))
            f["records"].extend(extra["finance"]["records"][:-1])
            for row in m["snapshots"]:
                row["content_type"] = receiver
            for row in extra["metrics"]["snapshots"]:
                row["content_type"] = donor
                m["snapshots"].append(row)
            for work, kind in [(w, receiver) for w in ("w1", "w2", "w3")] + [(w, donor) for w in ("v1", "v2", "v3")]:
                ref = "receipt:" + work
                raw = encode(dict(schema="work-receipt-v1", account_id="a", remote_id=work,
                                  task_id="task-" + work, content_type=kind, status="PUBLISHED",
                                  dry_run=False, origin="platform_export", published_at="2026-12-14T08:00:00+08:00"))
                digest = hashlib.sha256(raw).hexdigest()
                (self.f.f.objects / digest).write_bytes(raw)
                manifest["objects"][ref] = digest
                manifest["receipts"][work] = ref
            for row in extra["finance"]["records"][:-1]:
                ref = row["evidence_ref"]
                raw = ref.encode()
                digest = hashlib.sha256(raw).hexdigest()
                (self.f.f.objects / digest).write_bytes(raw)
                manifest["objects"][ref] = digest
            fb, mb = encode(f), encode(m)
            manifest.update(finance_sha256=hashlib.sha256(fb).hexdigest(), metrics_sha256=hashlib.sha256(mb).hexdigest())
            self.f.f.save((fb, mb, encode(manifest)))

    def preview(self):
        return strategy_preview(self.f.f.db, self.f.f.objects, "a", "2026-12-15", "2026-12-17", "+08:00", self.plan)

    def test_actual_archive_transfer_and_read_only(self):
        self.populate()
        before = self.f.f.db.read_bytes()
        plan = copy.deepcopy(self.plan)
        result = self.preview()
        self.assertEqual(result["transfer"], {"from": "article", "to": "micro_post", "units": 1})
        self.assertEqual(result["proposed"], {"article": 1, "micro_post": 3, "video": 1})
        self.assertEqual(result["declared_cost_bound_before_fen"], 90)
        self.assertEqual(result["declared_cost_bound_after_fen"], 80)
        self.assertFalse(result["action_authorized"])
        self.assertFalse(result["cost_bounds_verified"])
        self.assertEqual(result, self.preview())
        self.assertEqual(self.plan, plan)
        self.assertEqual(self.f.f.db.read_bytes(), before)

    def test_unknown_cost_or_budget(self):
        self.populate()
        self.plan["unit_cost_bound_fen"]["video"] = None
        result = self.preview()
        self.assertEqual(result["proposed"], self.plan["baseline"])
        self.assertIsNone(result["declared_cost_bound_after_fen"])
        self.plan["unit_cost_bound_fen"]["video"] = 30
        self.plan["remaining_budget_fen"] = None
        self.assertIn("cost_or_budget_unknown", self.preview()["limitations"])

    def test_baseline_over_budget(self):
        self.populate()
        self.plan["remaining_budget_fen"] = 89
        self.assertIn("baseline_exceeds_declared_budget", self.preview()["limitations"])
        self.assertIsNone(self.preview()["transfer"])

    def test_cost_increase_refused(self):
        self.populate()
        self.plan["unit_cost_bound_fen"]["micro_post"] = 21
        self.plan["remaining_budget_fen"] = 200
        self.assertIsNone(self.preview()["transfer"])

    def test_bounds(self):
        self.populate()
        self.plan["floors"]["article"] = 2
        self.assertIsNone(self.preview()["transfer"])
        self.plan["floors"]["article"] = 1
        self.plan["ceilings"]["micro_post"] = 2
        self.assertIsNone(self.preview()["transfer"])

    def test_video_cannot_increase(self):
        self.populate(receiver="video")
        self.plan["unit_cost_bound_fen"]["video"] = 1
        self.assertIsNone(self.preview()["transfer"])

    def test_gap_no_transfer(self):
        self.f.save(16, 1)
        result = self.preview()
        self.assertIn("archive_coverage_incomplete", result["limitations"])
        self.assertEqual(result["review_signals"], [])
        self.assertIsNone(result["transfer"])

    def test_invalid_plan(self):
        original = copy.deepcopy(self.plan)
        for field, value in (("daily_target", 4), ("remaining_budget_fen", True), ("account_id", "b"),
                             ("baseline", {"article": True, "micro_post": 3, "video": 1}),
                             ("ceilings", {"article": 1, "micro_post": 3, "video": 2})):
            self.plan = dict(original, **{field: value})
            with self.subTest(field=field), self.assertRaises(ValueError):
                self.preview()


if __name__ == "__main__":
    unittest.main()
