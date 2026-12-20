"""V4.2-A.1 / R-10：密钥文件 ACL 只读快照。

**这个脚本不写任何 ACL，不读密钥明文。** 它只采集：

* 当前进程身份（用户名、SID、属组、完整性级别）
* 密钥文件路径 / 大小 / SHA256 / 当前 active kid
* 从 ``C:\\Users\\<user>`` 到密钥文件的每一级祖先目录的 SDDL
* `CodexSandboxUsers` ACE **从哪一级开始是显式 ACE**（之后各级都是继承）
* DPAPI 主密钥目录（只列文件名，不读内容）

用法::

    python scripts/_v420a1_acl_snapshot.py --out reports/_v420a1_acl_before.json
"""
from __future__ import annotations

import argparse
import ctypes
import hashlib
import json
import os
import subprocess
import sys
from ctypes import wintypes
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

#: 沙箱内部组的 SID（实测 `DESKTOP-C9R0JOS\CodexSandboxUsers`）
SANDBOX_GROUP_SID = "S-1-5-21-1629344655-2269387506-2847755513-1003"

#: 被视为"过宽"的众所周知主体（出现在密钥 ACL 里就是问题）
BROAD_SIDS = {
    "S-1-1-0": "Everyone",
    "S-1-5-7": "Anonymous",
    "S-1-5-11": "Authenticated Users",
    "S-1-5-32-545": "BUILTIN\\Users",
    "S-1-5-32-546": "BUILTIN\\Guests",
    "S-1-5-32-559": "BUILTIN\\Performance Log Users",
}

DACL_SECURITY_INFORMATION = 0x00000004
SE_FILE_OBJECT = 1
SDDL_REVISION_1 = 1


# --------------------------------------------------------------------- SDDL
def read_sddl(path: Path) -> str:
    """读取对象的 SDDL（只读，需要 READ_CONTROL 权限）。"""
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    advapi32.GetNamedSecurityInfoW.restype = wintypes.DWORD
    sd = ctypes.c_void_p()
    rc = advapi32.GetNamedSecurityInfoW(
        wintypes.LPWSTR(str(path)), SE_FILE_OBJECT, DACL_SECURITY_INFORMATION,
        None, None, None, None, ctypes.byref(sd))
    if rc != 0:
        raise OSError(f"GetNamedSecurityInfoW 失败（WinError {rc}）：{path}")
    try:
        out = wintypes.LPWSTR()
        advapi32.ConvertSecurityDescriptorToStringSecurityDescriptorW.restype = wintypes.BOOL
        ok = advapi32.ConvertSecurityDescriptorToStringSecurityDescriptorW(
            sd, SDDL_REVISION_1, DACL_SECURITY_INFORMATION,
            ctypes.byref(out), None)
        if not ok:
            raise OSError(f"转 SDDL 失败（WinError {ctypes.get_last_error()}）")
        try:
            return str(out.value or "")
        finally:
            kernel32.LocalFree(out)
    finally:
        kernel32.LocalFree(sd)


def sid_to_name(sid_text: str) -> str:
    """``S-1-5-21-...`` → ``DESKTOP-C9R0JOS\\zzj``；查不到就原样返回。"""
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    advapi32.ConvertStringSidToSidW.restype = wintypes.BOOL
    psid = ctypes.c_void_p()
    if not advapi32.ConvertStringSidToSidW(wintypes.LPWSTR(sid_text), ctypes.byref(psid)):
        return sid_text
    name_buf = ctypes.create_unicode_buffer(256)
    dom_buf = ctypes.create_unicode_buffer(256)
    cch_name = wintypes.DWORD(256)
    cch_dom = wintypes.DWORD(256)
    use = wintypes.DWORD(0)
    ok = advapi32.LookupAccountSidW(
        None, psid, name_buf, ctypes.byref(cch_name),
        dom_buf, ctypes.byref(cch_dom), ctypes.byref(use))
    if not ok:
        return sid_text
    dom = dom_buf.value or ""
    return f"{dom}\\{name_buf.value}" if dom else name_buf.value


