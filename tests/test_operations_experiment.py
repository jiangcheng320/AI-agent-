import json
import sqlite3
import unittest
from contextlib import closing

from ttauto.operations_experiment import initialize, register, review
import test_operations_strategy


class ExperimentTests(unittest.TestCase):
    def setUp(self):
        fixture = test_operations_strategy.StrategyTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.f = fixture
        self.f.populate()
        self.archive = fixture.f.f.db
        self.objects = fixture.f.f.objects
        self.db = self.archive.parent / "proposals.sqlite"
        initialize(self.db)

    def register(self):
        return register(self.db, self.archive, self.objects, "a", "2026-12-15", "2026-12-17", "+08:00", self.f.plan)

    def observe(self, proposal):
        return review(self.db, self.archive, self.objects, proposal["proposal_id"])

    def test_register_idempotent_and_read_only_archive(self):
        before = self.archive.read_bytes()
        proposal = self.register()
        self.assertEqual(proposal, self.register())
        self.assertEqual(proposal["observation_start"], "2026-12-18")
        self.assertEqual(proposal["observation_end"], "2026-12-20")
        self.assertFalse(proposal["implementation_verified"])
        self.assertEqual(self.archive.read_bytes(), before)
        with self.assertRaises(FileExistsError):
            initialize(self.db)

    def test_overlapping_proposal_refused(self):
        self.register()
        self.f.plan["remaining_budget_fen"] = 101
        with self.assertRaisesRegex(ValueError, "overlapping"):
            self.register()

    def test_missing_followup_not_zero(self):
        proposal = self.register()
        self.f.f.save(18, 10)
        result = self.observe(proposal)
        self.assertEqual(result["signal"], "INSUFFICIENT_OBSERVATION")
        self.assertIsNone(result["observation_declared_account_net_fen"])
        self.assertIsNone(result["observed_change_fen"])
        self.assertFalse(result["action_authorized"])

    def test_actual_followup_nondeclining_not_causal(self):
        proposal = self.register()
        for day in (18, 19, 20):
            self.f.f.save(day, 100)
        before = self.db.read_bytes(), self.archive.read_bytes()
        result = self.observe(proposal)
        self.assertEqual(result["baseline_declared_account_net_fen"], -60)
        self.assertEqual(result["observation_declared_account_net_fen"], 840)
        self.assertEqual(result["observed_change_fen"], 900)
        self.assertEqual(result["signal"], "REVIEW_NONDECLINING_BALANCE")
        self.assertFalse(result["causal_effect_verified"])
        self.assertFalse(result["implementation_verified"])
        self.assertEqual(result, self.observe(proposal))
        self.assertEqual((self.db.read_bytes(), self.archive.read_bytes()), before)

    def test_negative_followup_review_stop(self):
        proposal = self.register()
        for day in (18, 19, 20):
            self.f.f.save(day, -100)
        result = self.observe(proposal)
        self.assertEqual(result["signal"], "REVIEW_STOP")
        self.assertFalse(result["action_authorized"])

    def test_tampered_registry_refused(self):
        proposal = self.register()
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("UPDATE proposals SET document='{}'")
        with self.assertRaisesRegex(ValueError, "integrity"):
            self.observe(proposal)

    def test_no_transfer_no_registration(self):
        self.f.plan["remaining_budget_fen"] = None
        with self.assertRaisesRegex(ValueError, "no eligible"):
            self.register()
        with closing(sqlite3.connect(self.db)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM proposals").fetchone()[0], 0)

    def test_reaudit_baseline(self):
        proposal = self.register()
        with closing(sqlite3.connect(self.archive)) as db, db:
            db.execute("UPDATE bundles SET report_json='{}' WHERE start_at LIKE '2026-12-15%'")
        with self.assertRaisesRegex(ValueError, "report or metadata mismatch"):
            self.observe(proposal)


if __name__ == "__main__":
    unittest.main()
