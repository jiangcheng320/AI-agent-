from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from ops import source_handoff as handoff


class HandoffTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name).resolve()
        self.root = self.base / 'repo'
        self.root.mkdir()
        self.git('init', '--template=')
        self.git('config', 'user.email', 'test@example.invalid')
        self.git('config', 'user.name', 'Offline Test')
        (self.root / 'requirements.txt').write_bytes(b'demo==1.0\n')
        (self.root / 'data.bin').write_bytes(b'\x00\xff\r\n')
        self.git('add', '.')
        self.git('commit', '-m', 'fixture')
        self.sha = self.git('rev-parse', 'HEAD').decode().strip()

    def git(self, *args):
        return subprocess.check_output(['git', '-C', str(self.root), *args], stderr=subprocess.DEVNULL)

    def export(self):
        report = handoff.export_bundle(self.root, self.sha, self.base / 'export')
        return self.base / 'export/source.bundle', report['bundle_sha256']

    def test_real_binary_round_trip(self):
        bundle, digest = self.export()
        dest = self.base / 'received'
        report = handoff.import_bundle(bundle, self.sha, digest, dest)
        self.assertEqual(report['status'], 'SOURCE_VERIFIED_NOT_AUTHORIZED')
        self.assertFalse(report['deployment_authorized'])
        self.assertFalse(report['dependencies_verified'])
        self.assertEqual((dest / 'checkout/data.bin').read_bytes(), b'\x00\xff\r\n')
        self.assertFalse((dest / 'INCOMPLETE').exists())
        self.assertEqual(handoff._digest(bundle), digest)
        self.assertEqual(self.git('status', '--porcelain'), b'')

    def test_dirty_source_refused(self):
        (self.root / 'extra').write_text('untracked')
        with self.assertRaises(ValueError):
            self.export()
        self.assertFalse((self.base / 'export').exists())

    def test_wrong_digest_refused_before_destination(self):
        bundle, _ = self.export()
        dest = self.base / 'received'
        with self.assertRaises(ValueError):
            handoff.import_bundle(bundle, self.sha, '0' * 64, dest)
        self.assertFalse(dest.exists())

    def test_wrong_commit_preserves_incomplete(self):
        bundle, digest = self.export()
        dest = self.base / 'received'
        with self.assertRaises(ValueError):
            handoff.import_bundle(bundle, '0' * 40, digest, dest)
        self.assertTrue((dest / 'INCOMPLETE').is_file())
        self.assertFalse((dest / 'handoff.json').exists())

    def test_existing_destination_untouched(self):
        bundle, digest = self.export()
        dest = self.base / 'received'
        dest.mkdir()
        with self.assertRaises(ValueError):
            handoff.import_bundle(bundle, self.sha, digest, dest)
        self.assertEqual(list(dest.iterdir()), [])

    def test_checkout_failure_retains_marker(self):
        bundle, digest = self.export()
        dest = self.base / 'received'
        original = handoff._git
        def fail_checkout(root, *args):
            if args[0] == 'checkout':
                raise RuntimeError('injected failure')
            return original(root, *args)
        with patch.object(handoff, '_git', side_effect=fail_checkout), self.assertRaises(RuntimeError):
            handoff.import_bundle(bundle, self.sha, digest, dest)
        self.assertTrue((dest / 'INCOMPLETE').is_file())
        self.assertFalse((dest / 'handoff.json').exists())

    def test_tampered_bundle_refused(self):
        bundle, digest = self.export()
        with bundle.open('ab') as stream:
            stream.write(b'tamper')
        with self.assertRaises(ValueError):
            handoff.import_bundle(bundle, self.sha, digest, self.base / 'received')


if __name__ == '__main__':
    unittest.main()
