"""Verify a private source ZIP against a separately trusted Git tree, without extraction."""
import argparse
import hashlib
import json
from pathlib import Path
import re
import stat
import sys
import zipfile

MAX_FILES = 20000
MAX_BYTES = 128 * 1024 * 1024
MAX_MANIFEST = 4 * 1024 * 1024


def _sha(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{40}", value):
        raise ValueError("invalid Git SHA-1")
    return value


def _parts(path):
    if not isinstance(path, str) or not path or len(path) > 4096:
        raise ValueError("invalid source path")
    parts = path.split("/")
    if any(not p or p in (".", "..") or p.casefold() == ".git" or
           any(c in p for c in "\\:\x00") for p in parts):
        raise ValueError("unsafe source path")
    return parts


def _object_sha(kind, data):
    return hashlib.sha1(f"{kind} {len(data)}\0".encode("ascii") + data).hexdigest()


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate manifest key")
        result[key] = value
    return result


def _tree_sha(node):
    rows = []
    for name, item in node.items():
        is_dir = isinstance(item, dict)
        mode, sha = ("40000", _tree_sha(item)) if is_dir else item
        raw_name = name.encode("utf-8")
        rows.append((raw_name + (b"/" if is_dir else b""),
                     mode.encode("ascii") + b" " + raw_name + b"\0" + bytes.fromhex(sha)))
    return _object_sha("tree", b"".join(value for _, value in sorted(rows)))


def checked_manifest(doc, *, commit, tree):
    """Reconstruct the Git tree; trust the commit/tree binding only from the caller."""
    _sha(commit)
    _sha(tree)
    if (not isinstance(doc, dict) or set(doc) != {"schema", "commit", "tree", "files"}
            or doc["schema"] != "private-source-manifest-v1"
            or doc["commit"] != commit or doc["tree"] != tree):
        raise ValueError("manifest baseline mismatch")
    entries = doc["files"]
    if not isinstance(entries, list) or not 1 <= len(entries) <= MAX_FILES:
        raise ValueError("manifest file count out of range")
    files, root, total = {}, {}, 0
    for row in entries:
        if not isinstance(row, dict) or set(row) != {"path", "mode", "sha", "size"}:
            raise ValueError("invalid manifest entry")
        name, mode, sha, size = (row[k] for k in ("path", "mode", "sha", "size"))
        parts = _parts(name)
        _sha(sha)
        if mode not in ("100644", "100755") or type(size) is not int or not 0 <= size <= MAX_BYTES:
            raise ValueError("unsupported source entry")
        total += size
        if total > MAX_BYTES or name in files:
            raise ValueError("duplicate path or source size limit")
        files[name] = (mode, sha, size)
        node = root
        for part in parts[:-1]:
            node = node.setdefault(part, {})
            if not isinstance(node, dict):
                raise ValueError("file/directory collision")
        if parts[-1] in node:
            raise ValueError("file/directory collision")
        node[parts[-1]] = (mode, sha)
    if _tree_sha(root) != tree:
        raise ValueError("manifest does not reconstruct trusted tree")
    return files


def verify_archive(archive, manifest, *, commit, tree, prefix=""):
    """Check ZIP bytes directly; no extraction, checkout, installation or authorization."""
    files = checked_manifest(manifest, commit=commit, tree=tree)
    if prefix and len(_parts(prefix)) != 1:
        raise ValueError("prefix must be one directory name")
    archive = Path(archive)
    if archive.is_symlink() or not archive.is_file() or archive.stat().st_size > MAX_BYTES:
        raise ValueError("archive unavailable or oversized")
    parents = set()
    for name in files:
        parts = name.split("/")
        parents.update("/".join(parts[:i]) for i in range(1, len(parts)))
    seen, verified, mode_count = set(), set(), 0
    with zipfile.ZipFile(archive) as bundle:
        infos = bundle.infolist()
        if len(infos) > MAX_FILES * 4:
            raise ValueError("archive entry limit")
        for info in infos:
            name = info.orig_filename
            if name != info.filename or name in seen or info.flag_bits & 1:
                raise ValueError("duplicate, malformed or encrypted ZIP entry")
            seen.add(name)
            is_dir = info.is_dir()
            raw_name = name[:-1] if is_dir else name
            parts = _parts(raw_name)
            if prefix:
                if parts[0] != prefix:
                    raise ValueError("unexpected archive root")
                parts = parts[1:]
            name = "/".join(parts)
            mode = info.external_attr >> 16 if info.create_system == 3 else 0
            kind = stat.S_IFMT(mode)
            if is_dir:
                if kind not in (0, stat.S_IFDIR) or info.file_size or (name not in parents and not (prefix and not name)):
                    raise ValueError("unexpected archive directory")
                continue
            if kind not in (0, stat.S_IFREG) or name not in files or name in verified:
                raise ValueError("unexpected archive file")
            expected_mode, sha, size = files[name]
            if info.file_size != size:
                raise ValueError("archive size mismatch")
            if mode:
                if bool(mode & stat.S_IXUSR) != (expected_mode == "100755"):
                    raise ValueError("archive executable mode mismatch")
                mode_count += 1
            digest = hashlib.sha1(f"blob {size}\0".encode("ascii"))
            remaining = size
            with bundle.open(info) as stream:
                while remaining:
                    data = stream.read(min(remaining, 65536))
                    if not data:
                        raise ValueError("truncated archive entry")
                    digest.update(data)
                    remaining -= len(data)
                if stream.read(1):
                    raise ValueError("oversized archive entry")
            if digest.hexdigest() != sha:
                raise ValueError("archive blob mismatch")
            verified.add(name)
    if verified != set(files):
        raise ValueError("missing archive files")
    modes_ok = mode_count == len(files)
    return {"status": "SOURCE_ARCHIVE_VERIFIED_NOT_CHECKOUT" if modes_ok else "SOURCE_BYTES_VERIFIED_MODE_UNVERIFIED",
            "commit": commit, "tree": tree, "verified_files": len(verified),
            "verified_bytes": sum(row[2] for row in files.values()), "mode_checked_files": mode_count,
            "source_bytes_verified": True, "executable_modes_verified": modes_ok,
            "git_checkout_verified": False, "dependencies_verified": False, "deployment_authorized": False}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("--commit", required=True)
    parser.add_argument("--tree", required=True)
    parser.add_argument("--prefix", default="")
    args = parser.parse_args(argv)
    try:
        with args.manifest.open("rb") as stream:
            raw = stream.read(MAX_MANIFEST + 1)
        if len(raw) > MAX_MANIFEST:
            raise ValueError("manifest size limit")
        doc = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique)
        result = verify_archive(args.archive, doc, commit=args.commit, tree=args.tree, prefix=args.prefix)
    except (OSError, ValueError, TypeError, OverflowError, RecursionError, zipfile.BadZipFile, RuntimeError, NotImplementedError):
        print(json.dumps({"status": "BLOCKED", "deployment_authorized": False}))
        return 2
    print(json.dumps(result, indent=2))
    return 0 if result["executable_modes_verified"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
