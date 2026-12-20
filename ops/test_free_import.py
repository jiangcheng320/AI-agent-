import hashlib
import sys
import tempfile
import unittest
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import patch

from ttauto.media.free_import import import_free_image


def digest(data):
    return hashlib.sha256(data).hexdigest()


class ImportTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.src, self.ev = self.root / 'input', self.root / 'evidence'
        self.src.mkdir(); self.ev.mkdir()
        self.image, self.doc = b'synthetic image', b'synthetic license'
        (self.src / 'image.png').write_bytes(self.image)
        (self.src / 'license.txt').write_bytes(self.doc)
        self.entry = dict(image_file='image.png', image_sha256=digest(self.image),
            license_file='license.txt', license_sha256=digest(self.doc), source_url='https://example.invalid/image',
            source_platform='test', trend_id='topic', rights_status='licensed', license_evidence='test only',
            usage_restrictions='', acquisition_cost_fen=0, license=dict(rights_holder='test', license_type='cc_by',
            license_source='platform_terms', license_valid_from=None, license_valid_until='perpetual',
            license_territory='worldwide', allowed_uses=['editorial','commercial','adapt'], attribution_required=1,
            attribution_text='test credit', portrait_rights_status='none_applicable'))
        self.calls = []
        self.existing = None
        self.policy_ok = True
        verify = ModuleType('ttauto.media.verify')
        verify.verify_bytes = lambda raw, **kw: SimpleNamespace(ok=True,status='VERIFIED',sha256=digest(raw))
        policy = ModuleType('content_quality.license_policy')
        policy.structured_publish_candidate = lambda asset, **kw: SimpleNamespace(ok=self.policy_ok, codes=['REFUSED'])
        time = ModuleType('ttauto.timeutil'); time.today = lambda tz: None
        self.patcher = patch.dict(sys.modules, {'ttauto.media.verify':verify, 'content_quality.license_policy':policy, 'ttauto.timeutil':time})
        self.patcher.start(); self.addCleanup(self.patcher.stop)
        self.service = SimpleNamespace(max_file_size_mb=50, timezone='Asia/Shanghai', import_asset=self.store,
            registry=SimpleNamespace(available_license_columns=lambda: set(), find_existing=lambda **kw:self.existing))

    def store(self, **kwargs):
        self.calls.append(kwargs)
        self.existing = SimpleNamespace(**kwargs, asset_id='a', sha256=digest(kwargs['data']), publish_candidate=True)
        return SimpleNamespace(record=self.existing, created=True)

    def run_import(self, reviewed=True):
        return import_free_image(self.service,self.src,self.ev,self.entry,reviewed=reviewed)

    def test_import_and_repeat(self):
        result = self.run_import()
        self.assertTrue(result['created']); self.assertFalse(result['publish_authorized'])
        self.assertEqual((self.ev/self.entry['license_sha256']).read_bytes(), self.doc)
        self.assertEqual(self.calls[0]['data'], self.image)
        self.assertFalse(self.run_import()['created']); self.assertEqual(len(self.calls),1)

    def test_no_review(self):
        with self.assertRaises(ValueError): self.run_import(False)
        self.assertEqual(self.calls,[])

    def test_unknown_or_paid(self):
        for value in (None,False,1):
            self.entry['acquisition_cost_fen']=value
            with self.assertRaises(ValueError): self.run_import()
        self.assertEqual(self.calls,[])

    def test_changed_file(self):
        (self.src/'image.png').write_bytes(b'changed')
        with self.assertRaises(ValueError): self.run_import()
        self.assertEqual(self.calls,[])

    def test_traversal(self):
        self.entry['license_file']='../license.txt'
        with self.assertRaises(ValueError): self.run_import()

    def test_symlink(self):
        try:
            (self.src/'link').symlink_to(self.src/'image.png')
        except OSError as exc:
            if getattr(exc, 'winerror', None) == 1314:
                self.skipTest("Windows symlink privilege unavailable")
            raise
        self.entry['image_file']='link'
        with self.assertRaises(ValueError): self.run_import()

    def test_missing_attribution(self):
        self.entry['license']['attribution_text']=''
        with self.assertRaises(ValueError): self.run_import()

    def test_policy_refusal_before_write(self):
        self.policy_ok=False
        with self.assertRaisesRegex(ValueError,'structured license'): self.run_import()
        self.assertEqual(list(self.ev.iterdir()),[]); self.assertEqual(self.calls,[])

    def test_conflicting_existing_topic(self):
        self.run_import(); self.entry['trend_id']='another'
        with self.assertRaisesRegex(ValueError,'conflicts'): self.run_import()
        self.assertEqual(len(self.calls),1)

    def test_corrupt_existing_evidence_not_replaced(self):
        target=self.ev/self.entry['license_sha256']; target.write_bytes(b'bad')
        with self.assertRaises(ValueError): self.run_import()
        self.assertEqual(target.read_bytes(),b'bad'); self.assertEqual(self.calls,[])


if __name__ == '__main__':
    unittest.main()
