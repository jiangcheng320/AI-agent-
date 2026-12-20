"""变异验证：临时撤掉 `_create()` 的异常收口，确认对应用例真的会失败。

用法：
    python scripts/_v420a1_mutation.py --mutate
    python scripts/_v420a1_mutation.py --restore
"""
from __future__ import annotations

import argparse
import hashlib
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TARGET = ROOT / "content_quality" / "seal_key.py"
ORIG = ROOT / "reports" / "v420a1_work" / "seal_key.py.orig"

MUTATED = "    except OSError:\n        raise\n"


def sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--mutate", action="store_true")
    ap.add_argument("--restore", action="store_true")
    args = ap.parse_args()

    if args.mutate:
        ORIG.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(TARGET, ORIG)
        text = TARGET.read_text(encoding="utf-8")
        start = text.index("    except OSError as exc:\n        # V4.2-A.1")
        end = text.index("        raise SealKeyError(f\"无法创建密钥文件", start)
        end = text.index("\n", end) + 1
        TARGET.write_bytes((text[:start] + MUTATED + text[end:]).encode("utf-8"))
        print("mutated; orig_sha =", sha(ORIG), "mutant_sha =", sha(TARGET))
        return 0

    if args.restore:
        shutil.copy2(ORIG, TARGET)
        ok = sha(TARGET) == sha(ORIG)
        print("restored; sha =", sha(TARGET), "byte_exact =", ok)
        return 0 if ok else 5
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
