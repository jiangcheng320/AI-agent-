"""V4.2-A 环境探测：本机是否具备"安全保存密钥"的可靠条件。

只做只读/临时目录探测，不触碰生产库、不写项目目录（临时文件写完即删）。

探测项：

1. Windows DPAPI（``CryptProtectData`` / ``CryptUnprotectData``）能否通过 ctypes 调用；
2. 加密后再解密是否得到同一份密钥字节（往返一致）；
3. 用**错误**的 blob 解密是否被拒（确保不是"假 DPAPI"）；
4. POSIX 权限位能否真正落到 0600；
5. 当前用户密钥目录（``%LOCALAPPDATA%``）是否可写。

结论写入 ``reports/_v420a_env_probe.json``。
"""
from __future__ import annotations

import base64
import ctypes
import json
import os
import sys
import tempfile
from ctypes import wintypes
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


class DATA_BLOB(ctypes.Structure):
    _fields_ = [("cbData", wintypes.DWORD),
                ("pbData", ctypes.POINTER(ctypes.c_char))]


def _to_blob(data: bytes) -> DATA_BLOB:
    buf = ctypes.create_string_buffer(data, len(data))
    return DATA_BLOB(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))


def _from_blob(blob: DATA_BLOB) -> bytes:
    return ctypes.string_at(blob.pbData, blob.cbData)


def _protect(data: bytes, entropy: bytes = b"ttauto-seal-v420a") -> bytes:
    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    blob_in, blob_entropy, blob_out = _to_blob(data), _to_blob(entropy), DATA_BLOB()
    ok = crypt32.CryptProtectData(
        ctypes.byref(blob_in), "ttauto-seal", ctypes.byref(blob_entropy),
        None, None, 0, ctypes.byref(blob_out))
    if not ok:
        raise OSError(ctypes.get_last_error(), "CryptProtectData 失败")
    try:
        return _from_blob(blob_out)
    finally:
        kernel32.LocalFree(blob_out.pbData)


def _unprotect(data: bytes, entropy: bytes = b"ttauto-seal-v420a") -> bytes:
    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    blob_in, blob_entropy, blob_out = _to_blob(data), _to_blob(entropy), DATA_BLOB()
    ok = crypt32.CryptUnprotectData(
        ctypes.byref(blob_in), None, ctypes.byref(blob_entropy),
        None, None, 0, ctypes.byref(blob_out))
    if not ok:
        raise OSError(ctypes.get_last_error(), "CryptUnprotectData 失败")
    try:
        return _from_blob(blob_out)
    finally:
        kernel32.LocalFree(blob_out.pbData)


def probe_dpapi() -> dict:
    out: dict = {"platform": sys.platform}
    secret = os.urandom(32)
    try:
        blob = _protect(secret)
    except Exception as exc:                     # noqa: BLE001
        out.update(available=False, error=f"{type(exc).__name__}: {exc}")
        return out
    out["available"] = True
    out["cipher_len"] = len(blob)
    out["plain_in_ciphertext"] = secret in blob
    try:
        out["roundtrip_ok"] = _unprotect(blob) == secret
    except Exception as exc:                     # noqa: BLE001
        out.update(roundtrip_ok=False, roundtrip_error=f"{type(exc).__name__}: {exc}")
    # 篡改一位后必须解不开
    broken = bytearray(blob)
    broken[-1] ^= 0xFF
    try:
        got = _unprotect(bytes(broken))
        out["tampered_rejected"] = got != secret
    except Exception:                            # noqa: BLE001
        out["tampered_rejected"] = True
    # 不同 entropy 必须解不开
    try:
        got = _unprotect(blob, entropy=b"other")
        out["wrong_entropy_rejected"] = got != secret
    except Exception:                            # noqa: BLE001
        out["wrong_entropy_rejected"] = True
    return out


def probe_file_perms() -> dict:
    out: dict = {}
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "k.bin"
        fd = os.open(p, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        try:
            os.write(fd, os.urandom(32))
        finally:
            os.close(fd)
        st = p.stat()
        out["mode_octal"] = oct(st.st_mode & 0o777)
        out["mode_is_0600"] = (st.st_mode & 0o777) == 0o600
        # 尝试用 chmod 收紧一个 0644 文件，看能否真正生效
        p2 = Path(td) / "k2.bin"
        p2.write_bytes(b"x")
        try:
            os.chmod(p2, 0o600)
            out["chmod_effective"] = (p2.stat().st_mode & 0o777) == 0o600
        except Exception as exc:                 # noqa: BLE001
            out.update(chmod_effective=False, chmod_error=f"{type(exc).__name__}: {exc}")
        out["same_volume_writable"] = os.access(td, os.W_OK)
    return out


def probe_keydir() -> dict:
    base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    target = Path(base) / "ttauto" / "seal"
    out = {"localappdata": base, "target": str(target)}
    try:
        target.mkdir(parents=True, exist_ok=True)
        probe = target / ".write-probe"
        probe.write_bytes(b"1")
        probe.unlink()
        out["writable"] = True
    except Exception as exc:                     # noqa: BLE001
        out.update(writable=False, error=f"{type(exc).__name__}: {exc}")
    return out


def main() -> int:
    result = {
        "tag": "v420a-env-probe",
        "dpapi": probe_dpapi(),
        "file_perms": probe_file_perms(),
        "keydir": probe_keydir(),
    }
    target = ROOT / "reports" / "_v420a_env_probe.json"
    target.write_text(json.dumps(result, ensure_ascii=False, indent=2),
                      encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False, indent=2))
    dpapi = result["dpapi"]
    ok = bool(dpapi.get("available") and dpapi.get("roundtrip_ok")
              and dpapi.get("tampered_rejected") and dpapi.get("wrong_entropy_rejected"))
    print("\nDPAPI 可用且行为正确：", ok)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