def read_owner(path: Path) -> str:
    """所有者的账户名（SID 无法解析时返回 SDDL 里的 ``O:`` 形式）。"""
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    advapi32.GetNamedSecurityInfoW.restype = wintypes.DWORD
    sd = ctypes.c_void_p()
    rc = advapi32.GetNamedSecurityInfoW(
        wintypes.LPWSTR(str(path)), SE_FILE_OBJECT, 0x00000001,  # OWNER
        None, None, None, None, ctypes.byref(sd))
    if rc != 0:
        return f"<不可读 WinError {rc}>"
    try:
        out = wintypes.LPWSTR()
        advapi32.ConvertSecurityDescriptorToStringSecurityDescriptorW(
            sd, SDDL_REVISION_1, 0x00000001, ctypes.byref(out), None)
        try:
            text = str(out.value or "")
        finally:
            kernel32.LocalFree(out)
    finally:
        kernel32.LocalFree(sd)
    sid = text[2:] if text.startswith("O:") else ""
    return sid_to_name(sid) if sid else text


def parse_aces(sddl: str) -> List[Dict[str, Any]]:
    """把 SDDL 的 DACL 拆成 ACE 列表。

    SDDL ACE 形如 ``(A;OICIID;FA;;;S-1-5-21-...)``：
    字段依次是 类型 / 标志 / 权限 / 对象 GUID / 继承对象 GUID / 受托 SID。
    """
    aces: List[Dict[str, Any]] = []
    body = sddl.split("D:", 1)[1] if "D:" in sddl else ""
    for raw in body.split("(")[1:]:
        text = raw.rstrip(")").rstrip()
        if not text.endswith(")") and text.endswith(")"):
            pass
        text = text[:-1] if text.endswith(")") else text
        parts = text.split(";")
        if len(parts) < 6:
            continue
        flags = parts[1]
        aces.append({
            "type": parts[0],
            "flags": flags,
            "inherited": "ID" in flags,
            "container_inherit": "CI" in flags,
            "object_inherit": "OI" in flags,
            "rights": parts[2],
            "sid": parts[5],
        })
    return aces


# --------------------------------------------------------------------- 身份
def _run(cmd: List[str]) -> str:
    proc = subprocess.run(cmd, capture_output=True, timeout=30)
    text = proc.stdout.decode("gbk", "replace") if proc.stdout else ""
    return text


def _csv_rows(text: str) -> List[List[str]]:
    """解析 `whoami /fo csv` 输出。注意**列序随子命令不同**，不能按位置硬编码。"""
    rows: List[List[str]] = []
    for line in text.strip().splitlines()[1:]:
        cells = [c.strip().strip('"') for c in line.strip().strip('"').split('","')]
        if cells and cells[0]:
            rows.append(cells)
    return rows


def _sid_of(cells: List[str]) -> str:
    """在 CSV 行里找出 SID 列（以 ``S-1-`` 开头的那一格）。"""
    for c in cells:
        if c.startswith("S-1-"):
            return c
    return ""


def identity() -> Dict[str, Any]:
    """当前进程身份（用 `whoami /fo csv`，CSV 里 SID 与语言无关）。"""
    out: Dict[str, Any] = {"user": _run(["whoami"]).strip()}
    try:
        rows = _csv_rows(_run(["whoami", "/user", "/fo", "csv"]))
        if rows:
            out["account"] = rows[0][0]
            out["sid"] = _sid_of(rows[0])
    except Exception as exc:                       # noqa: BLE001
        out["user_error"] = f"{type(exc).__name__}: {exc}"
    groups: List[Dict[str, str]] = []
    try:
        # 列序实测为：组名 / 类型 / SID / 属性
        for cells in _csv_rows(_run(["whoami", "/groups", "/fo", "csv"])):
            sid = _sid_of(cells)
            if not sid:
                continue
            rest = [c for c in cells if c != sid]
            groups.append({
                "name": rest[0] if rest else "",
                "type": rest[1] if len(rest) > 1 else "",
                "sid": sid,
                "attrs": rest[2] if len(rest) > 2 else "",
            })
    except Exception as exc:                       # noqa: BLE001
        out["groups_error"] = f"{type(exc).__name__}: {exc}"
    out["groups"] = groups
    out["in_sandbox_group"] = any(g["sid"] == SANDBOX_GROUP_SID for g in groups)
    out["integrity"] = [g["name"] for g in groups if g["sid"].startswith("S-1-16-")]
    out["admin_membership"] = [
        {"sid": g["sid"], "attrs": g["attrs"]}
        for g in groups if g["sid"] in {"S-1-5-32-544", "S-1-5-114"}]
    return out


# --------------------------------------------------------------------- 路径链
def ancestors(path: Path) -> List[Path]:
    """从盘符根到目标的完整祖先链（含目标本身）。"""
    chain: List[Path] = []
    cur = Path(path)
    while True:
        chain.append(cur)
        if cur.parent == cur:
            break
        cur = cur.parent
    return list(reversed(chain))


