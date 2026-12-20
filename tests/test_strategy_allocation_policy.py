"""Offline policy selection tests; archived accounting evidence is a fixture."""
import copy
import unittest
from unittest.mock import patch

from ttauto import operations_strategy as strategy


class AllocationPolicyTests(unittest.TestCase):
    def setUp(self):
        self.plan = {
            "schema": "strategy-preview-input-v1", "account_id": "a", "daily_target": 5,
            "baseline": {"article": 2, "micro_post": 2, "video": 1},
            "floors": {"article": 1, "micro_post": 1, "video": 0},
            "ceilings": {"article": 3, "micro_post": 3, "video": 2},
            "unit_cost_bound_fen": {"article": 20, "micro_post": 10, "video": 30},
            "remaining_budget_fen": 100,
            "allocation_policy": "max_declared_cost_saving_v1",
        }
        self.signals = {"article": "REVIEW_PERSISTENT_NEGATIVE_BALANCE",
                        "micro_post": "REVIEW_POSITIVE_IMPROVING_BALANCE",
                        "video": "REVIEW_PERSISTENT_NEGATIVE_BALANCE"}
        self.limited = set()

    def preview(self):
        source = {"bundle_ids": ["fixture"], "trend_report": {
            "by_content_type": [{"label": [kind], "signal": signal,
                                 "limitations": ["fixture limitation"] if kind in self.limited else []}
                                for kind, signal in self.signals.items()],
            "by_category": [], "by_type_and_category": []}}
        original = copy.deepcopy(self.plan)
        with patch.object(strategy, "archived_trends", return_value=source):
            result = strategy.strategy_preview(None, None, "a", "2026-12-15", "2026-12-17", "+08:00", self.plan)
        self.assertEqual(original, self.plan)
        self.assertFalse(result["action_authorized"])
        self.assertFalse(result["applied"])
        self.assertFalse(result["cost_bounds_verified"])
        return result

    def test_max_saving_beats_first_donor(self):
        result = self.preview()
        self.assertEqual(result["transfer"], {"from": "video", "to": "micro_post", "units": 1})
        self.assertEqual(result["declared_cost_bound_after_fen"], 70)
        self.assertEqual(sum(result["proposed"].values()), 5)

    def test_legacy_replay_unchanged(self):
        self.plan.pop("allocation_policy")
        result = self.preview()
        self.assertEqual(result["transfer"], {"from": "article", "to": "micro_post", "units": 1})
        self.assertEqual(result["declared_cost_bound_after_fen"], 80)
        self.assertNotIn("allocation_policy", result)

    def test_max_saving_receiver(self):
        self.signals["article"] = "REVIEW_POSITIVE_IMPROVING_BALANCE"
        result = self.preview()
        self.assertEqual(result["transfer"]["to"], "micro_post")
        self.assertEqual(result["declared_cost_bound_after_fen"], 70)

    def test_tie_retains_old_order(self):
        self.plan["unit_cost_bound_fen"]["video"] = 20
        self.assertEqual(self.preview()["transfer"]["from"], "article")

    def test_constraints_and_incomplete_signal(self):
        self.limited.add("video")
        self.assertEqual(self.preview()["transfer"]["from"], "article")
        self.plan["floors"]["article"] = 2
        self.assertIsNone(self.preview()["transfer"])

    def test_unknown_policy_refused(self):
        for value in (None, False, "unknown", []):
            self.plan["allocation_policy"] = value
            with self.assertRaises(ValueError):
                self.preview()

    def test_unknown_cost_and_budget_still_block(self):
        self.plan["unit_cost_bound_fen"]["video"] = None
        self.assertIsNone(self.preview()["transfer"])
        self.plan["unit_cost_bound_fen"]["video"] = 30
        self.plan["remaining_budget_fen"] = 89
        self.assertIsNone(self.preview()["transfer"])

    def test_video_receiver_still_blocked(self):
        self.signals["video"] = "REVIEW_POSITIVE_IMPROVING_BALANCE"
        self.signals["micro_post"] = "REVIEW_PERSISTENT_NEGATIVE_BALANCE"
        self.plan["unit_cost_bound_fen"]["video"] = 1
        self.assertIsNone(self.preview()["transfer"])


if __name__ == "__main__":
    unittest.main()
