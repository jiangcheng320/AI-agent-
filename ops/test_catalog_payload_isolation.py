"""A corrupt row is not a recommendation; unrelated records stay reviewable."""
import json
import sqlite3
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from ttauto.media.catalog import classify_image, search_images
from ttauto.media.payload_integrity import PayloadIntegrityError, decode_payload


class CatalogPayloadIsolationTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        self.db.execute('CREATE TABLE assets (id TEXT PRIMARY KEY, payload TEXT)')
        self.db.executemany('INSERT INTO assets VALUES (?, ?)', [('a', '{}'), ('b', '{}')])
        self.service = SimpleNamespace(registry=SimpleNamespace(get=self.get))
        self.policy = patch('ttauto.media.catalog._policy_context', return_value=(
            lambda *args, **kw: SimpleNamespace(ok=True), set(), '2026-12-17'))
        self.policy.start()
        self.addCleanup(self.policy.stop)
        self.entries = [classify_image(self.service, aid, '旅行', ['步道'], reviewed=True)
                        for aid in ('a', 'b')]

    def get(self, aid):
        row = self.db.execute('SELECT payload FROM assets WHERE id=?', (aid,)).fetchone()
        if row is None:
            return None
        return SimpleNamespace(asset_id=aid, trend_id='topic', media_type='image',
            rights_status='licensed', verification_status='VERIFIED', publish_candidate=True,
            sha256='a'*64, license_document_sha256='b'*64, portrait_rights_status='none_applicable',
            usage_restrictions='', created_at='fixture', payload=decode_payload(row[0]))

    def search(self):
        return search_images(self.service, self.entries, '旅行', ['步道'], 'topic')

    def corrupt(self, aid, raw='{'):
        self.db.execute('UPDATE assets SET payload=? WHERE id=?', (raw, aid))

    def test_corrupt_row_isolated_and_evidence_preserved(self):
        self.corrupt('a')
        before = self.db.execute('SELECT * FROM assets ORDER BY id').fetchall()
        result = self.search()
        self.assertEqual([x['asset_id'] for x in result['candidates']], ['b'])
        self.assertEqual(result['rejected'], [{'asset_id': 'a', 'reason': 'record_payload_invalid'}])
        self.assertFalse(result['publish_authorized'])
        self.assertEqual(self.db.execute('SELECT * FROM assets ORDER BY id').fetchall(), before)

    def test_all_corrupt_no_candidates(self):
        self.corrupt('a')
        self.corrupt('b', '[]')
        result = self.search()
        self.assertEqual(result['matched_count'], 0)
        self.assertEqual(len(result['rejected']), 2)

    def test_classification_still_refused(self):
        self.corrupt('a')
        with self.assertRaises(PayloadIntegrityError):
            classify_image(self.service, 'a', '旅行', ['步道'], reviewed=True)

    def test_database_error_not_swallowed(self):
        self.db.execute('DROP TABLE assets')
        with self.assertRaises(sqlite3.OperationalError):
            self.search()

    def test_other_value_error_not_swallowed(self):
        def fail(aid):
            raise ValueError('unexpected')
        self.service.registry.get = fail
        with self.assertRaises(ValueError):
            self.search()

    def test_policy_error_not_swallowed(self):
        def fail(*args, **kw):
            raise PayloadIntegrityError('unexpected policy error')
        self.policy.stop()
        with patch('ttauto.media.catalog._policy_context', return_value=(fail, set(), 'fixture')):
            with self.assertRaises(PayloadIntegrityError):
                self.search()

    def test_changed_valid_history_not_isolated_as_corruption(self):
        self.corrupt('a', json.dumps({'license_history': [{'event_id': '1'}]}))
        result = self.search()
        self.assertEqual(result['rejected'][0]['reason'], 'record_missing_or_changed')
        self.assertEqual(result['matched_count'], 1)


if __name__ == '__main__':
    unittest.main()