def dacl_protected(sddl: str) -> bool:
    """DACL 是否被"保护"（``SE_DACL_PROTECTED``，SDDL 里写作 ``D:PAI``）。

    注意 ``P`` 在 ``D:`` **之后**的旗标段里，不是前缀里。
    """
    if "D:" not in sddl:
        return False
    flags = sddl.split("D:", 1)[1].split("(", 1)[0]
    return "P" in flags


def scan_chain(target: Path) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    for p in ancestors(target):
        row: Dict[str, Any] = {"path": str(p)}
        try:
            sddl = read_sddl(p)
            aces = parse_aces(sddl)
            row["sddl"] = sddl
            row["owner"] = read_owner(p)
            row["ace_count"] = len(aces)
            row["dacl_protected"] = dacl_protected(sddl)
            row["sids"] = sorted({a["sid"] for a in aces})
            sandbox = [a for a in aces if a["sid"] == SANDBOX_GROUP_SID]
            row["sandbox_aces"] = sandbox
            row["sandbox_present"] = bool(sandbox)
            row["sandbox_is_inherited"] = (
                all(a["inherited"] for a in sandbox) if sandbox else None)
            row["broad_aces"] = [dict(a, label=BROAD_SIDS[a["sid"]])
                                 for a in aces if a["sid"] in BROAD_SIDS]
        except Exception as exc:                   # noqa: BLE001
            row["error"] = f"{type(exc).__name__}: {exc}"
        rows.append(row)
    return rows


def inheritance_origin(chain_rows: List[Dict[str, Any]]) -> Optional[str]:
    """`CodexSandboxUsers` ACE 的**显式**来源层级（第一个非继承 ACE 的路径）。"""
    for row in chain_rows:
        for ace in row.get("sandbox_aces") or []:
            if not ace["inherited"]:
                return row["path"]
    return None


# --------------------------------------------------------------------- 密钥
def key_facts(key_path: Path) -> Dict[str, Any]:
    out: Dict[str, Any] = {"path": str(key_path), "exists": key_path.is_file()}
    if not key_path.is_file():
        return out
    raw = key_path.read_bytes()
    out["bytes"] = len(raw)
    out["sha256"] = hashlib.sha256(raw).hexdigest()
    try:
        from content_quality import seal_key
        st = seal_key.status()
        out["seal_status"] = st
    except Exception as exc:                       # noqa: BLE001
        out["seal_status_error"] = f"{type(exc).__name__}: {exc}"
    return out


def dpapi_masters() -> Dict[str, Any]:
    """DPAPI 主密钥目录（只列名字与大小，不读内容）。"""
    base = Path(os.environ.get("APPDATA") or "")
    sid = identity().get("sid") or ""
    d = base / "Microsoft" / "Protect" / sid
    out: Dict[str, Any] = {"dir": str(d), "exists": d.is_dir(), "files": []}
    if d.is_dir():
        out["files"] = [{"name": p.name, "bytes": p.stat().st_size}
                        for p in sorted(d.iterdir())]
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    args = ap.parse_args()

    from content_quality import seal_key
    key_path = seal_key.key_file()

    report: Dict[str, Any] = {
        "tag": "v420a1-acl-snapshot",
        "platform": sys.platform,
        "cwd": os.getcwd(),
        "identity": identity(),
        "key": key_facts(key_path),
        "chain": scan_chain(key_path),
        "dpapi": dpapi_masters(),
        "env": {
            "LOCALAPPDATA": os.environ.get("LOCALAPPDATA"),
            "APPDATA": os.environ.get("APPDATA"),
            "TTAUTO_SEAL_KEY_DIR": os.environ.get("TTAUTO_SEAL_KEY_DIR"),
            "TTAUTO_SEAL_KEY_FILE": os.environ.get("TTAUTO_SEAL_KEY_FILE"),
            "TTAUTO_SEAL_STRICT_PERMS": os.environ.get("TTAUTO_SEAL_STRICT_PERMS"),
        },
    }
    report["sandbox_ace_origin"] = inheritance_origin(report["chain"])
    report["sandbox_present_on_key"] = any(
        r.get("sandbox_present") for r in report["chain"]
        if r["path"] == str(key_path))
    report["sandbox_present_on_dir"] = any(
        r.get("sandbox_present") for r in report["chain"]
        if r["path"] == str(key_path.parent))

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"wrote {out}")
    print("sandbox_ace_origin =", report["sandbox_ace_origin"])
    print("sandbox_on_dir =", report["sandbox_present_on_dir"],
          " sandbox_on_file =", report["sandbox_present_on_key"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
