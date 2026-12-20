"""Describe a trusted, pre-resolved local wheelhouse without installing packages."""
import argparse
import hashlib
import json
from pathlib import Path
import re
import sys
import zipfile
from email.parser import BytesParser
from email import policy

from ops.baseline_preflight import inspect

MAX_WHEELS = 256
MAX_METADATA = 1024 * 1024


def _directory(value):
    path = Path(value)
    if not path.is_absolute() or '..' in path.parts or not path.is_dir():
        raise ValueError('existing absolute directory required')
    if any(p.is_symlink() or getattr(p, 'is_junction', lambda: False)() for p in (path, *path.parents)):
        raise ValueError('linked directory refused')
    return path.resolve(strict=True)


def _key(name):
    return re.sub(r'[-_.]+', '-', name).lower()


def _wheel(path):
    filename = path.name
    if (path.is_symlink() or not path.is_file() or not 0 < path.stat().st_size <= 2**30
            or not re.fullmatch(r'[A-Za-z0-9_.+!-]+\.whl', filename)):
        raise ValueError('unsupported wheelhouse entry')
    parts = filename[:-4].split('-')
    if len(parts) not in (5, 6) or not re.fullmatch(r'[A-Za-z0-9_.]+', parts[0]) or not re.fullmatch(r'[A-Za-z0-9_.+!]+', parts[1]):
        raise ValueError('invalid wheel filename')
    # Read only bounded metadata; never extract or import the wheel.
    with path.open('rb') as stream:
        digest = hashlib.file_digest(stream, 'sha256').hexdigest()
        stream.seek(0)
        with zipfile.ZipFile(stream) as z:
            entries = [i for i in z.infolist() if i.filename.endswith('.dist-info/METADATA')]
            expected = parts[0] + '-' + parts[1] + '.dist-info/METADATA'
            if len(entries) != 1 or entries[0].filename != expected or not 0 < entries[0].file_size <= MAX_METADATA:
                raise ValueError('invalid wheel metadata entry')
            with z.open(entries[0]) as metadata:
                raw = metadata.read(MAX_METADATA + 1)
            if len(raw) > MAX_METADATA:
                raise ValueError('oversized metadata')
            doc = BytesParser(policy=policy.default).parsebytes(raw, headersonly=True)
            names, versions = doc.get_all('Name', []), doc.get_all('Version', [])
            if len(names) != 1 or len(versions) != 1:
                raise ValueError('ambiguous metadata identity')
            name, version = str(names[0]), str(versions[0])
            if (not re.fullmatch(r'[A-Za-z0-9_.-]+', name) or _key(name) != _key(parts[0])
                    or version != parts[1]):
                raise ValueError('wheel metadata identity mismatch')
    return {'name': name, 'version': version, 'filename': filename, 'sha256': digest}


def build(checkout, commit, wheelhouse):
    root, wheels = _directory(checkout), _directory(wheelhouse)
    if root == wheels or root in wheels.parents or wheels in root.parents:
        raise ValueError('separate wheelhouse required')
    source = inspect(root, commit)
    if not source['source_ok']:
        raise ValueError('source not verified')
    paths = sorted(wheels.iterdir())
    if not 1 <= len(paths) <= MAX_WHEELS:
        raise ValueError('invalid wheel count')
    rows, seen = [], {}
    for path in paths:
        row = _wheel(path)
        key = _key(row['name'])
        if key in seen or key in ('pip', 'setuptools', 'wheel'):
            raise ValueError('duplicate or bootstrap package')
        seen[key] = row['version']
        rows.append(row)
    for pin in source['dependencies']:
        if seen.get(_key(pin['name'])) != pin['required']:
            raise ValueError('direct dependency missing or mismatched')
    # This lock records local bytes, not package provenance or dependency closure.
    return (json.dumps({'schema': 'offline-wheel-lock-v1', 'wheels': rows},
                       ensure_ascii=True, indent=2, sort_keys=True) + '\n').encode('utf-8')


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('checkout', type=Path)
    parser.add_argument('commit')
    parser.add_argument('wheelhouse', type=Path)
    args = parser.parse_args(argv)
    try:
        raw = build(args.checkout, args.commit, args.wheelhouse)
    except Exception as exc:
        print(json.dumps({'status': 'BLOCKED', 'error_type': type(exc).__name__,
                          'deployment_authorized': False}), file=sys.stderr)
        return 1
    print('Local lock SHA256: ' + hashlib.sha256(raw).hexdigest(), file=sys.stderr)
    sys.stdout.buffer.write(raw)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
