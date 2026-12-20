"""Real registration, license history and catalog integration with synthetic fixtures."""
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from PIL import Image
from content_quality.license_binding import compute_sha256
from content_quality.license_policy import structured_publish_candidate
from ttauto.media.catalog import classify_image, search_images
from ttauto.media.registry import MediaRegistry, MediaRegistryError


class RegistryCatalogIntegrationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.reg = MediaRegistry(self.root / 'test.db')
        self.addCleanup(self.reg.close)
        self.reg.init_db()
        self.service = SimpleNamespace(registry=self.reg, timezone='Asia/Shanghai')
        self.clock = patch('ttauto.timeutil.now_iso', return_value='2026-12-17T18:00:00+08:00')
        self.now = self.clock.start()
        self.addCleanup(self.clock.stop)
        self.image = self.root / 'image.png'
        Image.new('RGB', (640, 400), (20, 80, 120)).save(self.image)
        self.doc = self.root / 'license.txt'
        self.doc.write_bytes(b'Synthetic license fixture, not a legal license')
        self.fields = dict(rights_holder='fixture holder', license_type='cc_by',
                           license_source='platform_terms', license_document_path=str(self.doc),
                           license_document_sha256=compute_sha256(self.doc), license_valid_from='2026-01-01',
                           license_valid_until='2026-12-17', license_territory='cn',
                           allowed_uses='["editorial","commercial","adapt"]', attribution_required=1,
                           attribution_text='fixture credit', portrait_rights_status='none_applicable')
        self.kwargs = dict(source_url='https://example.invalid/image.png', media_type='image',
                           trend_id='topic', local_path=str(self.image), sha256=compute_sha256(self.image),
                           download_status='DOWNLOADED', verification_status='VERIFIED',
                           rights_status='licensed', license_evidence='fixture')

    def register(self, **fields):
        return self.reg.register(**self.kwargs, **fields)[0]

    def label(self, rec):
        return classify_image(self.service, rec.asset_id, '旅行', ['步道'], reviewed=True)

    def search(self, label, topic='topic'):
        result = search_images(self.service, [label], '旅行', ['步道'], topic)
        self.assertFalse(result['publish_authorized'])
        return result

    def change(self, rec, **fields):
        return self.reg.upgrade_license(rec.asset_id, fields=fields, operator='fixture reviewer',
                                        reason='synthetic test change')

    def test_register_readback_candidate_and_read_only_search(self):
        rec = self.register(**self.fields)
        self.assertEqual(self.reg.get(rec.asset_id).license_fields(), self.fields)
        before = self.reg.conn.execute('SELECT * FROM media_assets').fetchall()
        label = self.label(rec)
        result = self.search(label)
        self.assertEqual(result['matched_count'], 1)
        self.assertFalse(result['candidates'][0]['cross_topic_review_required'])
        self.assertTrue(self.search(label, 'other')['candidates'][0]['cross_topic_review_required'])
        self.assertEqual(self.reg.conn.execute('SELECT * FROM media_assets').fetchall(), before)

    def test_missing_ledger_then_authorized_upgrade(self):
        rec = self.register()
        with self.assertRaises(ValueError):
            self.label(rec)
        updated = self.change(rec, **self.fields)
        self.assertEqual(updated.rights_status, rec.rights_status)
        self.assertEqual(updated.license_fields(), self.fields)
        history = updated.payload['license_history']
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0]['after'], self.fields)
        self.assertEqual(self.search(self.label(updated))['matched_count'], 1)

    def test_revoked_commercial_rights_invalidate_old_label(self):
        rec = self.register(**self.fields)
        label = self.label(rec)
        updated = self.change(rec, allowed_uses='["editorial","adapt"]')
        self.assertIn('IMG_LICENSE_COMMERCIAL_NOT_ALLOWED', structured_publish_candidate(updated).codes)
        self.assertEqual(self.search(label)['rejected'][0]['reason'], 'record_missing_or_changed')
        with self.assertRaises(ValueError):
            self.label(updated)

    def test_license_update_and_new_review_restore_recommendation(self):
        rec = self.register(**self.fields)
        label = self.label(rec)
        updated = self.change(rec, attribution_text='updated fixture credit')
        self.assertEqual(self.search(label)['matched_count'], 0)
        self.assertEqual(self.search(self.label(updated))['matched_count'], 1)
        history = self.reg.get(rec.asset_id).payload['license_history']
        self.assertEqual(history[0]['before'], {'attribution_text': 'fixture credit'})
        self.assertEqual(history[0]['after'], {'attribution_text': 'updated fixture credit'})

    def test_expired_license_rejected_then_fixture_renewal(self):
        rec = self.register(**self.fields)
        label = self.label(rec)
        self.now.return_value = '2026-12-18T00:00:00+08:00'
        self.assertEqual(self.search(label)['rejected'][0]['reason'], 'local_eligibility_failed')
        updated = self.change(rec, license_valid_until='2027-01-01')
        self.assertEqual(self.search(label)['matched_count'], 0)
        self.assertEqual(self.search(self.label(updated))['matched_count'], 1)

    def test_file_tamper_rejected_with_unchanged_registry(self):
        rec = self.register(**self.fields)
        label = self.label(rec)
        before = self.reg.get(rec.asset_id).to_dict()
        self.doc.write_bytes(b'changed synthetic evidence')
        self.assertEqual(self.search(label)['rejected'][0]['reason'], 'local_eligibility_failed')
        self.assertEqual(self.reg.get(rec.asset_id).to_dict(), before)

    def test_failed_license_change_does_not_destroy_previous_history(self):
        rec = self.register(**self.fields)
        updated = self.change(rec, attribution_text='updated credit')
        label = self.label(updated)
        before = self.reg.get(rec.asset_id).to_dict()
        self.reg.conn.execute("CREATE TRIGGER deny_fixture_update BEFORE UPDATE ON media_assets "
                              "BEGIN SELECT RAISE(ABORT, 'fixture rejection'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            self.change(rec, attribution_text='rejected credit')
        self.assertFalse(self.reg.conn.in_transaction)
        self.assertEqual(self.reg.get(rec.asset_id).to_dict(), before)
        self.assertEqual(self.search(label)['matched_count'], 1)
        self.reg.conn.execute('DROP TRIGGER deny_fixture_update')
        final = self.change(rec, attribution_text='new credit')
        self.assertEqual(len(final.payload['license_history']), 2)
        self.assertEqual(self.search(self.label(final))['matched_count'], 1)

    def test_license_restore_does_not_revalidate_old_review(self):
        rec = self.register(**self.fields)
        label = self.label(rec)
        self.change(rec, allowed_uses='["editorial","adapt"]')
        self.assertEqual(self.search(label)['matched_count'], 0)
        restored = self.change(rec, allowed_uses=self.fields['allowed_uses'])
        self.assertEqual(restored.license_fields(), self.fields)
        self.assertEqual(len(restored.payload['license_history']), 2)
        self.assertEqual(self.search(label)['rejected'][0]['reason'], 'record_missing_or_changed')
        self.assertEqual(self.search(self.label(restored))['matched_count'], 1)

    def test_corrupt_payload_refuses_read_and_preserves_history_on_writes(self):
        rec = self.register(**self.fields)
        label = self.label(rec)
        corrupt = '{"license_history": [}'
        self.reg.conn.execute('UPDATE media_assets SET payload_json=? WHERE asset_id=?',
                              (corrupt, rec.asset_id))
        for operation in (lambda: self.reg.get(rec.asset_id),
                          lambda: self.change(rec, attribution_text='new'),
                          lambda: self.reg.set_payload(rec.asset_id, {'note': 'new'})):
            with self.assertRaises(MediaRegistryError):
                operation()
            self.assertFalse(self.reg.conn.in_transaction)
            raw = self.reg.conn.execute('SELECT payload_json FROM media_assets WHERE asset_id=?',
                                        (rec.asset_id,)).fetchone()[0]
            self.assertEqual(raw, corrupt)
        self.assertEqual(self.search(label)['rejected'][0]['reason'], 'record_payload_invalid')

    def test_corrupt_row_does_not_block_other_catalog_candidate(self):
        bad = self.register(**self.fields)
        bad_label = self.label(bad)
        other = self.root / 'other.png'
        Image.new('RGB', (640, 400), (100, 50, 20)).save(other)
        good, created = self.reg.register(**dict(self.kwargs, source_url='https://example.invalid/other.png',
                                          local_path=str(other), sha256=compute_sha256(other)), **self.fields)
        self.assertTrue(created)
        good_label = self.label(good)
        self.reg.conn.execute('UPDATE media_assets SET payload_json=? WHERE asset_id=?', ('{', bad.asset_id))
        before = self.reg.conn.execute('SELECT * FROM media_assets ORDER BY asset_id').fetchall()
        result = search_images(self.service, [bad_label, good_label], '旅行', ['步道'], 'topic')
        self.assertEqual([item['asset_id'] for item in result['candidates']], [good.asset_id])
        self.assertEqual(result['rejected'], [{'asset_id': bad.asset_id, 'reason': 'record_payload_invalid'}])
        self.assertFalse(result['publish_authorized'])
        self.assertEqual(self.reg.conn.execute('SELECT * FROM media_assets ORDER BY asset_id').fetchall(), before)

    def test_invalid_payload_write_rolls_back(self):
        rec = self.register(**self.fields)
        before = self.reg.get(rec.asset_id).to_dict()
        with self.assertRaises(MediaRegistryError):
            self.reg.set_payload(rec.asset_id, {'bad': float('nan')})
        self.assertFalse(self.reg.conn.in_transaction)
        self.assertEqual(self.reg.get(rec.asset_id).to_dict(), before)
        self.assertEqual(self.reg.set_payload(rec.asset_id, {'note': 'ok'}).payload['note'], 'ok')

    def test_payload_commit_denied_rolls_back_and_can_retry(self):
        rec = self.register(**self.fields)
        rec = self.change(rec, attribution_text='audited credit')
        before = rec.to_dict()
        def authorizer(action, arg, *rest):
            return (sqlite3.SQLITE_DENY if action == sqlite3.SQLITE_TRANSACTION
                    and arg == 'COMMIT' else sqlite3.SQLITE_OK)
        self.reg.conn.set_authorizer(authorizer)
        try:
            with self.assertRaises(sqlite3.DatabaseError):
                self.reg.set_payload(rec.asset_id, {'note': 'not committed'})
        finally:
            self.reg.conn.set_authorizer(None)
        self.assertFalse(self.reg.conn.in_transaction)
        self.assertEqual(self.reg.get(rec.asset_id).to_dict(), before)
        updated = self.reg.set_payload(rec.asset_id, {'note': 'recovered'})
        self.assertEqual(updated.payload['license_history'], rec.payload['license_history'])
        self.assertEqual(updated.payload['note'], 'recovered')

    def test_payload_interruption_rolls_back_and_can_retry(self):
        rec = self.register(**self.fields)
        before = rec.to_dict()
        with patch('ttauto.media.registry._encode_registry_payload', side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.reg.set_payload(rec.asset_id, {'note': 'interrupted'})
        self.assertFalse(self.reg.conn.in_transaction)
        self.assertEqual(self.reg.get(rec.asset_id).to_dict(), before)
        self.assertEqual(self.reg.set_payload(rec.asset_id, {'note': 'recovered'}).payload['note'], 'recovered')

    def _all_rows(self):
        return [tuple(row) for row in self.reg.conn.execute('SELECT * FROM media_assets ORDER BY asset_id')]

    def _assert_write_restored(self, before):
        self.assertFalse(self.reg.conn.in_transaction)
        self.assertEqual(self._all_rows(), before)

    def _batch_fixture(self):
        new = self.register(**self.fields)
        olds = []
        for index in (1, 2):
            path = self.root / f'old-{index}.png'
            Image.new('RGB', (640, 400), (index * 30, 80, 120)).save(path)
            rec, created = self.reg.register(**dict(self.kwargs,
                source_url=f'ai-illustration://fixture/{index}', source_platform='ai_illustration',
                local_path=str(path), sha256=compute_sha256(path)), **self.fields)
            self.assertTrue(created)
            olds.append(rec.asset_id)
        return new.asset_id, olds

    def _check_commit_denied(self, operation):
        before = self._all_rows()
        def authorizer(action, arg, *rest):
            return sqlite3.SQLITE_DENY if action == sqlite3.SQLITE_TRANSACTION and arg == 'COMMIT' else sqlite3.SQLITE_OK
        self.reg.conn.set_authorizer(authorizer)
        try:
            with self.assertRaises(sqlite3.DatabaseError):
                operation()
        finally:
            self.reg.conn.set_authorizer(None)
        self._assert_write_restored(before)
        result = operation()
        self.assertFalse(self.reg.conn.in_transaction)
        return result

    def test_license_interrupt_recovers_without_losing_history(self):
        rec = self.register(**self.fields)
        rec = self.change(rec, attribution_text='audited credit')
        before = self._all_rows()
        with patch('ttauto.media.registry._encode_registry_payload', side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.change(rec, attribution_text='interrupted')
        self._assert_write_restored(before)
        updated = self.change(rec, attribution_text='recovered')
        self.assertEqual(updated.payload['license_history'][:-1], rec.payload['license_history'])

    def test_disqualification_interrupt_recovers(self):
        rec = self.register(**self.fields)
        before = self._all_rows()
        with patch('ttauto.media.registry.MediaAssetRecord.from_row', side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.reg.disqualify_verification(rec.asset_id, reason='fixture')
        self._assert_write_restored(before)
        updated = self.reg.disqualify_verification(rec.asset_id, reason='fixture')
        self.assertFalse(updated.publish_candidate)
        self.assertEqual(updated.rights_status, rec.rights_status)

    def test_batch_interrupt_after_first_write_recovers(self):
        from ttauto.media.registry import _encode_registry_payload
        new, olds = self._batch_fixture()
        before = self._all_rows()
        calls = []
        def encode(value):
            calls.append(value)
            if len(calls) == 2:
                raise KeyboardInterrupt
            return _encode_registry_payload(value)
        with patch('ttauto.media.supersede.check_asset_passed', return_value={'passed': True}):
            with patch('ttauto.media.registry._encode_registry_payload', side_effect=encode):
                with self.assertRaises(KeyboardInterrupt):
                    self.reg.supersede_assets(olds, by=new, reason='fixture')
            self.assertEqual(len(calls), 2)
            self._assert_write_restored(before)
            self.assertEqual(self.reg.supersede_assets(olds, by=new, reason='fixture'), olds)

    def test_license_commit_denied_recovers(self):
        rec = self.register(**self.fields)
        updated = self._check_commit_denied(lambda: self.change(rec, attribution_text='recovered'))
        self.assertEqual(len(updated.payload['license_history']), 1)

    def test_disqualification_commit_denied_recovers(self):
        rec = self.register(**self.fields)
        updated = self._check_commit_denied(lambda: self.reg.disqualify_verification(rec.asset_id, reason='fixture'))
        self.assertFalse(updated.publish_candidate)

    def test_batch_commit_denied_recovers(self):
        new, olds = self._batch_fixture()
        with patch('ttauto.media.supersede.check_asset_passed', return_value={'passed': True}):
            self.assertEqual(self._check_commit_denied(lambda: self.reg.supersede_assets(olds, by=new, reason='fixture')), olds)

    def test_batch_engine_rollback_recovers(self):
        new, olds = self._batch_fixture()
        before = self._all_rows()
        self.reg.conn.execute("CREATE TRIGGER fixture_batch_denied BEFORE UPDATE ON media_assets "
                              "WHEN OLD.asset_id = '" + olds[1] + "' BEGIN SELECT RAISE(ROLLBACK, 'denied'); END")
        try:
            with patch('ttauto.media.supersede.check_asset_passed', return_value={'passed': True}):
                with self.assertRaises(sqlite3.IntegrityError):
                    self.reg.supersede_assets(olds, by=new, reason='fixture')
                self._assert_write_restored(before)
        finally:
            self.reg.conn.execute('DROP TRIGGER fixture_batch_denied')
        with patch('ttauto.media.supersede.check_asset_passed', return_value={'passed': True}):
            self.assertEqual(self.reg.supersede_assets(olds, by=new, reason='fixture'), olds)

    def test_duplicate_does_not_silently_change_license(self):
        rec = self.register(**self.fields)
        label = self.label(rec)
        duplicate, created = self.reg.register(**self.kwargs, **dict(self.fields, attribution_text='unreviewed credit'))
        self.assertFalse(created)
        self.assertEqual(duplicate.asset_id, rec.asset_id)
        self.assertEqual(duplicate.attribution_text, 'fixture credit')
        self.assertEqual(self.search(label)['matched_count'], 1)


if __name__ == '__main__':
    unittest.main()
