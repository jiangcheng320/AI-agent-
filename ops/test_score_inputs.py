import importlib.util
from datetime import datetime, timedelta, timezone
from pathlib import Path
import unittest

spec = importlib.util.spec_from_file_location(
    "score_inputs", Path(__file__).resolve().parents[1] / "content_quality/score_inputs.py")
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)
NOW = datetime(2026, 12, 16, 10, tzinfo=timezone(timedelta(hours=8)))


class ScoreInputsTests(unittest.TestCase):
    def test_valid_heat(self):
        for value, expected in [(0, 0), (100, 100), ("100.5", 100.5)]:
            self.assertEqual(m.valid_heat(value), expected)

    def test_invalid_heat(self):
        for bad in (True, False, -1, "NaN", float("inf"), "-inf", 10**400, [], "bad"):
            with self.subTest(bad=type(bad).__name__):
                self.assertIsNone(m.valid_heat(bad))

    def test_valid_rank(self):
        self.assertEqual(m.valid_rank(1), 1)
        self.assertEqual(m.valid_rank(" 12 "), 12)

    def test_invalid_rank(self):
        for bad in (True, 0, -1, 1.5, 1.0, "1.5", "-2", float("inf"), "bad", []):
            self.assertIsNone(m.valid_rank(bad))

    def test_heat_fallback_and_bounds(self):
        self.assertEqual(m.heat_score("inf", 1)[0], 1)
        self.assertEqual(m.heat_score(None, -1)[0], 0)
        self.assertEqual(m.heat_score(None, 10**400)[0], 0)
        self.assertEqual(m.heat_score(0, 1)[0], 0)
        self.assertGreater(m.heat_score(100, None, 1000)[0], m.heat_score(10, None, 1000)[0])

    def test_invalid_batch_max_does_not_corrupt_heat(self):
        self.assertEqual(m.heat_score(100, None, float("inf")), m.heat_score(100, None))
        self.assertEqual(m.heat_score(100, None, -1), m.heat_score(100, None))

    def test_published_time_over_collection(self):
        self.assertEqual(m.freshness_score("2026-11-01T12:00:00+08:00", NOW.isoformat(), NOW, 7)[0], 0)

    def test_malformed_publication_does_not_fallback(self):
        for value in ("bad", "2026-12-16", False, " "):
            self.assertEqual(m.freshness_score(value, NOW.isoformat(), NOW, 7)[0], 0)

    def test_future_time_gets_no_bonus(self):
        self.assertEqual(m.freshness_score("2026-12-16T03:00:00Z", None, NOW, 7)[0], 0)

    def test_collection_fallback_and_missing_neutral(self):
        self.assertEqual(m.freshness_score("", "2026-12-16T02:00:00Z", NOW, 7)[0], 1)
        self.assertEqual(m.freshness_score(None, None, NOW, 7)[0], .5)

    def test_naive_shanghai_clock(self):
        self.assertEqual(m.freshness_score("2026-12-16T10:00:00", None, NOW.replace(tzinfo=None), 7)[0], 1)

    def test_invalid_stale_days(self):
        for value in (0, -1, True, None, 1.5):
            with self.assertRaises(ValueError):
                m.freshness_score(None, None, NOW, value)


if __name__ == "__main__":
    unittest.main()
