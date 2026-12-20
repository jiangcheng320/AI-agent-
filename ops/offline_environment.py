"""Prepare a fresh isolated venv using explicitly trusted, hash-locked local wheels."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys

from ops.baseline_preflight import inspect
from ops.deployment_preflight import _directory, _unique, _invalid

MAX_LOCK = 256 * 1024
MAX_WHEELS = 256


def _sha(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def _key(name):
    return re.sub(r'[-_.]+', '-', name).lower()


def _disjoint(a, b):
    return a != b and a not in b.parents and b not in a.parents


def plan(checkout, commit, wheelhouse, lock_path, lock_sha, destination):
    root, wheels = _directory(checkout), _directory(wheelhouse)
    destination = Path(destination)
    target = _directory(destination.parent) / destination.name
    if target.exists() or target.is_symlink() or target.name in ('', '.', '..'):
        raise ValueError('new destination required')
    if not all(_disjoint(a, b) for a, b in ((root, wheels), (root, target), (wheels, target))):
        raise ValueError('disjoint directories required')
    if sys.version_info[:2] != (3, 13) or sys.platform not in ('win32', 'linux'):
        raise ValueError('Python 3.13 on Windows or Linux required')
    source = inspect(root, commit)
    if not source['source_ok']:
        raise ValueError('source not verified')
    lock = Path(lock_path)
    lock = _directory(lock.parent) / lock.name
    if lock.is_symlink() or not lock.is_file() or not all(_disjoint(lock, p) for p in (root, wheels, target)):
        raise ValueError('external regular lock required')
    with lock.open('rb') as stream:
        raw = stream.read(MAX_LOCK + 1)
    if len(raw) > MAX_LOCK or hashlib.sha256(raw).hexdigest() != lock_sha:
        raise ValueError('lock digest mismatch')
    doc = json.loads(raw.decode('utf-8'), object_pairs_hook=_unique, parse_constant=_invalid)
    if not isinstance(doc, dict) or set(doc) != {'schema', 'wheels'} or doc['schema'] != 'offline-wheel-lock-v1':
        raise ValueError('invalid lock')
    rows = doc['wheels']
    if not isinstance(rows, list) or not 1 <= len(rows) <= MAX_WHEELS:
        raise ValueError('invalid wheel count')
    pins, names, lines = {}, set(), []
    for row in rows:
        if not isinstance(row, dict) or set(row) != {'name', 'version', 'filename', 'sha256'}:
            raise ValueError('invalid wheel entry')
        name, version, filename, digest = (row[k] for k in ('name', 'version', 'filename', 'sha256'))
        if (not all(isinstance(x, str) for x in (name, version, filename, digest))
                or not re.fullmatch(r'[A-Za-z0-9_.-]+', name)
                or not re.fullmatch(r'[A-Za-z0-9_.+!]+', version)
                or not re.fullmatch(r'[A-Za-z0-9_.+!-]+\.whl', filename)
                or not re.fullmatch(r'[0-9a-f]{64}', digest)):
            raise ValueError('invalid wheel fields')
        parts = filename[:-4].split('-')
        if len(parts) not in (5, 6) or _key(parts[0]) != _key(name) or parts[1] != version:
            raise ValueError('wheel name/version mismatch')
        key = _key(name)
        if key in pins or filename in names or key in ('pip', 'setuptools', 'wheel'):
            raise ValueError('duplicate or bootstrap package')
        path = wheels / filename
        if path.is_symlink() or not path.is_file() or not 0 < path.stat().st_size <= 2**30 or _sha(path) != digest:
            raise ValueError('wheel missing or digest mismatch')
        pins[key] = version
        names.add(filename)
        lines.append(f'{name}=={version} --hash=sha256:{digest}')
    if {p.name for p in wheels.iterdir()} != names:
        raise ValueError('unexpected wheelhouse entries')
    for row in source['dependencies']:
        if pins.get(_key(row['name'])) != row['required']:
            raise ValueError('direct dependency not locked to source pin')
    return target, wheels, pins, '\n'.join(sorted(lines)) + '\n'


def _run(args, cwd):
    # No inherited credentials, proxy, pip or Python path overrides.
    env = {k: v for k, v in os.environ.items() if k.upper() in
           ('SYSTEMROOT', 'WINDIR', 'COMSPEC', 'PATH', 'TEMP', 'TMP', 'TMPDIR', 'LANG', 'LC_ALL')}
    env['PIP_CONFIG_FILE'] = os.devnull
    return subprocess.run(args, cwd=cwd, env=env, capture_output=True, check=True, timeout=300).stdout


def initialize(checkout, commit, wheelhouse, lock_path, lock_sha, destination):
    target, wheels, pins, requirements = plan(checkout, commit, wheelhouse, lock_path, lock_sha, destination)
    target.mkdir(mode=0o700)  # Exclusive; never reuse or delete a previous environment.
    marker = target / 'INCOMPLETE'
    marker.write_text('Installation not verified. Do not start.\n', encoding='utf-8')
    req = target / 'locked-requirements.txt'
    req.write_text(requirements, encoding='utf-8')
    venv = target / 'env'
    _run([sys.executable, '-I', '-B', '-m', 'venv', '--copies', str(venv)], target)
    python = venv / ('Scripts/python.exe' if os.name == 'nt' else 'bin/python')
    pip = [str(python), '-I', '-B', '-m', 'pip', '--isolated', '--disable-pip-version-check']
    _run(pip + ['install', '--no-index', '--no-deps', '--no-cache-dir', '--only-binary=:all:',
                '--require-hashes', '--find-links', str(wheels), '-r', str(req)], target)
    _run(pip + ['check'], target)
    script = "import importlib.metadata as m,json,re; print(json.dumps({re.sub(r'[-_.]+','-',d.metadata['Name']).lower():d.version for d in m.distributions()}))"
    installed = json.loads(_run([str(python), '-I', '-B', '-c', script], target))
    if {k: v for k, v in installed.items() if k != 'pip'} != pins:
        raise ValueError('installed packages differ from lock')
    report = {'schema': 'offline-environment-v1', 'status': 'ENVIRONMENT_VERIFIED_NOT_AUTHORIZED',
              'source_commit': commit, 'lock_sha256': lock_sha, 'installed': installed,
              'network_isolation_verified': False, 'service_start_authorized': False,
              'deployment_authorized': False}
    (target / 'result.json').write_text(json.dumps(report, indent=2), encoding='utf-8')
    marker.unlink()
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('checkout', type=Path)
    parser.add_argument('commit')
    parser.add_argument('wheelhouse', type=Path)
    parser.add_argument('lock', type=Path)
    parser.add_argument('lock_sha256')
    parser.add_argument('destination', type=Path)
    parser.add_argument('--initialize', action='store_true')
    args = parser.parse_args(argv)
    values = (args.checkout, args.commit, args.wheelhouse, args.lock, args.lock_sha256, args.destination)
    try:
        if args.initialize:
            report = initialize(*values)
        else:
            _, _, pins, _ = plan(*values)
            report = {'status': 'PLAN_OK_NOT_AUTHORIZED', 'locked_packages': pins, 'deployment_authorized': False}
    except (OSError, ValueError, TypeError, RuntimeError, subprocess.SubprocessError, RecursionError):
        print(json.dumps({'status': 'BLOCKED_OR_INCOMPLETE', 'deployment_authorized': False}))
        return 1
    print(json.dumps(report, indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
