import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from ops import offline_suite as suite


class JUnitEvidenceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.xml = self.root / 'report.xml'

    def counts(self, body):
        self.xml.write_text(body, encoding='utf-8')
        return suite._counts(self.xml)

    def test_real_pytest_report(self):
        (self.root / 'test_sample.py').write_text(
            'import pytest\ndef test_ok(): pass\n'
            '@pytest.mark.skip(reason="fixture")\ndef test_skip(): pass\n'
            'def test_fail(): assert False\n', encoding='utf-8')
        env = dict(os.environ, PYTEST_DISABLE_PLUGIN_AUTOLOAD='1')
        env.pop('PYTEST_ADDOPTS', None)
        proc = subprocess.run([sys.executable, '-B', '-m', 'pytest', 'test_sample.py',
                               '-p', 'no:cacheprovider', '--junitxml=' + str(self.xml)],
                              cwd=self.root, env=env, capture_output=True, timeout=60)
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(suite._counts(self.xml),
                         dict(total=3, passed=1, failed=1, errors=0, skipped=1))

    def test_missing_or_inconsistent_summary(self):
        for body in (
            '<testsuite><testcase name="ok"/></testsuite>',
            '<testsuite tests="2" failures="0" errors="0" skipped="0"><testcase name="ok"/></testsuite>',
            '<testsuite tests="1" failures="1" errors="0" skipped="0"><testcase name="ok"/></testsuite>',
            '<testsuite tests="1" failures="0" errors="-1" skipped="0"><testcase name="ok"/></testsuite>',
        ):
            with self.subTest(body=body), self.assertRaises(ValueError):
                self.counts(body)

    def test_orphan_and_nested_cases_rejected(self):
        for body in (
            '<testsuites><testcase name="ok"/></testsuites>',
            '<testsuite tests="1" failures="0" errors="0" skipped="0"><wrapper><testcase name="ok"/></wrapper></testsuite>',
        ):
            with self.subTest(body=body), self.assertRaises(ValueError):
                self.counts(body)

    def test_duplicate_outcome_rejected(self):
        with self.assertRaises(ValueError):
            self.counts('<testsuite tests="1" failures="1" errors="0" skipped="0"><testcase name="bad"><failure/><failure/></testcase></testsuite>')

    def test_root_summary_reconciled(self):
        with self.assertRaises(ValueError):
            self.counts('<testsuites tests="9"><testsuite tests="1" failures="0" errors="0" skipped="0"><testcase name="ok"/></testsuite></testsuites>')

    def test_empty_and_multiple_suites(self):
        self.assertEqual(self.counts('<testsuites/>')['passed'], 0)
        part = '<testsuite tests="1" failures="0" errors="0" skipped="0"><testcase name="ok"/></testsuite>'
        self.assertEqual(self.counts('<testsuites tests="2">' + part * 2 + '</testsuites>')['passed'], 2)

    def test_runner_rejects_inconsistent_zero_exit_report(self):
        checkout = self.root / 'checkout'
        checkout.mkdir()
        def fake_run(cmd, **kwargs):
            xml = Path(next(arg.split('=', 1)[1] for arg in cmd if arg.startswith('--junitxml=')))
            xml.write_text('<testsuite tests="1" failures="1" errors="0" skipped="0"><testcase name="ok"/></testsuite>', encoding='utf-8')
            return subprocess.CompletedProcess(cmd, 0)
        with patch.object(suite, '_precheck'), patch.object(suite, 'inspect', return_value={'source_ok': True, 'dependencies_ok': True}), patch.object(suite.subprocess, 'run', side_effect=fake_run):
            report = suite.run(checkout, 'a' * 40, self.root / 'output', isolated=True)
        self.assertEqual(report['status'], 'OFFLINE_SUITES_NOT_PASSED')
        self.assertEqual([r['status'] for r in report['suites']], ['NO_VALID_REPORT'] * 2)


if __name__ == '__main__':
    unittest.main()
