import unittest
from types import SimpleNamespace

from candidate_order import rank_reviewed_candidates


def row(key, category='sports', scene='specific', **kwargs):
    return dict(dict(task_id=key, eligible=True, d061_category=category,
                     d061_scene=scene, body_len=100,
                     published_at='2026-12-16T10:00:00+08:00'), **kwargs)


def run(rows, scores):
    def ranker(topics, *, now):
        return [SimpleNamespace(task_id=t['task_id'], score=scores[t['task_id']],
                                to_dict=lambda: {}) for t in topics]
    topics = {r['task_id']: {'task_id': r['task_id']} for r in rows}
    return [r['task_id'] for r in rank_reviewed_candidates(rows, topics, ranker, now='clock')]


class CrossDomainTests(unittest.TestCase):
    def test_high_score_beats_fixed_category(self):
        rows = [row('sports'), row('travel', 'travel'), row('tech', 'technology')]
        self.assertEqual(run(rows, {'sports': .1, 'travel': .8, 'tech': .9}),
                         ['tech', 'travel', 'sports'])

    def test_high_score_beats_generic_scene_tie_break(self):
        rows = [row('specific'), row('generic', scene='generic')]
        self.assertEqual(run(rows, {'specific': .2, 'generic': .9}), ['generic', 'specific'])

    def test_equal_score_keeps_legacy_preferences(self):
        rows = [row('travel', 'travel'), row('generic', scene='generic'),
                row('short', body_len=1), row('long', body_len=1000)]
        self.assertEqual(run(rows, {r['task_id']: .5 for r in rows}),
                         ['long', 'short', 'generic', 'travel'])

    def test_ineligible_high_score_cannot_enter(self):
        rows = [row('eligible'), row('blocked', eligible=False),
                row('unverified', eligible='true')]
        self.assertEqual(run(rows, {'eligible': .1}), ['eligible'])

    def test_different_input_orders_produce_same_order(self):
        rows = [row('b'), row('c', 'food'), row('a')]
        scores = {'a': .5, 'b': .5, 'c': .9}
        self.assertEqual(run(rows, scores), ['c', 'a', 'b'])
        self.assertEqual(run(list(reversed(rows)), scores), ['c', 'a', 'b'])


if __name__ == '__main__':
    unittest.main()
