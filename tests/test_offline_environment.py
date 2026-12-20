import hashlib
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from ops import offline_environment as offline


class OfflineTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.checkout = self.root / 'checkout'
        self.checkout.mkdir()
        self.wheels = self.root / 'wheels'
        self.wheels.mkdir()
        self.target = self.root / 'destination'
        self.lock = self.root / 'lock.json'
        (self.checkout / 'requirements.txt').write_text('demo==1.0\n', encoding='utf-8')
        self.git('init', '-q')
        self.git('config', 'core.autocrlf', 'false')
        self.git('config', 'user.name', 'Test')
        self.git('config', 'user.email', 'test@example.invalid')
        self.git('add', 'requirements.txt')
        self.git('commit', '-qm', 'fixture')
        self.commit = self.git('rev-parse', 'HEAD')
        self.wheel = self.wheels / 'demo-1.0-py3-none-any.whl'
        with zipfile.ZipFile(self.wheel, 'w') as z:
            files = {'demo.py': 'VALUE = 42\n',
                     'demo-1.0.dist-info/METADATA': 'Metadata-Version: 2.1\nName: demo\nVersion: 1.0\n',
                     'demo-1.0.dist-info/WHEEL': 'Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n'}
            for name, value in files.items():
                z.writestr(name, value)
            z.writestr('demo-1.0.dist-info/RECORD', ''.join(name + ',,\n' for name in [*files, 'demo-1.0.dist-info/RECORD']))
        self.doc = {'schema': 'offline-wheel-lock-v1', 'wheels': [dict(name='demo', version='1.0', filename=self.wheel.name, sha256=offline._sha(self.wheel))]}
        self.save()

    def git(self, *args):
        return subprocess.check_output(['git', '-C', str(self.checkout), *args]).decode().strip()

    def save(self):
        self.lock.write_text(json.dumps(self.doc), encoding='utf-8')
        self.digest = offline._sha(self.lock)

    def args(self):
        return self.checkout, self.commit, self.wheels, self.lock, self.digest, self.target

    def test_plan_read_only(self):
        target, _, pins, req = offline.plan(*self.args())
        self.assertEqual(target, self.target)
        self.assertEqual(pins, {'demo': '1.0'})
        self.assertIn('--hash=sha256:', req)
        self.assertFalse(target.exists())

    def test_tampered_lock_and_wheel(self):
        self.lock.write_text('{}')
        with self.assertRaises(ValueError):
            offline.plan(*self.args())
        self.save()
        self.wheel.write_bytes(b'changed')
        with self.assertRaises(ValueError):
            offline.plan(*self.args())
        self.assertFalse(self.target.exists())

    def test_unlocked_extra_and_wrong_pin(self):
        extra = self.wheels / 'extra.whl'
        extra.touch()
        with self.assertRaises(ValueError):
            offline.plan(*self.args())
        extra.unlink()
        self.doc['wheels'][0]['version'] = '2.0'
        self.save()
        with self.assertRaises(ValueError):
            offline.plan(*self.args())

    def test_dirty_source_and_existing_destination(self):
        (self.checkout / 'extra').touch()
        with self.assertRaises(ValueError):
            offline.plan(*self.args())
        (self.checkout / 'extra').unlink()
        self.target.mkdir()
        (self.target / 'keep').touch()
        with self.assertRaises(ValueError):
            offline.initialize(*self.args())
        self.assertTrue((self.target / 'keep').exists())

    def test_failed_install_preserves_incomplete(self):
        with patch.object(offline, '_run', side_effect=subprocess.CalledProcessError(1, 'fixture')):
            with self.assertRaises(subprocess.CalledProcessError):
                offline.initialize(*self.args())
        self.assertTrue((self.target / 'INCOMPLETE').is_file())
        self.assertFalse((self.target / 'result.json').exists())
        with self.assertRaises(ValueError):
            offline.initialize(*self.args())

    def test_real_venv_and_offline_wheel_install(self):
        before = (self.checkout / 'requirements.txt').read_bytes(), self.wheel.read_bytes()
        result = offline.initialize(*self.args())
        self.assertEqual(result['installed']['demo'], '1.0')
        self.assertFalse(result['deployment_authorized'])
        self.assertFalse(result['service_start_authorized'])
        self.assertFalse((self.target / 'INCOMPLETE').exists())
        self.assertTrue((self.target / 'result.json').is_file())
        self.assertEqual(before, ((self.checkout / 'requirements.txt').read_bytes(), self.wheel.read_bytes()))
        python = self.target / 'env' / ('Scripts/python.exe' if __import__('os').name == 'nt' else 'bin/python')
        self.assertEqual(subprocess.check_output([str(python), '-I', '-c', 'import demo; print(demo.VALUE)']).strip(), b'42')


if __name__ == '__main__':
    unittest.main()
