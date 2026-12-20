"""Offline tests of the exact helper called by DailyRunner; no app import."""
import importlib.util
from pathlib import Path
import unittest

spec = importlib.util.spec_from_file_location(
    "fulfillment", Path(__file__).resolve().parents[1] / "ttauto/scheduler/fulfillment.py")
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


class FulfillmentTests(unittest.TestCase):
    def report(self, target, generated, ready):
        return module.fulfillment_summary({"micro_post": {
            "target": target, "done": generated, "publishable": ready}}, ["micro_post"])

    def test_failed_attempts_do_not_fill_generation_gap(self):
        result = self.report(2, 0, 0)
        self.assertEqual(result["micro_post"]["generation_shortfall"], 2)
        self.assertEqual(len(module.fulfillment_actions(result)), 2)

    def test_generated_but_not_ready(self):
        result = self.report(2, 2, 0)
        self.assertEqual(result["micro_post"]["generation_shortfall"], 0)
        self.assertEqual(result["micro_post"]["ready_now_shortfall"], 2)
        self.assertEqual(len(module.fulfillment_actions(result)), 1)
        self.assertIn("当前READY草稿缺额", module.fulfillment_actions(result)[0])

    def test_success(self):
        self.assertEqual(module.fulfillment_actions(self.report(2, 2, 2)), [])

    def test_excess_never_negative(self):
        row = self.report(2, 4, 3)["micro_post"]
        self.assertEqual((row["generation_shortfall"], row["ready_now_shortfall"]), (0, 0))

    def test_only_requested_formats(self):
        rows = {"article": {"target": 10, "done": 0, "publishable": 0},
                "micro_post": {"target": 2, "done": 1, "publishable": 1}}
        result = module.fulfillment_summary(rows, ["micro_post"])
        self.assertEqual(list(result), ["micro_post"])
        self.assertNotIn("article", str(module.fulfillment_actions(result)))

    def test_zero_target(self):
        self.assertEqual(module.fulfillment_actions(self.report(0, 0, 0)), [])


if __name__ == "__main__":
    unittest.main()
