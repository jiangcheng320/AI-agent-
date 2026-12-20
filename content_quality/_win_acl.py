"""Windows 文件/目录 DACL 的**最小**读写能力（V4.2-A.3 / R-13）。

## 为什么需要这个模块

R-10（V4.2-A.1）用手工 ``icacls`` 把密钥目录的 DACL 收紧成
``D:PAI(SY)(BA)(当前用户)``，沙箱主体被移除了。但 V4.2-A.2 的复现实验证明：
**只要目录被删除后由 ``mkdir(parents=True)`` 重建，父目录 ``AppData\\Local`` 上
那条可继承的 ``CodexSandboxUsers:(OI)(CI)(RX)`` 就会重新继承下来**，
目录、子目录、密钥文件三者全部重新带上 ``…-1003``。

也就是说 R-10 的修复是「一次性手工操作」，不是「可持续控制」。

本模块提供的正是后者需要的两件事：

* :func:`harden` —— 把一个目录/文件的 DACL **显式设为受保护**（``D:P``，不继承）
  且只含三个主体：SYSTEM、Administrators、当前进程用户；
* :func:`audit` —— 读**实际** DACL，报告任何不在白名单里的主体。

上层 :mod:`content_quality.seal_key` 在建目录/建文件后立刻调 :func:`harden`，
在每次加载密钥前调 :func:`audit`。这样「目录重建 → 沙箱 ACE 复现」在创建瞬间
就被抹掉，而不是等人去手工修。

## 设计取舍

* **只用 ctypes 调 Win32**，不 ``subprocess`` 调 ``icacls``：库代码依赖外部 exe
  会在受限环境（本机就禁用了 ``wmic``）静默失效，而且解析中文 ``icacls`` 输出
  的本地化文案不可靠。
* **只改 DACL，不改 owner**：owner 保持不变意味着 owner 始终留有
  ``WRITE_DAC``，任何情况下都能改回来 —— 这是"ACL 改坏也能恢复"的兜底。
* **harden 只对"我们自己创建的"路径生效**：调用方只在 ``_create()`` 里用它，
  绝不对已存在的生产文件调用。加载路径只做 :func:`audit`（只读），不修改。
* 非 Windows 平台所有函数返回 ``None`` / 空列表，调用方按平台分支处理。
"""
from __future__ import annotations

import os
import sys
from typing import Any, Dict, List, Optional, Sequence

# ---------------------------------------------------------------- 常量
SE_FILE_OBJECT = 1

OWNER_SECURITY_INFORMATION = 0x00000001
GROUP_SECURITY_INFORMATION = 0x00000002
DACL_SECURITY_INFORMATION = 0x00000004
#: 置位后新 DACL 不再从父对象继承（对应 SDDL 里的 ``D:P``）
PROTECTED_DACL_SECURITY_INFORMATION = 0x80000000
#: 清位后恢复继承（回滚用）
UNPROTECTED_DACL_SECURITY_INFORMATION = 0x20000000

SDDL_REVISION_1 = 1

#: 白名单：系统 / 管理员 / 当前用户。**顺序无关，语义无关，只用于判定。**
SID_SYSTEM = "S-1-5-18"
SID_ADMINISTRATORS = "S-1-5-32-544"
#: OWNER RIGHTS：只授予"该对象的所有者"。展开成实际 owner 后才参与判定，
#: 不能直接当成"未知主体" —— 它是 Windows 新建目录的默认 ACE 之一。
SID_OWNER_RIGHTS = "S-1-3-4"

