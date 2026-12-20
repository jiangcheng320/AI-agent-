"""Substring leak scan for the Ark API key over daily_run out/ and logs. Hit counts only."""
from __future__ import annotations

import json
import os
import stat
import sys
from pathlib import Path

if __name__ == "__main__":
    from activation import require_live_hooks_path

    require_live_hooks_path(__file__)

OFFICIAL = Path.home() / ".config/ttauto/secrets/ark_api_key"
ROOTS = [
    Path("/workspace/daily_run/out"),
    Path("/workspace/daily_run/logs"),
    Path("/workspace/daily_run/hooks"),
    Path("/workspace/daily_run/daily_prepare.sh"),
    Path("/workspace/daily_run/env.sh"),
]


def load_needles() -> tuple[bytes, bytes]:
    st = OFFICIAL.lstat()
    if st.st_uid != os.getuid():
        raise SystemExit("leak_scan: official key file owner is not the current user")
    if stat.S_IMODE(st.st_mode) != 0o600:
        raise SystemExit("leak_scan: official key file mode is not 600")
    data = OFFICIAL.read_bytes()
    if data.endswith(b"\r\n"):
        data = data[:-2]
    elif data.endswith(b"\n"):
        data = data[:-1]
    if not data or any(b < 0x21 or b > 0x7E for b in data):
        raise SystemExit("leak_scan: official key file content rejected")
    mid = data[len(data)//2 - 8 : len(data)//2 + 8]
    return data, mid


def scan_file(path: Path, needles: list[bytes]) -> int:
    try:
        blob = path.read_bytes()
    except (OSError, PermissionError):
        return 0
    return sum(blob.count(n) for n in needles if n)


def iter_files(root: Path):
    if root.is_file():
        yield root
        return
    if not root.exists():
        return
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in {".git", "__pycache__", ".venv"}]
        for fn in filenames:
            yield Path(dirpath) / fn


def main() -> int:
    full, mid = load_needles()
    needles = [full, mid]
    areas = {}
    total = 0
    files = 0
    hit_paths = []
    for root in ROOTS:
        hits = 0
        nfiles = 0
        paths = []
        for p in iter_files(root):
            nfiles += 1
            files += 1
            c = scan_file(p, needles)
            if c:
                hits += c
                total += c
                paths.append(str(p))
                hit_paths.append(str(p))
        areas[str(root)] = {"files_scanned": nfiles, "hit_count": hits, "hit_paths": paths}
    out = {
        "tag": "daily_run-ark-key-leak-scan",
        "needles": ["full_key", "middle_16"],
        "official_key_file_excluded_from_hits": True,
        "files_scanned": files,
        "total_hit_count": total,
        "total_hit_paths": hit_paths,
        "areas": areas,
    }
    dest = Path("/workspace/daily_run/logs/leak_scan.json")
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(json.dumps(out, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"total_hit_count": total, "files_scanned": files, "areas": {k: v["hit_count"] for k, v in areas.items()}}, ensure_ascii=False))
    return 0 if total == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
