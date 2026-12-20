"""Actual article-art decision with registered files; processing is a test boundary."""
import unittest
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch

from ttauto.media.article_art import apply_article_art_priority
from ttauto.media.service import MediaReadiness
from ops import test_art_registry_recheck as fixtures


class ArticleArtRegistryBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.ArtRegistryRecheckTests('test_current_registered_image_selected_once_without_mutation')
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.asset = self.fixture.asset
        self.service = NS(registry=self.fixture.reg)
        self.ai = Mock()
        self.ai.ensure_for_topic.side_effect = AssertionError('no model calls allowed')

    def decide(self, filter_side_effect):
        ready = MediaReadiness('topic', assets=[self.asset], candidates=[self.asset])
        with patch('ttauto.timeutil.now_iso', return_value='2026-12-17T18:00:00+08:00'), \
             patch('ttauto.media.article_art.filter_logo_candidates', side_effect=filter_side_effect) as filt:
            decision = apply_article_art_priority(self.service, {'trend_id': 'topic'},
                        readiness=ready, requires_media=True, content_type='article', illustrator=self.ai)
        self.ai.ensure_for_topic.assert_not_called()
        return decision, filt.call_count

    def test_current_image_reaches_selection(self):
        result, calls = self.decide(lambda value, *a, **kw: (value, None))
        self.assertEqual(calls, 1)
        self.assertEqual(result.publish_asset_ids, [self.asset.asset_id])

    def test_stale_image_stops_before_processing_or_ai(self):
        self.fixture.update(allowed_uses='["editorial","adapt"]')
        result, calls = self.decide(lambda value, *a, **kw: (value, None))
        self.assertEqual(calls, 0)
        self.assertEqual(result.publish_asset_ids, [])
        self.assertFalse(result.readiness.has_candidate)

    def test_metadata_change_during_processing_stops_selection_or_ai(self):
        def changed(value, *a, **kw):
            self.fixture.update(attribution_text='changed during processing')
            return value, None
        result, calls = self.decide(changed)
        self.assertEqual(calls, 1)
        self.assertEqual(result.publish_asset_ids, [])
        self.assertFalse(result.readiness.has_candidate)


if __name__ == '__main__':
    unittest.main()
