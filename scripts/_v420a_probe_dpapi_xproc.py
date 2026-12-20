"""关键可行性验证：DPAPI 用户作用域密钥能否**跨进程**加解密。

如果这一步不成立，R-02 的"持久密钥 + 跨进程验证"就没有可靠条件，
必须按指令报告阻塞，而不是退化成弱方案。

流程：
  父进程 CryptProtectData(32 字节随机) -> 写临时文件
  子进程（独立解释器）CryptUnprotectData -> 比对是否一致
  子进程再自己 Protect 一份 -> 父进程 Unprotect -> 比对

结果写入 ``reports/_v420a_dpapi_xproc.json``。
"""
from __future__ import annotations

import base64
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts._v420a_probe_env import _protect, _unprotect   # noqa: E402

CHILD = r"""
import base64, json, sys
sys.path.insert(0, r"{root}")
from scripts._v420a_probe_env import _protect, _unprotect
src = json.loads(open(r"{infile}", encoding="utf-8").read())
blob = base64.b64decode(src["cipher"])
try:
    plain = _unprotect(blob)
    ok = plain.hex() == src["plain_hex"]
    err = ""
except Exception as exc:
    ok, err = False, type(exc).__name__ + ": " + str(exc)
mine = _protect(plain) if ok else b""
open(r"{outfile}", "w", encoding="utf-8").write(json.dumps(
    {{"child_decrypt_ok": ok, "error": err,
      "child_cipher": base64.b64encode(mine).decode(),
      "pid": __import__("os").getpid()}}, ensure_ascii=False))
"""


def main() -> int:
    secret = os.urandom(32)
    cipher = _protect(secret)
    out: dict = {
        "scope": "dpapi-user",
        "parent_pid": os.getpid(),
        "cipher_len": len(cipher),
        "plain_in_cipher": secret in cipher,
    }
    with tempfile.TemporaryDirectory() as td:
        infile = Path(td) / "in.json"
        outfile = Path(td) / "out.json"
        infile.write_text(json.dumps({
            "cipher": base64.b64encode(cipher).decode(),
            "plain_hex": secret.hex(),
        }), encoding="utf-8")
        script = CHILD.format(root=str(ROOT), infile=str(infile), outfile=str(outfile))
        proc = subprocess.run([sys.executable, "-c", script],
                              capture_output=True, text=True, timeout=120)
        out["child_returncode"] = proc.returncode
        out["child_stderr"] = (proc.stderr or "").strip()[-400:]
        if outfile.is_file():
            child = json.loads(outfile.read_text(encoding="utf-8"))
            out["child"] = child
            out["cross_process_decrypt_ok"] = bool(child.get("child_decrypt_ok"))
            if child.get("child_cipher"):
                try:
                    back = _unprotect(base64.b64decode(child["child_cipher"]))
                    out["parent_decrypts_child_cipher"] = back == secret
                except Exception as exc:       # noqa: BLE001
                    out.update(parent_decrypts_child_cipher=False,
                               parent_error=f"{type(exc).__name__}: {exc}")
        else:
            out["cross_process_decrypt_ok"] = False

    target = ROOT / "reports" / "_v420a_dpapi_xproc.json"
    target.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(out, ensure_ascii=False, indent=2))
    ok = bool(out.get("cross_process_decrypt_ok")
              and out.get("parent_decrypts_child_cipher"))
    print("\nDPAPI 跨进程一致：", ok)
    return 0 if ok else 2


if __name__ == "__main__":
    raise SystemExit(main())
