"""Isolated regression tests for the actual scheduler cap resolver."""
import importlib.util
from pathlib import Path
import unittest

spec = importlib.util.spec_from_file_location(
    "run_limits", Path(__file__).resolve().parents[1] / "ttauto/scheduler/run_limits.py")
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
limit = module.effective_run_limit


class RunLimitTests(unittest.TestCase):
    def test_default_cap(self):
        self.assertEqual(limit(15), 15)

    def test_lower_override(self):
        self.assertEqual(limit(15, 3), 3)

    def test_higher_override_cannot_raise_cap(self):
        self.assertEqual(limit(10, 100), 10)

    def test_equal_override(self):
        self.assertEqual(limit(10, 10), 10)

    def test_zero_caps(self):
        self.assertEqual(limit(0, 5), 0)
        self.assertEqual(limit(5, 0), 0)
        self.assertEqual(limit(0), 0)

    def test_invalid_configured(self):
        for bad in (None, True, False, -1, 1.5, "10", float("nan")):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                limit(bad, 1)

    def test_invalid_requested(self):
        for bad in (True, False, -1, 1.5, "10", float("inf")):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                limit(10, bad)


if __name__ == "__main__":
    unittest.main()
