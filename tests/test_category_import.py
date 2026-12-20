"""Exercise real evidence packaging, import, archive and accounting with category data."""
import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from ttauto.evidence_bundle import build
from ttauto.operations_history import initialize, list_bundles
from ttauto.operations_import import import_bundle
from ttauto.operations_digest import audited_periods, digest


def encode(doc):
    return json.dumps(doc, ensure_ascii=False, sort_keys=True).encode('utf-8')


class CategoryImportTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.source = self.root / 'source'
        self.source.mkdir()
        self.shared = self.root / 'shared'
        self.shared.mkdir()
        self.db = self.root / 'history.sqlite'
        initialize(self.db)
        self.dest = self.root / 'bundle'
        self.finance = dict(schema='finance-v1', account_id='a', currency='CNY',
                            accounting_offset='+08:00', start='2026-12-15', end='2026-12-15',
                            coverage={k: dict(complete=True, evidence_ref='coverage-' + k)
                                      for k in ('revenue', 'cost')},
                            records=[dict(account_id='a', date='2026-12-15', kind=k, state='actual',
                                          source='fixture', record_id=k, evidence_ref=k, work_id='w', amount_fen=v)
                                     for k, v in [('revenue', 1300), ('cost', 400)]])
        self.metrics = dict(schema='metrics-v1', account_id='a', source='fixture',
                            start='2026-12-15T00:00:00+08:00', end='2026-12-16T00:00:00+08:00',
                            snapshots=[dict(account_id='a', source='fixture', work_id='w', content_type='article',
                                            observed_at=t, evidence_ref=r, cumulative={'reads': v})
                                       for t, r, v in [('2026-12-15T00:00:00+08:00', 'start', 10),
                                                        ('2026-12-16T00:00:00+08:00', 'end', 20)]])
        self.index = dict(schema='evidence-files-v1', account_id='a', files={}, receipts={'w': 'receipt'})
        for ref in ('coverage-revenue', 'coverage-cost', 'revenue', 'cost', 'start', 'end'):
            self.put(ref, ref.encode())
        self.put('receipt', encode(dict(schema='work-receipt-v1', account_id='a', remote_id='w', task_id='t',
                                        content_type='article', status='PUBLISHED', dry_run=False,
                                        origin='platform_export', published_at='2026-12-14T10:00:00+08:00')))
        self.category = dict(schema='work-category-evidence-v1', account_id='a', work_id='w', category='科技')

    def put(self, ref, raw):
        name = 'file-' + str(len(self.index['files']))
        (self.source / name).write_bytes(raw)
        self.index['files'][ref] = name

    def prepare(self):
        return build(encode(self.finance), encode(self.metrics), encode(self.index), self.source, self.dest)

    def save(self):
        return import_bundle(self.db, self.dest, self.shared)

    def read(self):
        return digest(self.db, self.shared, 'a', '2026-12-15', '2026-12-15', '+08:00')

    def test_category_roundtrip_and_replay(self):
        raw = encode(self.category)
        self.put('category:w', raw)
        result = self.prepare()
        self.assertEqual(result['references'], 8)
        archived = self.save()
        sha = hashlib.sha256(raw).hexdigest()
        self.assertEqual((self.shared / sha).read_bytes(), raw)
        periods, gaps = audited_periods(self.db, self.shared, 'a', '2026-12-15', '2026-12-15', '+08:00', retain_inputs=True)
        self.assertEqual(gaps, [])
        self.assertEqual(periods[0]['manifest']['objects']['category:w'], sha)
        self.assertEqual(self.read()['declared_reconciled_net_fen'], 900)
        self.assertFalse(archived['strategy_eligible'])
        self.assertEqual(self.save()['status'], 'duplicate')
        self.assertEqual(len(list_bundles(self.db)), 1)

    def test_legacy_no_category(self):
        self.assertEqual(self.prepare()['references'], 7)
        self.save()
        self.assertEqual(self.read()['declared_reconciled_net_fen'], 900)

    def test_unknown_extra_ref(self):
        self.put('category:other', encode(self.category))
        with self.assertRaises(ValueError):
            self.prepare()
        self.assertFalse(self.dest.exists())

    def test_invalid_category_identity(self):
        for update in ({'account_id': 'b'}, {'work_id': 'other'}, {'category': '  '}, {'category': 'x' * 81}):
            with self.subTest(update=update):
                self.put('category:w', encode(dict(self.category, **update)))
                with self.assertRaises(ValueError):
                    self.prepare()
                self.assertFalse(self.dest.exists())

    def test_tampered_category_before_import(self):
        raw = encode(self.category)
        self.put('category:w', raw)
        self.prepare()
        (self.dest / 'objects' / hashlib.sha256(raw).hexdigest()).write_bytes(b'changed')
        with self.assertRaises(ValueError):
            self.save()
        self.assertEqual(list(self.shared.iterdir()), [])
        self.assertEqual(list_bundles(self.db), [])

    def test_rehashed_wrong_identity_before_import(self):
        self.put('category:w', encode(self.category))
        self.prepare()
        raw = encode(dict(self.category, account_id='b'))
        sha = hashlib.sha256(raw).hexdigest()
        (self.dest / 'objects' / sha).write_bytes(raw)
        path = self.dest / 'manifest.json'
        manifest = json.loads(path.read_bytes())
        manifest['objects']['category:w'] = sha
        path.write_bytes(encode(manifest))
        with self.assertRaises(ValueError):
            self.save()
        self.assertEqual(list(self.shared.iterdir()), [])
        self.assertEqual(list_bundles(self.db), [])

    def test_missing_mandatory_reference(self):
        self.put('category:w', encode(self.category))
        del self.index['files']['cost']
        with self.assertRaises(ValueError):
            self.prepare()
        self.assertFalse(self.dest.exists())


if __name__ == '__main__':
    unittest.main()
