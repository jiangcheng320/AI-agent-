"""Real file hashes must not certify incomplete or changing reads."""
import hashlib
import os
import tempfile
import unittest
from pathlib import Path
from datetime import date
from unittest.mock import patch

from content_quality.license_binding import compute_sha256
from content_quality.license_policy import structured_publish_candidate


class LicenseFileStabilityTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.path = self.root / 'asset.bin'
        self.data = b'original file content'
        self.path.write_bytes(self.data)

    def test_stable_file_multiple_chunks(self):
        for chunk in (1, 3, 1024):
            self.assertEqual(compute_sha256(self.path, chunk=chunk),
                             hashlib.sha256(self.data).hexdigest())

    def test_empty_file_has_real_empty_hash(self):
        self.path.write_bytes(b'')
        self.assertEqual(compute_sha256(self.path), hashlib.sha256(b'').hexdigest())

    def test_invalid_chunk_never_certifies_file(self):
        for chunk in (0, -1, True, 1.5, None):
            with self.subTest(chunk=chunk):
                self.assertEqual(compute_sha256(self.path, chunk=chunk), '')

    def test_missing_directory_and_invalid_path(self):
        for path in (self.root / 'missing', self.root, '', None, 'bad\x00path'):
            with self.subTest(path=path):
                self.assertEqual(compute_sha256(path), '')

    def changed_read(self, action):
        real_open = Path.open
        target = self.path

        class Reader:
            def __init__(self, fh):
                self.fh = fh
                self.changed = False

            def __enter__(self):
                return self

            def __exit__(self, *args):
                self.fh.close()

            def fileno(self):
                return self.fh.fileno()

            def read(self, size):
                result = self.fh.read(size)
                if not self.changed:
                    self.changed = True
                    action()
                return result

        def opened(path, *args, **kwargs):
            fh = real_open(path, *args, **kwargs)
            return Reader(fh) if path == target else fh

        with patch.object(Path, 'open', opened):
            return compute_sha256(target, chunk=2)

    def test_append_during_read_is_unavailable(self):
        def append():
            fd = os.open(self.path, os.O_WRONLY | os.O_APPEND)
            try:
                os.write(fd, b'new data')
            finally:
                os.close(fd)
        self.assertEqual(self.changed_read(append), '')

    @unittest.skipIf(os.name == 'nt', 'Windows may disallow replacing open files')
    def test_replacement_during_read_is_unavailable(self):
        replacement = self.root / 'replacement.bin'
        replacement.write_bytes(self.data)
        self.assertEqual(self.changed_read(lambda: os.replace(replacement, self.path)), '')

    def test_file_replaced_before_read_has_different_hash(self):
        expected = compute_sha256(self.path)
        self.path.write_bytes(b'other bytes')
        self.assertNotEqual(compute_sha256(self.path), expected)
        self.assertEqual(compute_sha256(self.path), hashlib.sha256(b'other bytes').hexdigest())

    def test_unreadable_file_returns_empty(self):
        with patch.object(Path, 'open', side_effect=PermissionError('fixture')):
            self.assertEqual(compute_sha256(self.path), '')

    def licensed_asset(self):
        doc = self.root / 'license.txt'
        doc.write_bytes(b'fixture license evidence')
        return dict(asset_id='asset-1', rights_status='licensed',
                    verification_status='VERIFIED', download_status='DOWNLOADED',
                    file_present=True, local_path=str(self.path), sha256=compute_sha256(self.path),
                    rights_holder='fixture holder', license_type='non_exclusive',
                    license_source='written_contract', license_document_path=str(doc),
                    license_document_sha256=compute_sha256(doc), license_valid_from='2026-01-01',
                    license_valid_until='perpetual', license_territory='worldwide',
                    allowed_uses='["editorial","commercial","adapt"]', attribution_required=0,
                    attribution_text='', portrait_rights_status='none_applicable')

    def check_license(self, asset):
        return structured_publish_candidate(asset, today=date(2026, 12, 17))

    def test_file_and_document_hashes_match(self):
        self.assertTrue(self.check_license(self.licensed_asset()).ok)

    def test_changed_asset_and_document_are_both_rejected(self):
        asset = self.licensed_asset()
        self.path.write_bytes(b'changed asset')
        Path(asset['license_document_path']).write_bytes(b'changed document')
        verdict = self.check_license(asset)
        self.assertFalse(verdict.ok)
        self.assertIn('IMG_LICENSE_HASH_MISMATCH', verdict.codes)
        self.assertIn('IMG_LICENSE_EVIDENCE_TAMPERED', verdict.codes)

    def test_missing_asset_and_document_are_both_rejected(self):
        asset = self.licensed_asset()
        self.path.unlink()
        Path(asset['license_document_path']).unlink()
        verdict = self.check_license(asset)
        self.assertFalse(verdict.ok)
        self.assertIn('IMG_LICENSE_HASH_UNAVAILABLE', verdict.codes)
        self.assertIn('IMG_LICENSE_EVIDENCE_UNREADABLE', verdict.codes)

    def test_license_policy_rejects_file_replaced_during_hash(self):
        if os.name == 'nt':
            self.skipTest('Windows may disallow replacing open files')
        asset = self.licensed_asset()
        replacement = self.root / 'replacement.bin'
        replacement.write_bytes(self.data)
        real_open = Path.open
        target = self.path

        class Reader:
            def __init__(self, fh):
                self.fh = fh
                self.changed = False

            def __enter__(self):
                return self

            def __exit__(self, *args):
                self.fh.close()

            def fileno(self):
                return self.fh.fileno()

            def read(self, size):
                data = self.fh.read(size)
                if not self.changed:
                    self.changed = True
                    os.replace(replacement, target)
                return data

        def opened(path, *args, **kwargs):
            fh = real_open(path, *args, **kwargs)
            return Reader(fh) if path == target else fh

        with patch.object(Path, 'open', opened):
            verdict = self.check_license(asset)
        self.assertFalse(verdict.ok)
        self.assertIn('IMG_LICENSE_HASH_UNAVAILABLE', verdict.codes)


if __name__ == '__main__':
    unittest.main()
