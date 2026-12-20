"""Real local catalog and complete structured license policy; fixture rights only."""
import json
import sqlite3
import tempfile
import unittest
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from PIL import Image
from content_quality.license_binding import compute_sha256
from content_quality.license_policy import LICENSE_FIELDS, structured_publish_candidate
from ttauto.media.catalog import classify_image, search_images


class CatalogLicenseIntegrationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = sqlite3.connect(self.root / 'assets.db')
        self.addCleanup(self.db.close)
        self.db.execute('CREATE TABLE assets (id TEXT PRIMARY KEY, data TEXT NOT NULL)')
        self.columns = LICENSE_FIELDS
        self.clock = patch('ttauto.timeutil.now_iso', return_value='2026-12-17T09:00:00+08:00')
        self.now = self.clock.start()
        self.addCleanup(self.clock.stop)
        self.service = SimpleNamespace(timezone='Asia/Shanghai', registry=SimpleNamespace(
            get=self.get, available_license_columns=lambda: self.columns))
        self.asset = self.add_asset('a', 'topic')

    def add_asset(self, aid, topic):
        image = self.root / (aid + '.png')
        doc = self.root / (aid + '.txt')
        Image.new('RGB', (640, 400), (60, 120, 180)).save(image)
        doc.write_bytes(b'Synthetic test evidence, not a real license')
        asset = dict(asset_id=aid, trend_id=topic, media_type='image',
                     local_path=str(image), sha256=compute_sha256(image),
                     download_status='DOWNLOADED', verification_status='VERIFIED',
                     rights_status='licensed', publish_candidate=True, license_evidence='fixture',
                     usage_restrictions='', rights_holder='fixture holder', license_type='cc_by',
                     license_source='platform_terms', license_document_path=str(doc),
                     license_document_sha256=compute_sha256(doc), license_valid_from='2026-01-01',
                     license_valid_until='2026-12-17', license_territory='cn',
                     allowed_uses='["editorial","commercial","adapt"]', attribution_required=1,
                     attribution_text='fixture credit', portrait_rights_status='none_applicable')
        self.save(asset)
        return asset

    def save(self, asset):
        self.db.execute('INSERT OR REPLACE INTO assets VALUES (?,?)',
                        (asset['asset_id'], json.dumps(asset, ensure_ascii=False)))
        self.db.commit()

    def get(self, aid):
        row = self.db.execute('SELECT data FROM assets WHERE id=?', (aid,)).fetchone()
        return SimpleNamespace(**json.loads(row[0])) if row else None

    def label(self, aid='a'):
        return classify_image(self.service, aid, '旅行', ['步道'], reviewed=True)

    def search(self, entries):
        result = search_images(self.service, entries, '旅行', ['步道'], 'topic')
        for field in ('publish_authorized', 'source_authenticity_verified',
                      'visual_relevance_verified', 'zero_acquisition_price_verified'):
            self.assertIs(result[field], False)
        return result

    def test_valid_same_topic_first_and_cross_topic_requires_review(self):
        self.add_asset('b', 'other')
        before = self.db.execute('SELECT * FROM assets ORDER BY id').fetchall()
        result = self.search([self.label('b'), self.label('a')])
        self.assertEqual([x['asset_id'] for x in result['candidates']], ['a', 'b'])
        self.assertEqual([x['cross_topic_review_required'] for x in result['candidates']], [False, True])
        self.assertEqual(self.db.execute('SELECT * FROM assets ORDER BY id').fetchall(), before)

    def test_expiry_rechecked_without_catalog_record_change(self):
        label = self.label()
        self.assertEqual(self.search([label])['matched_count'], 1)
        self.now.return_value = '2026-12-18T00:00:00+08:00'
        result = self.search([label])
        self.assertEqual(result['candidates'], [])
        self.assertEqual(result['rejected'][0]['reason'], 'local_eligibility_failed')

    def test_missing_commercial_or_adaptation_rights_reject_classification(self):
        for uses, code in ((['editorial', 'adapt'], 'IMG_LICENSE_COMMERCIAL_NOT_ALLOWED'),
                           (['editorial', 'commercial'], 'IMG_LICENSE_ADAPTATION_NOT_ALLOWED')):
            with self.subTest(uses=uses):
                asset = dict(self.asset, allowed_uses=json.dumps(uses))
                self.save(asset)
                verdict = structured_publish_candidate(asset, today=date(2026, 12, 17))
                self.assertFalse(verdict.ok)
                self.assertIn(code, verdict.codes)
                with self.assertRaisesRegex(ValueError, 'not eligible'):
                    self.label()

    def test_region_and_attribution_reject_classification(self):
        for update, code in (({'license_territory': 'us'}, 'IMG_LICENSE_TERRITORY_NOT_ALLOWED'),
                             ({'attribution_text': ''}, 'IMG_LICENSE_ATTRIBUTION_MISSING')):
            with self.subTest(update=update):
                asset = dict(self.asset, **update)
                self.save(asset)
                verdict = structured_publish_candidate(asset, today=date(2026, 12, 17))
                self.assertIn(code, verdict.codes)
                with self.assertRaises(ValueError):
                    self.label()

    def test_file_tampering_rechecked_without_metadata_change(self):
        label = self.label()
        before = self.db.execute('SELECT data FROM assets').fetchone()[0]
        Image.new('RGB', (640, 400), (180, 120, 60)).save(self.asset['local_path'])
        result = self.search([label])
        self.assertEqual(result['matched_count'], 0)
        self.assertEqual(result['rejected'][0]['reason'], 'local_eligibility_failed')
        self.assertEqual(self.db.execute('SELECT data FROM assets').fetchone()[0], before)

    def test_document_removal_rechecked_without_metadata_change(self):
        label = self.label()
        Path(self.asset['license_document_path']).unlink()
        result = self.search([label])
        self.assertEqual(result['candidates'], [])
        self.assertEqual(result['rejected'][0]['reason'], 'local_eligibility_failed')

    def test_record_change_requires_fresh_classification(self):
        label = self.label()
        self.save(dict(self.asset, attribution_text='new fixture credit'))
        result = self.search([label])
        self.assertEqual(result['rejected'][0]['reason'], 'record_missing_or_changed')
        self.assertEqual(self.search([self.label()])['matched_count'], 1)

    def test_missing_schema_and_unreviewed_labels_rejected(self):
        label = self.label()
        with self.assertRaisesRegex(ValueError, 'explicit label review required'):
            classify_image(self.service, 'a', '旅行', ['步道'])
        self.columns = tuple(c for c in LICENSE_FIELDS if c != 'allowed_uses')
        self.assertEqual(self.search([label])['candidates'], [])
        with self.assertRaises(ValueError):
            self.label()


if __name__ == '__main__':
    unittest.main()
