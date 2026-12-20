"""Audit-to-snapshot-to-HTML integration with unrelated sections isolated."""
import json
import sqlite3
from contextlib import closing
import tempfile
import unittest
from pathlib import Path, WindowsPath
from unittest.mock import patch

from ttauto.management_snapshot import management_snapshot
from ttauto.management_html import render


class ManagementMediaChainTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / ('media%3F#.db' if isinstance(Path(tmp.name), WindowsPath) else 'media?#.db')
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('CREATE TABLE media_assets(asset_id TEXT PRIMARY KEY, payload_json TEXT)')
            db.executemany('INSERT INTO media_assets VALUES (?,?)', [
                ('private-ok', '{}'), ('private-bad', '{'), ('private-null', None)])
        self.args = dict(queue_path=self.path, archive_path=self.path, archive_objects=self.path.parent,
                         budget_path=self.path, budget_objects=self.path.parent, account_id='a', envelope_id='e',
                         day='2026-12-17', start_date='2026-12-17', end_date='2026-12-17', accounting_offset='+08:00')
        for name in ('_queue', '_finance', '_budget', '_strategy'):
            guard = patch('ttauto.management_snapshot.' + name, return_value=None)
            guard.start()
            self.addCleanup(guard.stop)

    def snapshot(self, **kw):
        return management_snapshot(**dict(self.args, **kw))

    def test_actual_db_to_saved_snapshot_to_page(self):
        before = self.path.read_bytes()
        report = json.loads(json.dumps(self.snapshot(media_path=self.path)))
        page = render(report)
        self.assertIn('<dt>扫描素材总数</dt><dd>3</dd>', page)
        self.assertIn('<dt>损坏记录</dt><dd>1</dd>', page)
        self.assertIn('<dt>历史缺失记录</dt><dd>1</dd>', page)
        self.assertIn('素材台账存在损坏记录', page)
        self.assertIn('素材台账存在历史缺失记录', page)
        self.assertNotIn('private-', json.dumps(report) + page)
        self.assertFalse(report['publish_authorized'])
        self.assertEqual(self.path.read_bytes(), before)

    def test_missing_db_does_not_display_zero(self):
        missing = self.path.with_name('missing.db')
        report = self.snapshot(media_path=missing)
        page = render(report)
        self.assertIsNone(report['media_health']['data'])
        self.assertIn('素材健康数据不可用', page)
        self.assertNotIn('<dt>扫描素材总数</dt><dd>0</dd>', page)
        self.assertFalse(missing.exists())

    def test_unconfigured_section_omitted(self):
        report = self.snapshot()
        self.assertNotIn('media_health', report)
        self.assertNotIn('素材库结构健康', render(report))

    def test_saved_snapshot_counts_and_flags_revalidated(self):
        report = self.snapshot(media_path=self.path)
        for key, value in [('row_count', 99), ('invalid_count', True), ('repair_authorized', True)]:
            with self.subTest(key=key):
                copy = json.loads(json.dumps(report))
                copy['media_health']['data'][key] = value
                page = render(copy)
                self.assertIn('素材健康数据不可用', page)
                self.assertNotIn('<dt>损坏记录</dt><dd>1</dd>', page)

    def test_saved_alerts_reconstructed(self):
        report = self.snapshot(media_path=self.path)
        report['alerts'] = []
        page = render(report)
        self.assertIn('素材台账存在损坏记录', page)
        self.assertIn('素材台账存在历史缺失记录', page)

    def test_empty_database_is_not_license_approval(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('DELETE FROM media_assets')
        report = self.snapshot(media_path=self.path)
        self.assertIn('<dt>扫描素材总数</dt><dd>0</dd>', render(report))
        self.assertFalse(report['media_health']['data']['license_validity_verified'])
        self.assertFalse(report['media_health']['data']['repair_authorized'])


if __name__ == '__main__':
    unittest.main()
