"""Private, offline Git bundle handoff. Never installs or starts the application."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess


def _git(root, *args):
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith('GIT_')}
    env.update(GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT='0',
               GIT_NO_REPLACE_OBJECTS='1')
    return subprocess.run(['git', '-C', str(root), '-c', 'core.hooksPath=' + os.devnull,
                           '-c', 'core.autocrlf=false', '-c', 'core.attributesFile=' + os.devnull,
                           '-c', 'protocol.allow=never', '-c', 'protocol.file.allow=always', *args],
                          env=env, check=True, capture_output=True, timeout=180).stdout


def _absolute(path):
    p = Path(path)
    if not p.is_absolute() or '..' in p.parts:
        raise ValueError('absolute path required')
    for part in (p, *p.parents):
        if part.is_symlink() or getattr(part, 'is_junction', lambda: False)():
            raise ValueError('linked path refused')
    return p


def _digest(path):
    if not path.is_file() or path.is_symlink():
        raise ValueError('regular bundle required')
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def _commit(value):
    if not re.fullmatch('[0-9a-f]{40}', value):
        raise ValueError('full commit required')


def _destination(path, source):
    p = _absolute(path)
    if p.exists() or not p.parent.is_dir() or p == source or source in p.parents or p in source.parents:
        raise ValueError('new disjoint destination required')
    p.mkdir(mode=0o700)
    (p / 'INCOMPLETE').write_text('Handoff incomplete. Do not use.\n', encoding='utf-8')
    return p


def _head(bundle, expected):
    rows = _git(bundle.parent, 'bundle', 'list-heads', str(bundle)).decode().splitlines()
    if rows != [expected + ' HEAD']:
        raise ValueError('unexpected bundle head')


def _source(root, expected):
    from ops.baseline_preflight import inspect
    if not inspect(root, expected)['source_ok']:
        raise ValueError('source verification failed')


def _finish(dest, report):
    with (dest / 'handoff.json').open('x', encoding='utf-8') as stream:
        json.dump(report, stream, indent=2)
        stream.flush()
        os.fsync(stream.fileno())
    (dest / 'INCOMPLETE').unlink()
    return report


def export_bundle(checkout, expected, destination):
    _commit(expected)
    root = _absolute(checkout)
    _source(root, expected)
    dest = _destination(destination, root)
    bundle = dest / 'source.bundle'
    _git(root, 'bundle', 'create', str(bundle), 'HEAD')
    _head(bundle, expected)
    _source(root, expected)
    return _finish(dest, {'status': 'PRIVATE_BUNDLE_CREATED', 'commit': expected,
                          'bundle_sha256': _digest(bundle), 'contains_git_history': True,
                          'deployment_authorized': False})


def import_bundle(bundle_path, expected, sha256, destination):
    _commit(expected)
    bundle = _absolute(bundle_path)
    if not re.fullmatch('[0-9a-f]{64}', sha256) or _digest(bundle) != sha256:
        raise ValueError('bundle digest mismatch')
    dest = _destination(destination, bundle.parent)
    # Use a private copy, and verify it before Git consumes it.
    local = dest / 'source.bundle'
    with bundle.open('rb') as src, local.open('xb') as dst:
        shutil.copyfileobj(src, dst)
    if _digest(local) != sha256:
        raise ValueError('bundle changed during copy')
    _head(local, expected)
    root = dest / 'checkout'
    root.mkdir()
    _git(root, 'init', '--template=')
    _git(root, 'bundle', 'verify', str(local))
    _git(root, 'fetch', '--no-tags', str(local), 'HEAD:refs/heads/handoff')
    _git(root, 'checkout', '--detach', expected)
    _source(root, expected)
    return _finish(dest, {'status': 'SOURCE_VERIFIED_NOT_AUTHORIZED', 'commit': expected,
                          'bundle_sha256': sha256, 'checkout': 'checkout',
                          'dependencies_verified': False, 'deployment_authorized': False})


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='action', required=True)
    e = sub.add_parser('export')
    e.add_argument('checkout', type=Path)
    e.add_argument('commit')
    e.add_argument('destination', type=Path)
    i = sub.add_parser('import')
    i.add_argument('bundle', type=Path)
    i.add_argument('commit')
    i.add_argument('sha256')
    i.add_argument('destination', type=Path)
    a = parser.parse_args(argv)
    try:
        report = (export_bundle(a.checkout, a.commit, a.destination) if a.action == 'export'
                  else import_bundle(a.bundle, a.commit, a.sha256, a.destination))
    except (Exception, KeyboardInterrupt) as exc:
        print(json.dumps({'status': 'BLOCKED_OR_INCOMPLETE', 'error_type': type(exc).__name__,
                          'deployment_authorized': False}))
        return 1
    print(json.dumps(report, indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
