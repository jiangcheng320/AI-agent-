import unittest
from types import SimpleNamespace
from candidate_order import rank_reviewed_candidates


def row(key, **kwargs):
    return dict(dict(task_id=key, eligible=True, d061_category="sports",
                     d061_scene="specific", body_len=100), **kwargs)


def result(key, score):
    return SimpleNamespace(task_id=key, score=score,
                           to_dict=lambda: {"task_id": key, "score": score})


class ReviewedRankingTests(unittest.TestCase):
    def rank(self, rows, scores):
        topics = {r["task_id"]: {"task_id": r["task_id"]} for r in rows}
        return rank_reviewed_candidates(rows, topics, lambda topics, now: scores, now="clock")

    def test_shared_score_orders_within_group(self):
        rows = [row("long", body_len=1000), row("short", body_len=10)]
        actual = self.rank(rows, [result("long", .2), result("short", .8)])
        self.assertEqual([r["task_id"] for r in actual], ["short", "long"])
        self.assertEqual(actual[0]["topic_score"], .8)
        self.assertNotIn("topic_score", rows[0])

    def test_preserve_category_and_scene_on_equal_score(self):
        rows = [row("travel", d061_category="travel"), row("generic", d061_scene="generic"), row("specific")]
        actual = self.rank(rows, [result("travel", .5), result("generic", .5), result("specific", .5)])
        self.assertEqual([r["task_id"] for r in actual], ["specific", "generic", "travel"])

    def test_legacy_tie_break(self):
        rows = [row("short", body_len=1), row("long", body_len=9)]
        actual = self.rank(rows, [result("short", .5), result("long", .5)])
        self.assertEqual([r["task_id"] for r in actual], ["long", "short"])

    def test_only_eligible_reaches_ranker(self):
        def ranker(topics, now):
            self.assertEqual(topics, [{"task_id": "yes"}])
            self.assertEqual(now, "clock")
            return [result("yes", .5)]
        rows = [row("no", eligible=False), row("string", eligible="true"), row("yes")]
        self.assertEqual(len(rank_reviewed_candidates(rows, {"yes": {"task_id": "yes"}}, ranker, now="clock")), 1)

    def test_empty_does_not_invoke_ranker(self):
        self.assertEqual(rank_reviewed_candidates([], {}, None, now="clock"), [])

    def test_missing_or_mismatched_topic(self):
        for topics in ({}, {"a": {"task_id": "b"}}):
            with self.assertRaises(ValueError):
                rank_reviewed_candidates([row("a")], topics, None, now="clock")

    def test_duplicate_eligible_id(self):
        with self.assertRaises(ValueError):
            self.rank([row("a"), row("a")], [result("a", .5)])

    def test_inconsistent_ranker_results(self):
        for scores in ([], [result("b", .5)], [result("a", .5), result("a", .8)]):
            with self.assertRaises(ValueError):
                self.rank([row("a")], scores)

    def test_invalid_score(self):
        for score in (float("nan"), float("inf"), -1, 1.1, True, "0.5"):
            with self.assertRaises(ValueError):
                self.rank([row("a")], [result("a", score)])

    def test_ranker_failure_propagates(self):
        def bad(*args, **kwargs):
            raise RuntimeError("ranker failed")
        with self.assertRaises(RuntimeError):
            rank_reviewed_candidates([row("a")], {"a": {"task_id": "a"}}, bad, now="clock")


if __name__ == "__main__":
    unittest.main()
