"""Run both offline test suites on an operator-isolated disposable checkout."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import xml.etree.ElementTree as ET

from ops.baseline_preflight import inspect
from ops.deployment_preflight import _directory, _venv

SUITES = ('tests', 'ops')


def _precheck(root, commit):
    if Path(__file__).resolve().parents[1] != root or not sys.dont_write_bytecode:
        raise ValueError('run verified checkout with -B')
    if sys.version_info[:2] != (3, 13) or not _venv():
        raise ValueError('isolated Python 3.13 venv required')
    report = inspect(root, commit)
    if not report['source_ok'] or not report['dependencies_ok']:
        raise ValueError('source or dependencies not verified')
    if any(not (root / name).is_dir() for name in SUITES):
        raise ValueError('required test directory missing')


def _counts(path):
    root = ET.parse(path).getroot()
    if root.tag not in ('testsuites', 'testsuite'):
        raise ValueError('invalid JUnit report')
    keys = ('total', 'passed', 'failed', 'errors', 'skipped')
    summary = {'tests': 'total', 'failures': 'failed', 'errors': 'errors', 'skipped': 'skipped'}

    def reconcile(node, counts, *, required):
        for attr, key in summary.items():
            raw = node.get(attr)
            if raw is None and not required:
                continue
            if raw is None or not raw.isascii() or not raw.isdecimal() or int(raw) != counts[key]:
                raise ValueError('inconsistent JUnit summary')

    if root.tag == 'testsuites' and any(child.tag != 'testsuite' for child in root):
        raise ValueError('invalid JUnit suite container')
    suites = [root] if root.tag == 'testsuite' else list(root)
    counts = dict.fromkeys(keys, 0)
    for group in suites:
        local = dict.fromkeys(keys, 0)
        if any(child.tag not in ('testcase', 'properties', 'system-out', 'system-err') for child in group):
            raise ValueError('invalid JUnit suite child')
        for case in group.findall('testcase'):
            if not case.get('name') or any(child.tag not in (
                    'failure', 'error', 'skipped', 'properties', 'system-out', 'system-err') for child in case):
                raise ValueError('invalid JUnit testcase')
            kinds = [key for tag, key in (('failure', 'failed'), ('error', 'errors'),
                                         ('skipped', 'skipped')) for _ in case.findall(tag)]
            if len(kinds) > 1:
                raise ValueError('ambiguous test result')
            local['total'] += 1
            local[kinds[0] if kinds else 'passed'] += 1
        reconcile(group, local, required=True)
        for key in keys:
            counts[key] += local[key]
    if counts['total'] != sum(1 for _ in root.iter('testcase')):
        raise ValueError('nested JUnit testcase')
    if root.tag == 'testsuites':
        reconcile(root, counts, required=False)
    return counts


def _environment(dest):
    # No inherited provider credentials, proxy variables or pytest options.
    allowed = {'PATH', 'SYSTEMROOT', 'WINDIR', 'COMSPEC', 'PATHEXT', 'LANG', 'LC_ALL'}
    env = {k: v for k, v in os.environ.items() if k.upper() in allowed}
    for name in ('home', 'temp', 'seal'):
        (dest / name).mkdir(mode=0o700)
    home, temp = str(dest / 'home'), str(dest / 'temp')
    env.update(HOME=home, USERPROFILE=home, LOCALAPPDATA=home, APPDATA=home,
               XDG_CONFIG_HOME=home, XDG_CACHE_HOME=home, TMP=temp, TEMP=temp, TMPDIR=temp,
               TTAUTO_SEAL_KEY_DIR=str(dest / 'seal'), TTAUTO_DB_ROLE='test', TTAUTO_LIVE='0',
               PYTEST_DISABLE_PLUGIN_AUTOLOAD='1', PYTHONDONTWRITEBYTECODE='1', PYTHONUTF8='1')
    return env


def run(checkout, commit, destination, *, isolated=False, timeout=1800):
    if isolated is not True:
        raise ValueError('operator must establish OS network and credential isolation first')
    if type(timeout) is not int or not 1 <= timeout <= 7200:
        raise ValueError('invalid timeout')
    root = _directory(checkout)
    dest = Path(destination)
    parent = _directory(dest.parent)
    dest = parent / dest.name
    if dest.exists() or dest.is_symlink() or dest == root or root in dest.parents or dest in root.parents:
        raise ValueError('new disjoint report directory required')
    _precheck(root, commit)
    dest.mkdir(mode=0o700)
    marker = dest / 'INCOMPLETE'
    marker.write_text('Test evidence incomplete. Do not promote.\n', encoding='utf-8')
    env = _environment(dest)
    results = []
    timed_out = False
    integrity_failed = False
    for name in SUITES:
        if integrity_failed:
            results.append({'suite': name, 'status': 'NOT_RUN_AFTER_INTEGRITY_FAILURE'})
            continue
        if timed_out:
            results.append({'suite': name, 'status': 'NOT_RUN_AFTER_TIMEOUT'})
            continue
        try:
            _precheck(root, commit)
        except (ValueError, OSError, subprocess.SubprocessError):
            results.append({'suite': name, 'status': 'NOT_RUN_SOURCE_OR_ENV_CHANGED'})
            integrity_failed = True
            continue
        xml = dest / (name + '.xml')
        cmd = [sys.executable, '-B', '-m', 'pytest', name, '-m', 'not live',
               '-p', 'no:cacheprovider', '--ignore=tests/test_live_sources.py',
               '--basetemp=' + str(dest / (name + '-tmp')), '--junitxml=' + str(xml)]
        with (dest / (name + '.log')).open('xb') as log:
            try:
                proc = subprocess.run(cmd, cwd=root, env=env, stdout=log,
                                      stderr=subprocess.STDOUT, timeout=timeout, check=False)
            except subprocess.TimeoutExpired:
                results.append({'suite': name, 'status': 'TIMEOUT', 'exit_code': None})
                timed_out = True
                continue
            except OSError:
                results.append({'suite': name, 'status': 'LAUNCH_FAILED', 'exit_code': None})
                continue
        try:
            counts = _counts(xml)
        except (OSError, ET.ParseError, ValueError):
            results.append({'suite': name, 'status': 'NO_VALID_REPORT', 'exit_code': proc.returncode})
            continue
        passed = proc.returncode == 0 and counts['passed'] > 0 and not (counts['failed'] or counts['errors'])
        results.append({'suite': name, 'status': 'PASSED_WITH_RECORDED_SKIPS' if passed and counts['skipped'] else
                        'PASSED' if passed else 'NOT_PASSED', 'exit_code': proc.returncode, **counts})
    try:
        final = inspect(root, commit)
        source_unchanged = isinstance(final, dict) and final.get('source_ok') is True
        dependencies_verified_after_run = isinstance(final, dict) and final.get('dependencies_ok') is True
    except (ValueError, OSError, subprocess.SubprocessError):
        source_unchanged = False
        dependencies_verified_after_run = False
    ok = source_unchanged and dependencies_verified_after_run and all(
        r['status'] in ('PASSED', 'PASSED_WITH_RECORDED_SKIPS') for r in results)
    report = {'schema': 'offline-suite-v1', 'source_commit': commit,
              'status': 'OFFLINE_SUITES_PASSED_NOT_AUTHORIZED' if ok else 'OFFLINE_SUITES_NOT_PASSED',
              'suites': results, 'source_unchanged': source_unchanged,
              'dependencies_verified_after_run': dependencies_verified_after_run,
              'live_tests_excluded': True, 'operator_isolation_declared': True,
              'network_isolation_verified': False, 'production_ready': False, 'deployment_authorized': False}
    with (dest / 'result.json').open('x', encoding='utf-8') as stream:
        json.dump(report, stream, indent=2)
        stream.flush()
        os.fsync(stream.fileno())
    marker.unlink()
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('checkout', type=Path)
    parser.add_argument('commit')
    parser.add_argument('destination', type=Path)
    parser.add_argument('--operator-isolated', action='store_true')
    parser.add_argument('--timeout', type=int, default=1800)
    args = parser.parse_args(argv)
    try:
        report = run(args.checkout, args.commit, args.destination,
                     isolated=args.operator_isolated, timeout=args.timeout)
    except (Exception, KeyboardInterrupt) as exc:
        print(json.dumps({'status': 'BLOCKED_OR_INCOMPLETE', 'error_type': type(exc).__name__,
                          'deployment_authorized': False}))
        return 1
    print(json.dumps(report, indent=2))
    return 0 if report['status'] == 'OFFLINE_SUITES_PASSED_NOT_AUTHORIZED' else 1


if __name__ == '__main__':
    raise SystemExit(main())