#: SDDL 里众所周知的 SID 会被缩写成两字母别名。
#: 判定必须先把它们展开成完整 SID，否则 ``SY``/``BA`` 会被当成"非白名单"。
_SDDL_ALIASES = {
    "SY": "S-1-5-18",        # NT AUTHORITY\SYSTEM
    "BA": "S-1-5-32-544",    # BUILTIN\Administrators
    "OW": "S-1-3-4",         # OWNER RIGHTS
    "CO": "S-1-3-0",         # CREATOR OWNER
    "WD": "S-1-1-0",         # Everyone
    "BU": "S-1-5-32-545",    # BUILTIN\Users
    "AU": "S-1-5-11",        # Authenticated Users
    "IU": "S-1-5-4",         # INTERACTIVE
    "SU": "S-1-5-6",         # SERVICE
    "NU": "S-1-5-2",         # NETWORK
    "LS": "S-1-5-19",        # LOCAL SERVICE
    "NS": "S-1-5-20",        # NETWORK SERVICE
    "NO": "S-1-5-7",         # ANONYMOUS LOGON
    "RC": "S-1-5-12",        # RESTRICTED
    "PU": "S-1-5-32-547",    # Power Users
    "AC": "S-1-5-32-546",    # All Application Packages
    "ED": "S-1-5-9",         # Enterprise Domain Controllers
    "RD": "S-1-5-32-555",    # Remote Desktop Users
}

#: 这些主体出现即视为"不该有"（仅用于给出更可读的告警文案，不改变判定）
_WELL_KNOWN_NAMES = {
    "S-1-5-18": "NT AUTHORITY\\SYSTEM",
    "S-1-5-32-544": "BUILTIN\\Administrators",
    "S-1-5-32-545": "BUILTIN\\Users",
    "S-1-5-11": "NT AUTHORITY\\Authenticated Users",
    "S-1-1-0": "Everyone",
    "S-1-3-4": "OWNER RIGHTS",
    "S-1-3-0": "CREATOR OWNER",
    "S-1-5-32-555": "BUILTIN\\Remote Desktop Users",
}

#: 掩码常量（SDDL 的 FA = 完全控制）
_FILE_ALL = 0x1F01FF


def is_windows() -> bool:
    return sys.platform == "win32"


