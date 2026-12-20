"""V4.2-A.1：密钥材料泄漏扫描。

把当前 active 密钥**解密到内存**，然后在项目内所有文本文件里搜它的三种常见形态：

* 十六进制（``key.hex()``）
* base64（``b64encode(key)``）
* base64 去填充

**只做比对，不打印任何材料。** 命中即视为泄漏，脚本返回非零。
"""
from __future__ import annotations

import base64
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

SKIP_DIRS = {".git", "__pycache__", ".pytest_cache", "node_modules", ".venv"}
SKIP_EXT = {".db", ".png", ".jpg", ".jpeg", ".webp", ".gif", ".mp4", ".zip",
            ".exe", ".dll", ".pyc", ".woff", ".woff2", ".ico"}


def main() -> int:
    from content_quality import seal_key

    ring = seal_key.load()
    forms = {
        "hex": ring.active.key.hex(),
        "base64": base64.b64encode(ring.active.key).decode("ascii"),
        "base64_nopad": base64.b64encode(ring.active.key).decode("ascii").rstrip("="),
    }
    hits = []
    scanned = 0
    for p in ROOT.rglob("*"):
        if not p.is_file():
            continue
        if any(part in SKIP_DIRS for part in p.parts):
            continue
        if p.suffix.lower() in SKIP_EXT:
            continue
        try:
            text = p.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        scanned += 1
        for name, needle in forms.items():
            if needle and needle in text:
                hits.append({"file": str(p.relative_to(ROOT)), "form": name})

    out = {
        "tag": "v420a1-leak-scan",
        "kid": ring.active.kid,
        "files_scanned": scanned,
        "forms_checked": list(forms),
        "hits": hits,
        "leak": bool(hits),
    }
    target = ROOT / "reports" / "_v420a1_leak_scan.json"
    target.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 1 if hits else 0


if __name__ == "__main__":
    raise SystemExit(main())
