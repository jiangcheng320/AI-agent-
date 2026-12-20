"""验证：把目录 ACL 收紧到「当前用户 + SYSTEM」后，本沙箱进程是否仍可读写。

结论决定 R-02 的默认策略（是否默认收紧 ACL）。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def icacls(path: Path, *args: str) -> tuple[int, str]:
    proc = subprocess.run(["icacls", str(path), *args],
                          capture_output=True, text=True, timeout=30)
    out = (proc.stdout or "") + (proc.stderr or "")
    try:                                   # 中文 Windows 输出可能非 UTF-8
        out = out.encode("latin-1", "ignore").decode("gbk", "ignore")
    except Exception:                      # noqa: BLE001
        pass
    return proc.returncode, out


def main() -> int:
    user = os.environ.get("USERNAME") or os.environ.get("USER") or ""
    out: dict = {"user": user}
    with tempfile.TemporaryDirectory() as td:
        d = Path(td) / "seal"
        d.mkdir()
        f = d / "k.bin"
        f.write_bytes(os.urandom(32))
        out["before"] = icacls(d)[1].strip()
        code, text = icacls(d, "/inheritance:r", "/grant:r", f"{user}:F",
                            "/grant:r", "SYSTEM:F")
        out["harden_exit"] = code
        out["harden_out"] = text.strip()
        out["after"] = icacls(d)[1].strip()
        # 收紧后本进程能否重读
        try:
            data = f.read_bytes()
            out["read_after_harden"] = len(data) == 32
        except Exception as exc:           # noqa: BLE001
            out.update(read_after_harden=False, read_error=f"{type(exc).__name__}: {exc}")
        try:
            (d / "probe2.bin").write_bytes(b"x")
            out["write_after_harden"] = True
        except Exception as exc:           # noqa: BLE001
            out.update(write_after_harden=False, write_error=f"{type(exc).__name__}: {exc}")
        # 子进程（同解释器）能否读
        code2 = subprocess.run(
            [sys.executable, "-c",
             f"import pathlib,sys;print(len(pathlib.Path(r'{f}').read_bytes()))"],
            capture_output=True, text=True)
        out["child_read_ok"] = code2.returncode == 0 and code2.stdout.strip() == "32"
        out["child_stderr"] = (code2.stderr or "").strip()[:200]
    target = ROOT / "reports" / "_v420a_acl_probe.json"
    target.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
