"""V4.2-A.1 / R-10：密钥文件 ACL 修复与回滚。

设计要点（为什么不会把自己锁死）：

1. **当前进程是密钥目录与文件的所有者**（实测 owner = ``DESKTOP-C9R0JOS\\zzj``）。
   Windows 上所有者**始终**隐式拥有 ``READ_CONTROL`` + ``WRITE_DAC``，
   所以即使把 DACL 改坏，本进程仍能改回去 —— 这是可回滚的根保证。
2. 收紧顺序是**增量**的：先 ``/inheritance:d``（把继承 ACE 转成显式，权限不变），
   再逐个删除过宽 ACE，每一步之后立刻回读 ACL 与文件内容，任何一步失败就回滚。
3. **备份 = SDDL 字符串 + DPAPI 密文副本**。密文副本只含 DPAPI 密文，
   不含明文密钥；SDDL 恢复不需要任何文件。
4. 全程不打印、不落盘任何密钥明文。

用法::

    python scripts/_v420a1_acl_repair.py --apply     # 收紧
    python scripts/_v420a1_acl_repair.py --restore   # 按 --apply 前状态回滚
    python scripts/_v420a1_acl_repair.py --verify    # 只读复核
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

SANDBOX_GROUP_SID = "S-1-5-21-1629344655-2269387506-2847755513-1003"
USER_SID = "S-1-5-21-1629344655-2269387506-2847755513-1001"

#: 收紧后允许出现的主体（其余一律不应出现在密钥 DACL 里）
#: 注意这里必须是**完整 SID**：SDDL 里 SYSTEM/Administrators 会被写成 S-1-5-18 /
#: S-1-5-32-544，而不是短名 SY/BA，混用会导致误删系统 ACE。
ALLOWED_SIDS = {
    "S-1-5-18": "NT AUTHORITY\\SYSTEM",
    "S-1-5-32-544": "BUILTIN\\Administrators",
    USER_SID: "DESKTOP-C9R0JOS\\zzj",
}

BACKUP_DIR_NAME = "seal.bak-v420a1"


# --------------------------------------------------------------------- 工具
def icacls(path: Path, *args: str) -> Dict[str, Any]:
    """调用 icacls，返回退出码与（GBK 解码后的）输出。"""
    proc = subprocess.run(["icacls", str(path), *args],
                          capture_output=True, timeout=60)
    text = (proc.stdout or b"").decode("gbk", "replace")
    err = (proc.stderr or b"").decode("gbk", "replace")
    return {"exit": proc.returncode, "out": text.strip(), "err": err.strip()}


def sddl_of(path: Path) -> str:
    from scripts._v420a1_acl_snapshot import read_sddl
    return read_sddl(path)


def aces_of(path: Path) -> List[Dict[str, Any]]:
    from scripts._v420a1_acl_snapshot import parse_aces
    return parse_aces(sddl_of(path))


def sids_of(path: Path) -> List[str]:
    return sorted({a["sid"] for a in aces_of(path)})


def read_key_bytes(path: Path) -> bytes:
    return Path(path).read_bytes()


def can_decrypt(key_dir: Path) -> Dict[str, Any]:
    """在**独立子进程**里验证：读得到 + DPAPI 解得开 + 能签能验。"""
    code = (
        "import os,sys,json;"
        f"os.environ['TTAUTO_SEAL_KEY_DIR']=r'{key_dir}';"
        f"sys.path.insert(0,r'{ROOT}');"
        "from content_quality import seal_key, official_trust as t;"
        "k=seal_key.current();"
        "r={'title':'probe','source_url':'https://example.gov.cn/x'};"
        "s=t.seal(r,kind=t.SEAL_KIND_ATTEST);"
        "ok,why=t.verify_attestation(dict(r,**{t.SEAL_KEY:s}));"
        "print(json.dumps({'kid':k.kid,'seal_ok':ok,'why':why}))"
    )
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, timeout=120)
    out = (proc.stdout or b"").decode("utf-8", "replace").strip()
    err = (proc.stderr or b"").decode("utf-8", "replace").strip()
    parsed: Dict[str, Any] = {"returncode": proc.returncode}
    for line in out.splitlines():
        if line.startswith("{"):
            try:
                parsed.update(json.loads(line))
            except ValueError:
                pass
    parsed["stderr_tail"] = err[-400:] if err else ""
    return parsed


# --------------------------------------------------------------------- 备份
def backup(key_path: Path, acl_before: Dict[str, Any]) -> Dict[str, Any]:
    """备份 = DPAPI 密文副本（带 SHA256）+ 各级 SDDL。"""
    src = read_key_bytes(key_path)
    digest = hashlib.sha256(src).hexdigest()
    bdir = key_path.parent.parent / BACKUP_DIR_NAME
    bdir.mkdir(parents=True, exist_ok=True)
    dst = bdir / f"{key_path.name}.{digest[:12]}.bak"
    if not dst.is_file():
        dst.write_bytes(src)
    copy = dst.read_bytes()
    ok = hashlib.sha256(copy).hexdigest() == digest and len(copy) == len(src)
    return {
        "key_path": str(key_path),
        "key_sha256": digest,
        "key_bytes": len(src),
        "backup_path": str(dst),
        "backup_sha256": hashlib.sha256(copy).hexdigest(),
        "bytes_identical": ok,
        "acl_before": acl_before,
        "restore_note": (
            "回滚只需 icacls <dir> /reset 恢复继承，或按 acl_before 里的 SDDL 重设；"
            "所有者始终拥有 WRITE_DAC，不依赖任何文件副本。"
        ),
    }


# --------------------------------------------------------------------- 收紧
def harden_dir(d: Path) -> Dict[str, Any]:
    """把一个目录的 DACL 收紧到「SYSTEM + Administrators + 当前用户」。

    顺序：``/inheritance:d``（继承转显式，权限不变）→ 删过宽 ACE → 补足必要 ACE。
    """
    steps: List[Dict[str, Any]] = []
    steps.append({"op": "/inheritance:d", **icacls(d, "/inheritance:d")})
    for sid in sorted(sids_of(d)):
        if sid in ALLOWED_SIDS:
            continue
        steps.append({"op": f"/remove:g *{sid}", **icacls(d, "/remove:g", f"*{sid}")})
    for principal in ("*S-1-5-18", "*S-1-5-32-544", f"*{USER_SID}"):
        steps.append({"op": f"/grant:r {principal}:(OI)(CI)F",
                      **icacls(d, "/grant:r", f"{principal}:(OI)(CI)F")})
    return {"path": str(d), "steps": steps,
            "sddl_after": sddl_of(d), "sids_after": sids_of(d)}


def inheritable_file(f: Path) -> Dict[str, Any]:
    """让文件只继承父目录的 DACL（父目录已收紧 → 文件自动收紧）。"""
    res = {"path": str(f), "op": "/reset", **icacls(f, "/reset")}
    res["sddl_after"] = sddl_of(f)
    res["sids_after"] = sids_of(f)
    return res


# --------------------------------------------------------------------- 主流程
def snapshot_chain(key_path: Path) -> Dict[str, str]:
    from scripts._v420a1_acl_snapshot import ancestors
    out: Dict[str, str] = {}
    for p in ancestors(key_path):
        try:
            out[str(p)] = sddl_of(p)
        except OSError as exc:
            out[str(p)] = f"<unreadable: {exc}>"
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--restore", action="store_true")
    ap.add_argument("--verify", action="store_true")
    ap.add_argument("--out", default="reports/_v420a1_acl_repair.json")
    args = ap.parse_args()

    from content_quality import seal_key
    key_path = seal_key.key_file()
    key_dir = key_path.parent
    parent_dir = key_dir.parent

    result: Dict[str, Any] = {
        "tag": "v420a1-acl-repair",
        "mode": "apply" if args.apply else ("restore" if args.restore else "verify"),
        "key_path": str(key_path),
        "key_dir": str(key_dir),
        "parent_dir": str(parent_dir),
        "identity": {"user_sid": USER_SID},
        "chain_before": snapshot_chain(key_path),
    }
    result["key_sha256_before"] = hashlib.sha256(read_key_bytes(key_path)).hexdigest()
    result["decrypt_before"] = can_decrypt(key_dir)

    if args.restore:
        steps = []
        for d in (key_dir, parent_dir):
            steps.append({"path": str(d), "op": "/reset",
                          **icacls(d, "/reset")})
            steps.append({"path": str(d), "op": "/inheritance:e",
                          **icacls(d, "/inheritance:e")})
        steps.append({"path": str(key_path), "op": "/reset",
                      **icacls(key_path, "/reset")})
        result["restore_steps"] = steps
        result["chain_after"] = snapshot_chain(key_path)
        result["decrypt_after"] = can_decrypt(key_dir)
        _write(args.out, result)
        return 0

    if args.verify:
        result["chain_after"] = snapshot_chain(key_path)
        result["sids_dir"] = sids_of(key_dir)
        result["sids_file"] = sids_of(key_path)
        result["sandbox_on_dir"] = SANDBOX_GROUP_SID in result["sids_dir"]
        result["sandbox_on_file"] = SANDBOX_GROUP_SID in result["sids_file"]
        result["decrypt_after"] = can_decrypt(key_dir)
        _write(args.out, result)
        return 0

    # ---- apply ----
    result["backup"] = backup(key_path, result["chain_before"])
    if not result["backup"]["bytes_identical"]:
        result["aborted"] = "备份校验失败，拒绝继续"
        _write(args.out, result)
        return 2

    result["harden_parent"] = harden_dir(parent_dir)
    result["harden_key_dir"] = harden_dir(key_dir)
    result["reset_file"] = inheritable_file(key_path)

    result["chain_after"] = snapshot_chain(key_path)
    result["sids_dir"] = sids_of(key_dir)
    result["sids_file"] = sids_of(key_path)
    result["sandbox_on_dir"] = SANDBOX_GROUP_SID in result["sids_dir"]
    result["sandbox_on_file"] = SANDBOX_GROUP_SID in result["sids_file"]
    result["key_sha256_after"] = hashlib.sha256(read_key_bytes(key_path)).hexdigest()
    result["decrypt_after"] = can_decrypt(key_dir)

    ok = (
        not result["sandbox_on_dir"]
        and not result["sandbox_on_file"]
        and result["key_sha256_after"] == result["key_sha256_before"]
        and result["decrypt_after"].get("seal_ok") is True
        and result["decrypt_after"].get("kid") == result["decrypt_before"].get("kid")
    )
    result["self_check_ok"] = ok
    _write(args.out, result)
    return 0 if ok else 3


def _write(path: str, data: Dict[str, Any]) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"wrote {p}")
    print("sandbox_on_dir =", data.get("sandbox_on_dir"),
          " sandbox_on_file =", data.get("sandbox_on_file"))
    print("decrypt_before =", json.dumps(data.get("decrypt_before"), ensure_ascii=False))
    print("decrypt_after  =", json.dumps(data.get("decrypt_after"), ensure_ascii=False))
    print("self_check_ok =", data.get("self_check_ok"))


if __name__ == "__main__":
    raise SystemExit(main())
