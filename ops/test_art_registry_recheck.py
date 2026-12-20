"""Recheck registered image candidates before transformation and selection."""
import tempfile
import unittest
from datetime import date
from pathlib import Path

from PIL import Image
from content_quality.license_binding import compute_sha256
from content_quality.license_policy import structured_publish_candidate
from ttauto.media.art_candidates import recheck_registered_images
from ttauto.media.registry import MediaRegistry


class ArtRegistryRecheckTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.reg = MediaRegistry(root / 'test.db')
        self.addCleanup(self.reg.close)
        self.reg.init_db()
        self.image = root / 'image.png'
        Image.new('RGB', (640, 400), (30, 80, 150)).save(self.image)
        self.doc = root / 'license.txt'
        self.doc.write_bytes(b'Synthetic fixture, not a legal license')
        self.asset, _ = self.reg.register(
            source_url='https://example.invalid/image.png', media_type='image',
            trend_id='topic', local_path=str(self.image), sha256=compute_sha256(self.image),
            download_status='DOWNLOADED', verification_status='VERIFIED', rights_status='licensed',
            license_evidence='fixture', rights_holder='fixture holder', license_type='cc_by',
            license_source='platform_terms', license_document_path=str(self.doc),
            license_document_sha256=compute_sha256(self.doc), license_valid_from='2026-01-01',
            license_valid_until='perpetual', license_territory='cn',
            allowed_uses='["editorial","commercial","adapt"]', attribution_required=1,
            attribution_text='fixture credit', portrait_rights_status='none_applicable')
        self.calls = []

    def policy(self, asset):
        self.calls.append(asset)
        return structured_publish_candidate(asset, columns=self.reg.available_license_columns(),
                                            today=date(2026, 12, 17))

    def recheck(self, assets, trend='topic', registry=True):
        return recheck_registered_images(assets, self.reg if registry else None, trend, self.policy)

    def update(self, **fields):
        return self.reg.upgrade_license(self.asset.asset_id, fields=fields, operator='fixture')

    def test_current_registered_image_selected_once_without_mutation(self):
        before = self.reg.get(self.asset.asset_id).to_dict()
        result = self.recheck([self.asset, self.asset])
        self.assertEqual([a.asset_id for a in result], [self.asset.asset_id])
        self.assertIsNot(result[0], self.asset)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.reg.get(self.asset.asset_id).to_dict(), before)

    def test_revoked_rights_stop_stale_candidate_before_policy(self):
        self.update(allowed_uses='["editorial","adapt"]')
        with self.assertRaisesRegex(ValueError, 'refresh readiness'):
            self.recheck([self.asset])
        self.assertEqual(self.calls, [])
        self.assertEqual(self.recheck([self.reg.get(self.asset.asset_id)]), [])

    def test_changed_credit_requires_fresh_readiness(self):
        updated = self.update(attribution_text='updated fixture credit')
        with self.assertRaises(ValueError):
            self.recheck([self.asset])
        self.assertEqual(self.recheck([updated])[0].attribution_text, 'updated fixture credit')

    def test_wrong_topic_and_missing_record_fail_closed(self):
        with self.assertRaises(ValueError):
            self.recheck([self.asset], trend='other')
        self.reg.conn.execute('DELETE FROM media_assets WHERE asset_id=?', (self.asset.asset_id,))
        with self.assertRaises(ValueError):
            self.recheck([self.asset])
        self.assertEqual(self.calls, [])

    def test_missing_registry_stops_candidate_not_empty_list(self):
        with self.assertRaises(ValueError):
            self.recheck([self.asset], registry=False)
        self.assertEqual(self.recheck([], registry=False), [])
        self.assertEqual(self.calls, [])

    def test_file_tampering_rechecked_even_when_record_unchanged(self):
        self.doc.write_bytes(b'changed evidence')
        self.assertEqual(self.recheck([self.asset]), [])
        self.assertEqual(len(self.calls), 1)

    def test_change_between_two_checks_requires_retry(self):
        checked = self.recheck([self.asset])
        self.update(attribution_text='changed between stages')
        with self.assertRaises(ValueError):
            self.recheck(checked)
        self.assertEqual(len(self.calls), 1)


if __name__ == '__main__':
    unittest.main()