# ---------------------------------------------------------------- ctypes 绑定
def _bind():
    """延迟绑定 Win32（非 Windows 上不导入，避免顶层失败）。"""
    import ctypes
    from ctypes import wintypes

    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    advapi32.GetNamedSecurityInfoW.argtypes = [
        wintypes.LPWSTR, ctypes.c_int, wintypes.DWORD,
        ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p)]
    advapi32.GetNamedSecurityInfoW.restype = wintypes.DWORD

    advapi32.SetNamedSecurityInfoW.argtypes = [
        wintypes.LPWSTR, ctypes.c_int, wintypes.DWORD,
        ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
        ctypes.c_void_p, ctypes.c_void_p]
    advapi32.SetNamedSecurityInfoW.restype = wintypes.DWORD

    advapi32.ConvertSecurityDescriptorToStringSecurityDescriptorW.argtypes = [
        ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD,
        ctypes.POINTER(wintypes.LPWSTR), ctypes.POINTER(wintypes.DWORD)]
    advapi32.ConvertSecurityDescriptorToStringSecurityDescriptorW.restype = wintypes.BOOL

    advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD,
        ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(wintypes.DWORD)]
    advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = wintypes.BOOL

    advapi32.GetSecurityDescriptorDacl.argtypes = [
        ctypes.c_void_p, ctypes.POINTER(wintypes.BOOL),
        ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(wintypes.BOOL)]
    advapi32.GetSecurityDescriptorDacl.restype = wintypes.BOOL

    advapi32.ConvertSidToStringSidW.argtypes = [
        ctypes.c_void_p, ctypes.POINTER(wintypes.LPWSTR)]
    advapi32.ConvertSidToStringSidW.restype = wintypes.BOOL

    advapi32.LookupAccountSidW.argtypes = [
        wintypes.LPWSTR, ctypes.c_void_p, wintypes.LPWSTR,
        ctypes.POINTER(wintypes.DWORD), wintypes.LPWSTR,
        ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(ctypes.c_int)]
    advapi32.LookupAccountSidW.restype = wintypes.BOOL

    advapi32.OpenProcessToken.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
    advapi32.OpenProcessToken.restype = wintypes.BOOL

    advapi32.GetTokenInformation.argtypes = [
        wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p,
        wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
    advapi32.GetTokenInformation.restype = wintypes.BOOL

    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p

    return ctypes, wintypes, advapi32, kernel32


# ---------------------------------------------------------------- 身份
_cached_user_sid: Optional[str] = None


def current_user_sid() -> Optional[str]:
    """当前进程用户的 SID 字符串（失败返回 None）。"""
    global _cached_user_sid
    if not is_windows():
        return None
    if _cached_user_sid:
        return _cached_user_sid
    ctypes, wintypes, advapi32, kernel32 = _bind()
    TOKEN_QUERY = 0x0008
    TokenUser = 1
    token = wintypes.HANDLE()
    if not advapi32.OpenProcessToken(kernel32.GetCurrentProcess(), TOKEN_QUERY,
                                     ctypes.byref(token)):
        return None
    try:
        size = wintypes.DWORD(0)
        advapi32.GetTokenInformation(token, TokenUser, None, 0, ctypes.byref(size))
        if size.value == 0:
            return None
        buf = ctypes.create_string_buffer(size.value)
        if not advapi32.GetTokenInformation(token, TokenUser, buf, size,
                                           ctypes.byref(size)):
            return None
        # TOKEN_USER { SID_AND_ATTRIBUTES { PSID Sid; DWORD Attributes; } }
        psid = ctypes.cast(buf, ctypes.POINTER(ctypes.c_void_p))[0]
        sid = _sid_to_str(advapi32, kernel32, psid)
        _cached_user_sid = sid
        return sid
    finally:
        kernel32.CloseHandle(token)


def _sid_to_str(advapi32, kernel32, psid) -> Optional[str]:
    if not psid:
        return None
    out = None
    from ctypes import wintypes
    s = wintypes.LPWSTR()
    if advapi32.ConvertSidToStringSidW(psid, _byref(s)):
        out = s.value
        kernel32.LocalFree(s)
    return out


def _byref(obj):
    import ctypes
    return ctypes.byref(obj)


def sid_name(sid: str) -> str:
    """SID → ``DOMAIN\\name``（仅用于日志可读性，失败时回退到已知名或 SID）。"""
    return _WELL_KNOWN_NAMES.get(sid, sid)


# ---------------------------------------------------------------- 读取
def read_sddl(path: str | os.PathLike) -> Optional[str]:
    """读对象的 SDDL（owner+group+DACL）。失败返回 None。"""
    if not is_windows():
        return None
    ctypes, wintypes, advapi32, kernel32 = _bind()
    flags = (OWNER_SECURITY_INFORMATION | GROUP_SECURITY_INFORMATION
             | DACL_SECURITY_INFORMATION)
    owner = ctypes.c_void_p()
    group = ctypes.c_void_p()
    dacl = ctypes.c_void_p()
    sacl = ctypes.c_void_p()
    sd = ctypes.c_void_p()
    rc = advapi32.GetNamedSecurityInfoW(
        str(path), SE_FILE_OBJECT, flags,
        ctypes.byref(owner), ctypes.byref(group),
        ctypes.byref(dacl), ctypes.byref(sacl), ctypes.byref(sd))
    if rc != 0:
        return None
    try:
        s = wintypes.LPWSTR()
        ln = wintypes.DWORD(0)
        ok = advapi32.ConvertSecurityDescriptorToStringSecurityDescriptorW(
            sd, SDDL_REVISION_1, flags, ctypes.byref(s), ctypes.byref(ln))
        if not ok:
            return None
        try:
            return s.value
        finally:
            kernel32.LocalFree(s)
    finally:
        if sd:
            kernel32.LocalFree(sd)


def parse_aces(sddl: Optional[str]) -> List[Dict[str, str]]:
    """把 SDDL 的 DACL 段拆成 ACE 列表。

    ``DACL`` 段形如 ``D:PAI(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)...``；遇到 ``S:``
    即 SACL 起点，停止解析。
    """
    if not sddl or "D:" not in sddl:
        return []
    seg = sddl.split("D:", 1)[1]
    seg = seg.split("S:", 1)[0]
    out: List[Dict[str, str]] = []
    i = seg.find("(")
    while i != -1:
        j = seg.find(")", i)
        if j == -1:
            break
        parts = seg[i + 1:j].split(";")
        if len(parts) >= 6:
            out.append({"type": parts[0], "flags": parts[1], "rights": parts[2],
                        "object_guid": parts[3], "inherit_guid": parts[4],
                        "sid": parts[5]})
        i = seg.find("(", j)
    return out


def dacl_flags(sddl: Optional[str]) -> str:
    if not sddl or "D:" not in sddl:
        return ""
    return sddl.split("D:", 1)[1].split("(", 1)[0]


def owner_sid(sddl: Optional[str]) -> str:
    """从 SDDL 的 ``O:`` 段取所有者 SID（已展开别名）。取不到返回空串。"""
    if not sddl or not sddl.startswith("O:"):
        return ""
    body = sddl[2:]
    end = body.find("G:")
    raw = body[:end] if end != -1 else body.split("D:", 1)[0]
    return normalize_sid(raw.strip(), owner="")


def normalize_sid(raw: str, *, owner: str) -> str:
    """把 SDDL 里的主体标记展开成完整 SID 字符串（大写）。

    * 两字母别名（``SY``/``BA``/``OW``…）→ 完整 SID；
    * ``OW``（OWNER RIGHTS）→ **实际所有者 SID**：它只授予所有者本人，
      展开后才谈得上"是不是白名单主体"，直接当成未知主体是误判；
    * 其他原样返回。
    """
    token = str(raw or "").strip()
    if not token:
        return ""
    upper = token.upper()
    if upper == "OW":
        return (owner or "").upper()
    expanded = _SDDL_ALIASES.get(upper)
    if expanded:
        return expanded.upper()
    return upper


def audit(path: str | os.PathLike, *, allowed: Sequence[str]) -> List[str]:
    """读**实际** DACL，返回所有不合规项（空列表表示合规）。

    判定口径：
    * DACL 缺失（``D:NO_ACCESS_CONTROL`` 或没有 DACL）→ 不合规（等于人人可访问）；
    * 任何 ACE 的主体（别名展开、``OW`` 展开成所有者后）不在 ``allowed`` 里
      → 不合规（**拒绝 ACE 也算**：一条 deny 能挡住正常用户，本身就是异常配置）；
    * 不做"deny 压制 allow"的语义化简 —— 我们要的是"干净的白名单"，
      不是"最终算出来的有效权限"。

    返回的是人类可读的问题描述列表，调用方决定抛什么异常。
    """
    if not is_windows():
        return []
    sddl = read_sddl(path)
    if sddl is None:
        return [f"无法读取 ACL：{path}"]
    if "D:" not in sddl:
        return [f"对象没有 DACL（等同人人可访问）：{path}"]
    if "NO_ACCESS_CONTROL" in sddl:
        return [f"对象 DACL 为 NO_ACCESS_CONTROL（等同人人可访问）：{path}"]

    allowed_set = {str(a).upper() for a in allowed if a}
    owner = owner_sid(sddl)
    problems: List[str] = []
    for ace in parse_aces(sddl):
        sid = normalize_sid(ace["sid"], owner=owner)
        if sid not in allowed_set:
            kind = "拒绝 ACE" if ace["type"].startswith("D") else "允许 ACE"
            problems.append(
                f"{path} 上存在非白名单主体：{sid}（{sid_name(sid)}，"
                f"{kind}，权限 {ace['rights'] or '未指定'}）")
    return problems


def describe(path: str | os.PathLike) -> Dict[str, Any]:
    """结构化摘要（报告/日志用）。**只含 SID 与掩码，不含文件内容。**"""
    sddl = read_sddl(path)
    aces = parse_aces(sddl)
    owner = owner_sid(sddl)
    return {
        "path": str(path),
        "exists": os.path.exists(path),
        "is_dir": os.path.isdir(path),
        "sddl": sddl,
        "owner_sid": owner,
        "dacl_flags": dacl_flags(sddl),
        "protected": "P" in dacl_flags(sddl),
        "ace_count": len(aces),
        "aces": aces,
        "sids_raw": [a["sid"] for a in aces],
        "sids_normalized": [normalize_sid(a["sid"], owner=owner) for a in aces],
    }


# ---------------------------------------------------------------- 写入
def _harden_sddl(sids: Sequence[str], *, is_dir: bool) -> str:
    """构造「受保护 + 只含白名单」的 DACL 段。"""
    flags = "OICI" if is_dir else ""
    parts = "".join(f"(A;{flags};FA;;;{sid})" for sid in sids)
    return f"D:P{parts}"


def harden(path: str | os.PathLike, *, is_dir: bool,
           sids: Optional[Sequence[str]] = None) -> Dict[str, Any]:
    """把对象的 DACL 设为「受保护 + 仅白名单主体」。

    * **不改 owner**（owner 保留 ``WRITE_DAC``，永远能改回来）；
    * 不做"合并"——旧 DACL 被整体替换；调用方必须确保传入的 ``sids`` 够用，
      否则会把自己也锁在外面；
    * 返回 ``{"ok": bool, "before": ..., "after": ..., "error": ...}``，
      **不抛异常**（由调用方决定是否视为致命）。

    安全前提：调用方只在**自己刚创建**的路径上调用（``seal_key._create``）。
    对已存在的生产文件调用会改变其 ACL，这是本模块刻意不做的事。
    """
    if not is_windows():
        return {"ok": True, "skipped": "non-windows"}
    user = current_user_sid()
    if not user:
        return {"ok": False, "error": "无法取得当前进程用户 SID"}
    wanted = list(sids) if sids is not None else [SID_SYSTEM, SID_ADMINISTRATORS, user]
    # 白名单必须包含这三家；缺任何一家都可能导致系统维护或自己失去访问
    for must in (SID_SYSTEM, SID_ADMINISTRATORS, user):
        if must not in wanted:
            wanted.append(must)

    before = read_sddl(path)
    sddl = _harden_sddl(wanted, is_dir=bool(is_dir))

    ctypes, wintypes, advapi32, kernel32 = _bind()
    sd = ctypes.c_void_p()
    if not advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW(
            sddl, SDDL_REVISION_1, ctypes.byref(sd), None):
        return {"ok": False, "error": f"SDDL 转换失败：{sddl}",
                "before": before}
    try:
        present = wintypes.BOOL()
        dacl = ctypes.c_void_p()
        defaulted = wintypes.BOOL()
        if not advapi32.GetSecurityDescriptorDacl(
                sd, ctypes.byref(present), ctypes.byref(dacl),
                ctypes.byref(defaulted)):
            return {"ok": False, "error": "GetSecurityDescriptorDacl 失败",
                    "before": before}
        info = DACL_SECURITY_INFORMATION | PROTECTED_DACL_SECURITY_INFORMATION
        rc = advapi32.SetNamedSecurityInfoW(
            str(path), SE_FILE_OBJECT, info,
            None, None, dacl, None, None)
        if rc != 0:
            return {"ok": False,
                    "error": f"SetNamedSecurityInfoW 返回 {rc}（{ctypes.get_last_error()}）",
                    "before": before}
    finally:
        if sd:
            kernel32.LocalFree(sd)

    after = read_sddl(path)
    problems = audit(path, allowed=wanted)
    return {
        "ok": not problems,
        "before": before,
        "after": after,
        "intended": sddl,
        "problems": problems,
    }


__all__ = [
    "is_windows", "current_user_sid", "sid_name",
    "read_sddl", "parse_aces", "dacl_flags", "audit", "describe", "harden",
    "SID_SYSTEM", "SID_ADMINISTRATORS",
]
