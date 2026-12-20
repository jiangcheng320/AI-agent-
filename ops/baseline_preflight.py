"""Read-only check of a disposable Git checkout and its pinned Python dependencies."""
import argparse
import hashlib
import importlib.metadata
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys


def git(root, *args):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_OPTIONAL_LOCKS="0", GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
               GIT_NO_REPLACE_OBJECTS="1")
    return subprocess.run(["git", "-C", str(root), *args], env=env,
                          capture_output=True, check=True, timeout=30).stdout


def blob_sha(path):
    data = path.read_bytes()
    return hashlib.sha1(f"blob {len(data)}\0".encode() + data).hexdigest()


def dependency_report(text, version=importlib.metadata.version):
    rows = []
    seen = set()
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        match = re.fullmatch(r"([A-Za-z0-9_.-]+)==([A-Za-z0-9_.+!-]+)", line)
        if not match:
            raise ValueError("unsupported requirement")
        name, required = match.groups()
        key = re.sub(r"[-_.]+", "-", name).lower()
        if key in seen:
            raise ValueError("duplicate requirement")
        seen.add(key)
        try:
            actual = version(name)
        except importlib.metadata.PackageNotFoundError:
            actual = None
        rows.append({"name": name, "required": required, "installed": actual,
                     "status": "MATCH" if actual == required else "MISSING" if actual is None else "MISMATCH"})
    if not rows:
        raise ValueError("empty requirements")
    return rows


def inspect(root, expected, version=importlib.metadata.version):
    if not re.fullmatch(r"[0-9a-f]{40}", expected):
        raise ValueError("expected full SHA-1 commit")
    root = root.resolve(strict=True)
    if Path(os.fsdecode(git(root, "rev-parse", "--show-toplevel")).strip()).resolve() != root:
        raise ValueError("root is not checkout root")
    head = git(root, "rev-parse", "HEAD").decode().strip()
    tracked = {}
    for entry in git(root, "ls-tree", "-r", "-z", "HEAD").split(b"\0"):
        if not entry:
            continue
        info, name = entry.split(b"\t", 1)
        mode, kind, sha = info.decode().split()
        if kind != "blob" or mode not in ("100644", "100755"):
            raise ValueError("unsupported tracked entry")
        tracked[os.fsdecode(name)] = (sha, mode)
    actual = set()
    links = 0
    def walk_error(exc):
        raise exc
    for directory, dirs, files in os.walk(root, followlinks=False, onerror=walk_error):
        parent = Path(directory)
        if parent == root and ".git" in dirs:
            dirs.remove(".git")
        for name in list(dirs):
            if (parent / name).is_symlink() or getattr(parent / name, "is_junction", lambda: False)():
                dirs.remove(name)
                links += 1
        for name in files:
            p = parent / name
            if parent == root and name == ".git":
                continue
            if p.is_symlink() or getattr(p, "is_junction", lambda: False)() or not p.is_file():
                links += 1
                continue
            actual.add(p.relative_to(root).as_posix())
    missing = set(tracked) - actual
    extras = actual - set(tracked)
    common = actual & set(tracked)
    changed = sum(blob_sha(root / name) != tracked[name][0] for name in common)
    mode_checked = os.name == "posix"
    mode_mismatches = (sum(bool((root / name).stat().st_mode & stat.S_IXUSR) != (tracked[name][1] == "100755")
                           for name in common) if mode_checked else None)
    source_ok = head == expected and not (missing or extras or changed or links or mode_mismatches)
    dependencies = []
    # Never parse an unverified requirements file or a dirty checkout.
    if source_ok:
        if "requirements.txt" not in tracked:
            raise ValueError("missing tracked requirements")
        dependencies = dependency_report((root / "requirements.txt").read_text(encoding="utf-8"), version)
    dep_ok = bool(dependencies) and all(r["status"] == "MATCH" for r in dependencies)
    return {"status": "PREFLIGHT_OK" if source_ok and dep_ok else "BLOCKED",
            "expected_commit": expected, "head": head, "tracked_files": len(tracked),
            "missing_files": len(missing), "extra_files": len(extras), "changed_files": changed,
            "unsupported_paths": links, "executable_mode_checked": mode_checked,
            "mode_mismatches": mode_mismatches, "source_ok": source_ok, "python": sys.version.split()[0],
            "dependencies": dependencies, "dependencies_ok": dep_ok,
            "note": "Read-only checks only; not a test run or proof of network/credential isolation."}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--commit", required=True)
    args = parser.parse_args(argv)
    try:
        result = inspect(args.root, args.commit)
    except (OSError, ValueError, subprocess.SubprocessError):
        print(json.dumps({"status": "INVALID_INPUT", "note": "Cannot verify checkout or requirements"}))
        return 2
    print(json.dumps(result, indent=2))
    return 0 if result["status"] == "PREFLIGHT_OK" else 1


if __name__ == "__main__":
    raise SystemExit(main())
