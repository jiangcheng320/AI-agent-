import unittest
from datetime import datetime, timedelta, timezone

from candidate_order import RANKING_SCOPE, validate_candidate_pack

NOW = datetime(2026, 12, 16, 2, 0, tzinfo=timezone.utc)


def pack():
    return {"clock": NOW.isoformat(), "ranking_policy": "v2-012", "ranking_scope": RANKING_SCOPE,
            "total": 2, "eligible": 1,
            "candidates": [{"task_id": "a", "eligible": True, "status": "COLLECTED"}],
            "excluded": [{"task_id": "b", "eligible": False}]}


class CandidatePackTests(unittest.TestCase):
    def test_fresh_and_empty(self):
        p = pack()
        self.assertEqual(validate_candidate_pack(p, now=NOW), p["candidates"])
        p.update(total=0, eligible=0, candidates=[], excluded=[])
        self.assertEqual(validate_candidate_pack(p, now=NOW), [])

    def test_freshness_and_offset(self):
        p = pack()
        p["clock"] = (NOW - timedelta(minutes=15)).astimezone(timezone(timedelta(hours=8))).isoformat()
        self.assertEqual(len(validate_candidate_pack(p, now=NOW)), 1)
        for dt in (NOW - timedelta(minutes=15, seconds=1), NOW + timedelta(seconds=1)):
            p["clock"] = dt.isoformat()
            with self.assertRaises(ValueError):
                validate_candidate_pack(p, now=NOW)

    def test_bad_clock(self):
        for clock in (None, "bad", "2026-12-16", "2026-12-16T02:00:00"):
            p = pack()
            p["clock"] = clock
            with self.assertRaises(ValueError):
                validate_candidate_pack(p, now=NOW)

    def test_wrong_policy_or_scope(self):
        for k in ("ranking_policy", "ranking_scope"):
            p = pack()
            p[k] = "old"
            with self.assertRaises(ValueError):
                validate_candidate_pack(p, now=NOW)

    def test_inconsistent_counts(self):
        for change in ({"total": 3}, {"eligible": True}, {"excluded": None}, {"candidates": {}}, {"total": 2001}):
            p = pack()
            p.update(change)
            with self.assertRaises(ValueError):
                validate_candidate_pack(p, now=NOW)

    def test_duplicate_across_and_within_groups(self):
        p = pack()
        p["excluded"][0]["task_id"] = "a"
        with self.assertRaises(ValueError):
            validate_candidate_pack(p, now=NOW)
        p = pack()
        p["candidates"].append(dict(p["candidates"][0]))
        p.update(total=3, eligible=2)
        with self.assertRaises(ValueError):
            validate_candidate_pack(p, now=NOW)

    def test_ineligible_and_invalid_status(self):
        for change in ({"eligible": "true"}, {"eligible": False}, {"status": "READY"}, {"task_id": ""}, {"task_id": " a"}):
            p = pack()
            p["candidates"][0].update(change)
            with self.assertRaises(ValueError):
                validate_candidate_pack(p, now=NOW)


if __name__ == "__main__":
    unittest.main()
