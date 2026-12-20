import unittest
from candidate_order import order_eligible


def candidate(task_id, published_at="2026-12-16T10:00:00+08:00", **changes):
    row = dict(task_id=task_id, published_at=published_at, eligible=True,
               d061_category="sports", d061_scene="specific", body_len=100)
    row.update(changes)
    return row


def ids(rows):
    return [row["task_id"] for row in order_eligible(rows)]


class CandidateOrderTests(unittest.TestCase):
    def test_newest_first_across_offsets(self):
        self.assertEqual(ids([candidate("a", "2026-12-16T10:00:00+08:00"),
                              candidate("b", "2026-12-16T03:00:00Z")]), ["b", "a"])

    def test_naive_shanghai_and_equal_instants(self):
        self.assertEqual(ids([candidate("b", "2026-12-16T10:00:00"),
                              candidate("a", "2026-12-16T02:00:00Z")]), ["a", "b"])

    def test_bad_dates_last(self):
        rows = [candidate("a", "bad"), candidate("b", None),
                candidate("c", "2026-12-16"), candidate("d")]
        self.assertEqual(ids(rows), ["d", "a", "b", "c"])

    def test_preserve_category_scene_body_priorities(self):
        rows = [candidate("travel", d061_category="travel"),
                candidate("generic", d061_scene="generic", body_len=9999),
                candidate("short", body_len=1), candidate("long", body_len=1000)]
        self.assertEqual(ids(rows), ["long", "short", "generic", "travel"])

    def test_never_rank_ineligible(self):
        rows = [candidate("false", eligible=False), candidate("string", eligible="true"),
                candidate("missing"), candidate("true")]
        del rows[2]["eligible"]
        self.assertEqual(ids(rows), ["true"])

    def test_invalid_body_length(self):
        self.assertEqual(ids([candidate("a", body_len="999"), candidate("b", body_len=1)]), ["b", "a"])

    def test_does_not_mutate_input(self):
        rows = [candidate("b"), candidate("a")]
        before = [dict(row) for row in rows]
        self.assertEqual(ids(rows), ["a", "b"])
        self.assertEqual(rows, before)

    def test_empty(self):
        self.assertEqual(order_eligible([]), [])


if __name__ == "__main__":
    unittest.main()
