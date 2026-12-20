"""HMAC 封签密钥的**托管层**（V4.2-A / R-02）。

## 这个模块解决什么

V4.1.4 的封签密钥是 ``secrets.token_bytes(32)``，只活在进程内存里
（``official_trust.py`` 旧 L70）。好处是"攻击者控制 payload 也读不到"，
代价是 **跨进程不可验证**：另一个进程拿着同一条记录重算 HMAC 必然对不上，
于是"父进程盖章 → 子进程校验"这种拆分架构无法成立。V4.2 要拆进程，
这条必须先在 V4.2-A 解决。

## 为什么不是"把密钥写进配置文件"

配置文件会进版本库、会被 ``--print-config`` 吐出来、会被日志打印。
密钥一旦进配置，"封签"就退化成"结构校验"，等于白做。

## 方案：交给操作系统托管，代码里不出现明文密钥

| 平台 | 保护方式 | 拒绝验证的条件 |
|---|---|---|
| Windows | **DPAPI 用户作用域**（``CryptProtectData``，附加 entropy） | 密文解不开（换了用户/换了机器/密文被改） |
| POSIX | 文件权限 ``0600`` + 属主校验 | 权限位含 group/other、属主不是当前 euid、文件不属于本进程 |

Windows 上落盘的是 DPAPI 密文，不是密钥本身：即使把文件整个复制走，在别的
用户或别的机器上也解不开。POSIX 上没有等价的"绑定登录凭据"机制，因此退一步
用文件权限，并**在加载时校验**权限位 —— 权限不对就拒绝，而不是"能用就用"。

> 实测记录（``reports/_v420a_env_probe.json``）：本机 ``os.chmod`` 不生效
> （NTFS 下 mode 恒为 0o666），所以 POSIX 分支只在真正的 POSIX 上启用；
> Windows 分支完全依赖 DPAPI，不依赖 mode 位。

## 密钥环与轮换

密钥文件是一个 JSON 密钥环：

```json
{"format": "ttauto-seal-key/1",
 "protection": "dpapi-user",
 "active":  {"kid": "1a2b3c4d", "material": "<密文 base64>"},
 "retired": [{"kid": "…", "material": "…", "retired_at": "…"}]}
```

* ``kid`` = ``sha256(key)[:8]``，只用于**选择**密钥，不泄露密钥；
* 封签串里带 ``kid``，验证时按 ``kid`` 精确取密钥 —— **不会"拿错密钥试一遍"**；
* 未知 ``kid`` 一律拒绝（可能意味着这是别处签的、或密钥已被移除）；
* ``retired`` 里的密钥**只验不签**，用于平滑轮换：轮换后旧封签在有效期内仍可验证；
* 轮换 = 生成新密钥 → 旧 active 进 retired → 原子重写文件。

## 历史封签迁移

**没有需要迁移的持久化封签。** V4.1.4 的封签只存在于内存中的 ``topic["extra"]``，
从不落库（``official_notices`` / ``official_evidence`` 都没有封签列）。
因此升级到 R-02 之后：

* 库里没有"旧签名"这种东西 —— 不存在"旧签名重放"的历史包袱；
* 旧版（``v414``）封签串解析不出来 → 直接拒绝，让调用方**从数据库重新盖章**；
* V4.2-A 新增的**长期封签**（attestation）写进 ``official_evidence.detail_json``，
  随记录持久化，由本模块的持久密钥验签 —— 这才是"跨进程/跨重启可验证"的部分。

## 失败语义

密钥缺失、格式非法、DPAPI 解不开、权限不对 —— 一律抛 :class:`SealKeyError`。
**没有"降级成不校验"的分支，也没有内置默认密钥或硬编码密钥。**
调用方（``official_trust``）把异常转成 ``(False, 原因)``，最终表现为"拒绝验证"。
"""
from __future__ import annotations

import base64
import ctypes
import functools
import hashlib
import json
import os
import secrets
import sys
import tempfile
import traceback
from ctypes import wintypes
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple# --------------------------------------------------------------------- 常量
#: 密钥文件格式版本（结构变更时递增，旧格式一律拒绝而不是"尽量解析"）
KEY_FORMAT = "ttauto-seal-key/1"

#: 密钥目录覆盖（运维/测试用）。默认见 :func:`key_dir`。
ENV_KEY_DIR = "TTAUTO_SEAL_KEY_DIR"
#: 直接指定密钥文件（优先级高于目录），用于把密钥放在受管目录里。
ENV_KEY_FILE = "TTAUTO_SEAL_KEY_FILE"
#: 强制"权限必须合规"，不合规就拒绝（POSIX 上默认已强制；Windows 上用于验收）
ENV_STRICT_PERMS = "TTAUTO_SEAL_STRICT_PERMS"

#: DPAPI 附加 entropy：不同的 entropy 得出不同的密文，也防止"别处的密文拿来顶替"
_ENTROPY = b"ttauto-seal-v420a"

#: 密钥文件所在的默认相对目录（落在用户 profile 下，不在项目目录里）
_DEFAULT_SUBDIR = Path("ttauto") / "seal"
_DEFAULT_FILENAME = "seal.key.json"

#: 密钥长度（256 bit）
KEY_BYTES = 32

#: 明文材料在密钥文件里的标记。R-15：Windows 上出现即无条件拒绝。
_RAW_MARKER = '"raw:'

#: 进程内缓存（每个进程只从磁盘读一次；``reload()`` 可强制重读）
_CACHE: Optional["KeyRing"] = None


class SealKeyError(Exception):
    """密钥不可用 —— 调用方必须**拒绝验证**，不得降级放行。"""


# --------------------------------------------------------------------- ACL
#: V4.2-A.3 / R-13：Windows 上密钥目录的 DACL 必须是「受保护 + 仅白名单」。
#: 允许的主体只有三个：SYSTEM、Administrators、当前运行用户。
#: 任何其他主体（尤其是沙箱组、Users、Everyone、Authenticated Users）出现即拒绝。
_ACL_MOD: Any = None


def _acl() -> Any:
    """惰性取 :mod:`content_quality._win_acl`（避免循环导入与平台分支噪音）。"""
    global _ACL_MOD
    if _ACL_MOD is None:
        try:
            from . import _win_acl as mod
        except ImportError:                    # 以顶层模块方式被加载时
            from content_quality import _win_acl as mod   # type: ignore[no-redef]
        _ACL_MOD = mod
    return _ACL_MOD


def acl_allowed_sids() -> List[str]:
    """ACL 白名单（SID 形式）。取不到当前用户 SID 时**拒绝对外提供**。"""
    mod = _acl()
    sids = [mod.SID_SYSTEM, mod.SID_ADMINISTRATORS]
    user = mod.current_user_sid()
    if not user:
        raise SealKeyError("无法确定当前进程用户 SID，不能校验密钥目录 ACL，拒绝继续")
    sids.append(user)
    return sids


def acl_problems(path: str | os.PathLike) -> List[str]:
    """读**实际** ACL 并返回不合规项（非 Windows 恒为空）。

    R-13 的核心判据：不看 ``icacls`` 的历史输出，不看我们"以为"设过什么，
    只看对象此刻真实的 DACL 里有谁。
    """
    mod = _acl()
    if not mod.is_windows():
        return []
    try:
        allowed = acl_allowed_sids()
    except SealKeyError as exc:
        return [str(exc)]
    return mod.audit(path, allowed=allowed)


def _acl_guard(path: Path, *, is_dir: bool, action: str) -> None:
    """ACL 不合规就抛 :class:`SealKeyError`。**不做任何"修一下继续"的处理。**

    两种不合规要分开报，因为处置方式完全不同：

    * **ACL 读不出来**（连 ``READ_CONTROL`` 都被拒）—— 无法证明权限合规，
      本身就该拒绝；文案要点明"无法读取"，不要伪装成"发现越权主体"；
    * **读到非白名单主体** —— 点名是谁、什么权限。
    """
    mod = _acl()
    if not mod.is_windows():
        return
    kind = "目录" if is_dir else "密钥文件"
    if mod.read_sddl(path) is None:
        raise SealKeyError(
            f"无法读取{kind}的 ACL，无法证明权限合规，拒绝{action}（{path}）")
    problems = acl_problems(path)
    if problems:
        raise SealKeyError(
            f"{kind} ACL 不合规，拒绝{action}（{path}）：\n  "
            + "\n  ".join(problems)
            + "\n请把该对象 DACL 收紧为「仅 SYSTEM / Administrators / 当前用户」，"
              "并确保不继承父目录权限。")


def _harden_path(path: Path, *, is_dir: bool) -> List[str]:
    """把对象 DACL 收紧为「受保护 + 白名单」，返回剩余问题（空 = 成功）。

    只在**密钥目录及其密钥文件**上调用。不改 owner，因此 owner 始终保有
    ``WRITE_DAC``，任何情况下都能改回来（"ACL 改坏也能恢复"的兜底）。
    """
    mod = _acl()
    if not mod.is_windows():
        return []
    try:
        allowed = acl_allowed_sids()
    except SealKeyError as exc:
        return [str(exc)]
    result = mod.harden(path, is_dir=is_dir, sids=allowed)
    if not result.get("ok"):
        errs = result.get("problems") or []
        if not errs and result.get("error"):
            errs = [str(result["error"])]
        if not errs:
            errs = [f"ACL 收紧失败（未知原因）：{path}"]
        return errs
    return []


def _mkdir_protected(target: Path) -> List[Path]:
    """创建目录（含缺失的各级父目录），**每建一级立刻设受保护 DACL**。

    这正是 R-13 的修复点。旧行为是 ``mkdir(parents=True)``：如果密钥目录被
    删除，重建时会把 ``%LOCALAPPDATA%\\AppData`` 上那条可继承的
    ``CodexSandboxUsers:(OI)(CI)(RX)`` 原样继承下来。现在每创建一级就立刻
    ``D:P`` 截断继承链，沙箱 ACE 在产生的瞬间就被挡在门外。
    """
    missing: List[Path] = []
    cur = target
    while not cur.exists():
        missing.append(cur)
        if cur.parent == cur:                  # 到根了
            break
        cur = cur.parent
    created: List[Path] = []
    for d in reversed(missing):
        try:
            d.mkdir(exist_ok=False)
        except FileExistsError:
            continue                            # 并发创建，以先创建者为准
        except OSError as exc:
            raise SealKeyError(f"无法创建密钥目录（{d}）：{exc}") from exc
        created.append(d)
        if platform_tag() != "windows":
            # D-052 第 5 项：POSIX 上新建的每一级目录显式 chmod 0700，
            # 不依赖进程 umask（运维实测此前靠 umask 077 才得到 0700；umask 022 下会是 0755）。
            # 只处理本函数新建的目录，已存在的目录不改（与「只审计、不改写」口径一致）。
            try:
                os.chmod(d, 0o700)
            except OSError as exc:
                raise SealKeyError(f"无法收紧密钥目录权限为 0700（{d}）：{exc}") from exc
        # 新建瞬间收紧；失败不在这里抛，交给后面的统一审计报错
        _harden_path(d, is_dir=True)
    return created


# --------------------------------------------------------------------- DPAPI
class _DATA_BLOB(ctypes.Structure):
    _fields_ = [("cbData", wintypes.DWORD),
                ("pbData", ctypes.POINTER(ctypes.c_char))]


def _to_blob(data: bytes) -> _DATA_BLOB:
    buf = ctypes.create_string_buffer(data, len(data))
    return _DATA_BLOB(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))


def _from_blob(blob: _DATA_BLOB) -> bytes:
    return ctypes.string_at(blob.pbData, blob.cbData)


def _dpapi_protect(data: bytes) -> bytes:
    try:
        crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    except Exception as exc:                        # noqa: BLE001
        raise SealKeyError(f"DPAPI 不可用（{type(exc).__name__}）") from exc
    blob_in, blob_ent, blob_out = _to_blob(data), _to_blob(_ENTROPY), _DATA_BLOB()
    ok = crypt32.CryptProtectData(
        ctypes.byref(blob_in), "ttauto-seal", ctypes.byref(blob_ent),
        None, None, 0, ctypes.byref(blob_out))
    if not ok:
        raise SealKeyError(
            f"DPAPI 加密失败（WinError {ctypes.get_last_error()}）")
    try:
        return _from_blob(blob_out)
    finally:
        kernel32.LocalFree(blob_out.pbData)


def _dpapi_unprotect(blob: bytes) -> bytes:
    try:
        crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    except Exception as exc:                        # noqa: BLE001
        raise SealKeyError(f"DPAPI 不可用（{type(exc).__name__}）") from exc
    blob_in, blob_ent, blob_out = _to_blob(blob), _to_blob(_ENTROPY), _DATA_BLOB()
    ok = crypt32.CryptUnprotectData(
        ctypes.byref(blob_in), None, ctypes.byref(blob_ent),
        None, None, 0, ctypes.byref(blob_out))
    if not ok:
        # 换用户 / 换机器 / 密文被改 都会走到这里 —— 一律拒绝，不做"猜测性重试"
        raise SealKeyError(
            f"DPAPI 解密失败（WinError {ctypes.get_last_error()}）："
            "密钥不属于当前用户或已被篡改")
    try:
        return _from_blob(blob_out)
    finally:
        kernel32.LocalFree(blob_out.pbData)


# --------------------------------------------------------------------- 平台
def platform_tag() -> str:
    """当前密钥保护方式。**由真实平台决定，不可由配置指定。**"""
    return "windows" if sys.platform == "win32" else "posix"


def protection_name() -> str:
    return "dpapi-user" if platform_tag() == "windows" else "posix-0600"


def perm_problem(mode: int, uid: int, euid: int) -> str:
    """POSIX 权限位/属主检查（纯函数，便于单测直接构造非法值）。"""
    if mode & 0o077:
        return (f"密钥文件权限过宽（{oct(mode & 0o777)}）："
                "同组或其他用户可读，拒绝使用")
    if uid != euid:
        return f"密钥文件属主（uid={uid}）不是当前进程（euid={euid}），拒绝使用"
    return ""


def dir_perm_problem(path: Path) -> str:
    """D-053 第 3 项：POSIX 上密钥目录的 group/other 只要有任何权限位即告警（只读，不改权限）。

    D-054 第 3 项：检查范围扩到密钥目录的上一级（默认布局下即 ``ttauto`` 目录），
    上一级 group/other 不得有写权限（否则同组/其他用户可以把密钥目录整体挪走或替换）。
    目录不存在的一级不检查（由创建路径按 0700 新建）。Windows 不走本检查。"""
    if platform_tag() == "windows":
        return ""
    if path.exists():
        try:
            mode = path.stat().st_mode & 0o777
        except OSError as exc:
            return f"无法读取密钥目录属性（{path}）：{exc}"
        if mode & 0o077:
            return (f"密钥目录权限过宽（{oct(mode)}，{path}）：group/other 有权限位，"
                    "其他用户可能替换或读取密钥文件；请手工收紧为 0700（本系统不自动改权限）")
    parent = path.parent
    if parent != path and parent.exists():
        try:
            pmode = parent.stat().st_mode & 0o7777
        except OSError as exc:
            return f"无法读取密钥上级目录属性（{parent}）：{exc}"
        if pmode & 0o022:
            return (f"密钥上级目录权限过宽（{oct(pmode)}，{parent}）：group/other 有写权限，"
                    "其他用户可能挪走或替换密钥目录；请手工去掉 group/other 写权限（本系统不自动改权限）")
    return ""


def _posix_check(path: Path) -> None:
    try:
        st = path.stat()
    except OSError as exc:
        raise SealKeyError(f"无法读取密钥文件属性：{exc}") from exc
    euid = os.geteuid() if hasattr(os, "geteuid") else st.st_uid
    problem = perm_problem(st.st_mode & 0o777, st.st_uid, euid)
    if problem:
        raise SealKeyError(problem)


# --------------------------------------------------------------------- 路径
def key_file() -> Path:
    """密钥文件路径。三级优先级：显式文件 → 显式目录 → 用户 profile 默认目录。"""
    explicit = str(os.environ.get(ENV_KEY_FILE) or "").strip()
    if explicit:
        return Path(explicit).expanduser().resolve()
    d = str(os.environ.get(ENV_KEY_DIR) or "").strip()
    if d:
        return (Path(d).expanduser() / _DEFAULT_FILENAME).resolve()
    return (default_key_dir() / _DEFAULT_FILENAME).resolve()


def default_key_dir() -> Path:
    """默认密钥目录：``%LOCALAPPDATA%/ttauto/seal`` 或 ``~/.config/ttauto/seal``。"""
    local = str(os.environ.get("LOCALAPPDATA") or "").strip()
    if local:
        return Path(local) / _DEFAULT_SUBDIR
    xdg = str(os.environ.get("XDG_CONFIG_HOME") or "").strip()
    if xdg:
        return Path(xdg) / _DEFAULT_SUBDIR
    return Path.home() / ".config" / _DEFAULT_SUBDIR


def in_project_tree(path: Path) -> bool:
    """密钥文件是否落在项目目录里（落在项目里容易被一起备份/提交，属风险项）。"""
    try:
        from ttauto.paths import PROJECT_ROOT
        return PROJECT_ROOT.resolve() in Path(path).resolve().parents
    except Exception:                              # noqa: BLE001
        return False


# --------------------------------------------------------------------- 密钥环
@dataclass
class SealKey:
    kid: str
    key: bytes

    def __post_init__(self) -> None:
        if len(self.key) != KEY_BYTES:
            raise SealKeyError(f"密钥长度非法：{len(self.key)} 字节（应为 {KEY_BYTES}）")


@dataclass
class KeyRing:
    active: SealKey
    retired: List[SealKey] = field(default_factory=list)
    protection: str = ""
    path: str = ""
    created_at: str = ""
    rotated_at: str = ""

    def find(self, kid: str) -> Optional[SealKey]:
        """按 kid 精确取密钥。未知 kid 返回 ``None``（调用方必须拒绝）。"""
        if self.active.kid == kid:
            return self.active
        for k in self.retired:
            if k.kid == kid:
                return k
        return None

    def kids(self) -> Dict[str, str]:
        out = {self.active.kid: "active"}
        for k in self.retired:
            out[k.kid] = "retired"
        return out

    def status(self) -> Dict[str, Any]:
        """写报告用。**只含 kid，不含密钥材料。**"""
        return {
            "available": True,
            "protection": self.protection,
            "path": self.path,
            "in_project_tree": in_project_tree(Path(self.path)),
            "kids": self.kids(),
            "retired_count": len(self.retired),
            "created_at": self.created_at,
            "rotated_at": self.rotated_at,
        }


def key_id(material: bytes) -> str:
    return hashlib.sha256(material).hexdigest()[:8]


def _new_key() -> SealKey:
    material = secrets.token_bytes(KEY_BYTES)
    return SealKey(kid=key_id(material), key=material)


def _wrap(material: bytes) -> str:
    """把密钥字节包成"落盘形态"：Windows 走 DPAPI，POSIX 走 0600 文件权限。"""
    if platform_tag() == "windows":
        return "dpapi:" + base64.b64encode(_dpapi_protect(material)).decode("ascii")
    return "raw:" + base64.b64encode(material).decode("ascii")


def _scrub_locals_on_error(fn):
    """D-056 第 4 项：解析路径出错时，抛出前清掉本函数及其下层各帧的局部变量（text、data、raw、
    material、密钥字节等可能含原文的值），并丢掉包装层自身持有的参数，使
    ``traceback.TracebackException(capture_locals=True)`` 看不到原文。

    只清局部变量，异常对象原样再抛：类型、消息不变，``__context__`` / ``__cause__`` 不变
    （在 except 块外再抛，不新增异常链）。正常返回路径不受影响。"""
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        err: Optional[BaseException] = None
        try:
            return fn(*args, **kwargs)
        except BaseException as exc:            # noqa: BLE001  原样再抛，不吞
            err = exc
        args = kwargs = None                    # 包装层参数里可能有 text / raw，先丢掉
        tb = err.__traceback__
        traceback.clear_frames(tb)              # 本帧仍在执行会被跳过；下层各帧局部变量清空
        raise err.with_traceback(tb.tb_next if tb is not None else None)
    return wrapper


@_scrub_locals_on_error
def _unwrap(wrapped: str) -> bytes:
    """把落盘形态还原成密钥字节。

    R-15：**Windows 上 ``raw:`` 是硬拒绝，不受任何开关影响。**
    旧实现允许 ``raw:``（注释里写着"从 POSIX 迁移过来"），等于给了攻击者一条
    "把密文换成明文、把 DPAPI 绕过去"的路径 —— A.2 验收中的事故正是把
    ``dpapi:`` 改写成 ``raw:``。迁移场景应该走"在目标平台重新生成密钥"，
    而不是让生产环境长期支持明文材料。
    """
    text = str(wrapped or "")
    if text.startswith("dpapi:"):
        if platform_tag() != "windows":
            raise SealKeyError("密钥是 DPAPI 密文，但当前平台不支持 DPAPI")
        return _dpapi_unprotect(_b64decode_material(text[6:]))
    if text.startswith("raw:"):
        if platform_tag() == "windows":
            raise SealKeyError(
                "Windows 上拒绝明文密钥材料（raw:）：密钥必须以 DPAPI 密文形式落盘。"
                "如确为跨平台迁移，请在 Windows 上重新生成密钥，"
                "拼接或复制 raw 材料一律不接受")
        return _b64decode_material(text[4:])
    raise SealKeyError("密钥材料格式非法（缺少 dpapi:/raw: 前缀）")


class SealKeyDecodeError(SealKeyError):
    """D-055 第 3 项：密钥材料 base64 解码失败（消息不含材料原文；异常链为空）。"""


@_scrub_locals_on_error
def _b64decode_material(s: str) -> bytes:
    """base64 解码密钥材料；失败统一抛 :class:`SealKeyDecodeError`，在 except 块外构造与抛出，
    ``__context__`` / ``__cause__`` 都是 None（binascii.Error 不随异常对象保留）。"""
    out: Optional[bytes] = None
    try:
        out = base64.b64decode(s)
    except (ValueError, TypeError):            # binascii.Error 是 ValueError 的子类
        out = None
    if out is None:
        raise SealKeyDecodeError("密钥材料不是合法 base64") from None
    return out


@_scrub_locals_on_error
def _decode_key_text(raw: bytes) -> str:
    """D-055 第 3 项：密钥文件按 UTF-8 解码；失败统一抛 SealKeyError（消息不含原文，异常链为空）。"""
    text: Optional[str] = None
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        text = None
    if text is None:
        raise SealKeyError("密钥文件不是合法 UTF-8 文本") from None
    return text.replace("\r\n", "\n").replace("\r", "\n")


@_scrub_locals_on_error
def _read_key_text(path: Path) -> str:
    """读取密钥文件文本：读失败与解码失败都在 except 块外抛 SealKeyError。"""
    raw: Optional[bytes] = None
    err = ""
    try:
        raw = path.read_bytes()
    except OSError as exc:
        err = f"无法读取密钥文件：{exc}"
    if raw is None:
        raise SealKeyError(err or "无法读取密钥文件") from None
    return _decode_key_text(raw)


def _ring_to_json(ring: KeyRing) -> str:
    return json.dumps({
        "format": KEY_FORMAT,
        "protection": ring.protection,
        "active": {"kid": ring.active.kid, "material": _wrap(ring.active.key)},
        "retired": [{"kid": k.kid, "material": _wrap(k.key),
                     "retired_at": ring.rotated_at} for k in ring.retired],
        "created_at": ring.created_at,
        "rotated_at": ring.rotated_at,
    }, ensure_ascii=False, indent=2, sort_keys=True)


@_scrub_locals_on_error
def _ring_from_json(text: str, path: Path) -> KeyRing:
    # D-055 第 3 项：可能持有密钥原文的异常（JSONDecodeError.doc 等）只在 except 块里取出不含原文的
    # 说明串，SealKeyError 在 except 块外构造和抛出，__context__ 与 __cause__ 都是 None。
    data: Any = None
    err = ""
    try:
        data = json.loads(text)
    except ValueError as exc:
        err = f"密钥文件不是合法 JSON：{exc}"
    if err:
        raise SealKeyError(err) from None
    if not isinstance(data, dict):
        raise SealKeyError("密钥文件结构非法")
    fmt = str(data.get("format") or "")
    if fmt != KEY_FORMAT:
        # D-055 第 3 项：format 字段的值不写进异常消息
        raise SealKeyError(
            f"密钥文件格式与当前版本 {KEY_FORMAT!r} 不符（拒绝按旧格式解析）")
    active = data.get("active")
    if not isinstance(active, dict):
        raise SealKeyError("密钥文件缺少 active 段")
    act_key: Optional[SealKey] = None
    try:
        act_key = SealKey(kid=str(active["kid"]), key=_unwrap(str(active["material"])))
    except KeyError as exc:
        err = f"密钥文件 active 段字段缺失：{exc}"
    if act_key is None:
        raise SealKeyError(err or "密钥文件 active 段非法") from None
    if act_key.kid != key_id(act_key.key):
        # kid 与材料不自洽，说明文件被手工改过
        raise SealKeyError("active 密钥的 kid 与材料不自洽（文件被改写）")
    retired: List[SealKey] = []
    for item in data.get("retired") or []:
        if not isinstance(item, dict):
            continue
        bad_b64 = False
        k: Optional[SealKey] = None
        try:
            k = SealKey(kid=str(item["kid"]), key=_unwrap(str(item["material"])))
        except SealKeyDecodeError:
            # D-055 第 3 项：base64 非法在 d94251f 上是 binascii.Error 直接抛出、整环不可用；
            # 改为 SealKeyError 后仍须整环失败（不因统一异常类型而变成「跳过」），在 except 块外抛。
            bad_b64 = True
        except (KeyError, SealKeyError):
            # 单个退役密钥坏掉不该让整个环不可用；但它也验不了任何东西
            continue
        if bad_b64:
            raise SealKeyError("退役密钥材料不是合法 base64") from None
        if k is None:
            continue
        if k.kid == key_id(k.key):
            retired.append(k)
    return KeyRing(active=act_key, retired=retired,
                   protection=str(data.get("protection") or protection_name()),
                   path=str(path),
                   created_at=str(data.get("created_at") or ""),
                   rotated_at=str(data.get("rotated_at") or ""))


def _atomic_write(path: Path, text: str) -> None:
    """原子替换密钥文件（轮换用）。

    V4.2-A.3 / R-13：``os.replace`` 会把**临时文件**顶上目标位置 ——
    而临时文件是 ``mkstemp`` 在密钥目录里现建的，如果目录刚被重建过，
    它可能带着继承来的沙箱 ACE。所以替换完成后必须重新收紧并复核 ACL，
    否则"轮换一次就把 R-13 的洞重新打开"。
    """
    _mkdir_protected(path.parent)
    # 与 _create 同理：只审计已存在的目录，不改写它的 DACL
    _acl_guard(path.parent, is_dir=True, action="写回密钥")

    fd, tmp = tempfile.mkstemp(prefix=".sealkey-", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        if platform_tag() != "windows":
            os.chmod(tmp, 0o600)
        # Windows 上不给临时文件单独设 DACL：它建在受保护的密钥目录里，
        # 继承面已经只含白名单主体；显式设反而会与 icacls 的 deny 改写打架
        # （详见 _create 中的说明）。
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise

    file_problems = acl_problems(path)
    if file_problems:
        raise SealKeyError(
            f"写回后的密钥文件 ACL 不合规（{path}）：\n  "
            + "\n  ".join(file_problems))


def _create(path: Path) -> KeyRing:
    """首次生成密钥。用 ``O_CREAT|O_EXCL`` 抢占，输掉竞争的一方去读别人的文件。

    V4.2-A.3 / R-13：创建路径上做了三处加固，缺一不可 ——

    1. **目录逐级受保护创建**（:func:`_mkdir_protected`）：每新建一级就 ``D:P``，
       从根上切断 ``AppData\\Local`` 那条可继承的沙箱 ACE；
    2. **已存在的密钥目录也收紧**：调用方可能自己 ``mkdtemp`` 了一个目录
       （测试/运维），它同样必须是"仅白名单"；
    3. **写入后重新读取实际 ACL**：不看"我设过什么"，只看"现在是什么"；
       不合规就删掉刚写的文件并抛错 —— 不允许留一把 ACL 有问题的新密钥。
    """
    now = _now()
    ring = KeyRing(active=_new_key(), retired=[],
                   protection=protection_name(), path=str(path),
                   created_at=now, rotated_at="")
    text = _ring_to_json(ring)
    try:
        _mkdir_protected(path.parent)
    except SealKeyError:
        raise
    except OSError as exc:
        # 父目录被 ACL 拒绝 / 只读卷 —— 契约要求这里也是 SealKeyError
        raise SealKeyError(f"无法创建密钥目录（{path.parent}）：{exc}") from exc

    # 目录即使是"已存在"的，也必须合规 —— 但**不去改写它**。
    #
    # 这里刻意只审计、不 harden：目录可能是运维/测试自己建的（``mkdtemp``、
    # 手工 ``icacls /deny`` 造拒写场景等）。无条件 ``harden`` 会整体替换 DACL，
    # 把人家刻意加的 deny ACE 悄悄抹掉 —— 那是"为了通过测试而放宽安全"，
    # 正是本阶段明令禁止的做法。合规就继续，不合规就拒绝，责任交还给人。
    _acl_guard(path.parent, is_dir=True, action="创建密钥")

    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        return _read(path)          # 并发创建：以先创建者为准
    except OSError as exc:
        # V4.2-A.1：目录不可写 / 被 ACL 拒绝时，旧实现会把裸 ``PermissionError``
        # 抛给调用方。本模块的契约是"任何失败都是 :class:`SealKeyError`"，
        # 这里补上最后一段 —— 不允许调用方去撞一个未归类的异常，
        # 更不允许"换个位置凑一把新密钥"这种降级。
        raise SealKeyError(f"无法创建密钥文件（{path}）：{exc}") from exc
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
    except Exception as exc:        # noqa: BLE001
        raise SealKeyError(f"写入密钥文件失败：{exc}") from exc
    if platform_tag() != "windows":
        os.chmod(path, 0o600)

    # R-13 第 5/6 条：写完后**重新读取实际 ACL**，检查所有者、继承状态、有效 ACE。
    #
    # 这里刻意**不**对密钥文件单独 harden：策略只由目录一处设定
    # （``OICI`` 继承面），文件靠继承拿到同一组白名单主体。原因是实测发现
    # ``icacls /deny`` 面对"显式 ACE"（``D:P`` 非继承）时会就地改写 allow 掩码 ——
    # 把 ``FA`` 削成 ``0x1f01fe``（丢掉 FILE_READ_DATA），而 ``/remove:d``
    # 不会把它恢复回去，等于"运维加一条临时 deny 就把密钥文件读坏了"。
    # 继承 ACE 则不会被这样改写，所以文件侧只审计、不重设。
    file_problems = acl_problems(path)
    if file_problems:
        # 新文件 ACL 不合规 —— 当场销毁，绝不留给下次 load() 用
        try:
            path.unlink()
        except OSError:
            pass
        raise SealKeyError(
            f"新建密钥文件的 ACL 不合规，已删除该文件（{path}）：\n  "
            + "\n  ".join(file_problems))

    # 立即回读校验：写了一半的文件必须当场发现，而不是等到验签时才报错
    return _read(path)


def _now() -> str:
    from datetime import datetime, timezone, timedelta
    return datetime.now(timezone(timedelta(hours=8))).isoformat(timespec="seconds")


@_scrub_locals_on_error
def _read(path: Path) -> KeyRing:
    """读密钥环。**读之前先验证权限，Windows 上也不例外。**

    V4.2-A.3 / R-13 第 8 条：旧实现在 Windows 上直接跳过权限检查
    （``if platform_tag() != "windows": _posix_check(path)``），理由是
    "Windows 靠 DPAPI 兜底"。但 DPAPI 保护的是**密钥内容**，不是**谁可以
    访问这个文件**：一个能读文件的进程可以在拿到 DPAPI 解出来的密钥之后
    用它签任何东西，也可以在 ACL 允许的范围内把文件替换掉。所以 Windows
    必须做 ACL 校验，而且校验的是真实 DACL。
    """
    if not path.is_file():
        raise SealKeyError(f"密钥文件不存在：{path}")
    if platform_tag() != "windows":
        _posix_check(path)
    else:
        # 文件与密钥目录都要查：只查文件会漏掉"目录被开放、文件被整体替换"
        _acl_guard(path, is_dir=False, action="加载密钥")
        _acl_guard(path.parent, is_dir=True, action="加载密钥")
    text = _read_key_text(path)     # D-055 第 3 项：读/解码失败统一 SealKeyError，异常链为空
    if not text.strip():
        raise SealKeyError("密钥文件为空")

    # R-15：Windows 上"文件里出现明文材料"是**无条件拒绝**，不受
    # ``TTAUTO_SEAL_STRICT_PERMS`` 影响。原因：``_ring_from_json`` 对坏掉的
    # ``retired`` 条目是"跳过继续"的（合理：单个坏条目不该让整环报废），
    # 但 ``raw:`` 不是"坏条目"，它是**明文密钥躺在磁盘上**。如果把这层检查
    # 挂在开关上，那么 strict=0 时这一整段明文会被静默跳过 —— 泄漏依然存在，
    # 却没人报错。所以这一条必须与开关无关。
    if platform_tag() == "windows" and _RAW_MARKER in text:
        raise SealKeyError(
            "Windows 上密钥文件包含未加密的 raw 材料（明文密钥），无条件拒绝使用；"
            "密钥必须以 DPAPI 密文形式落盘")

    return _ring_from_json(text, path)


@_scrub_locals_on_error
def load(force: bool = False) -> KeyRing:
    """加载密钥环（带进程内缓存）。**任何失败都抛 :class:`SealKeyError`。**

    注意本函数**有创建副作用**：密钥文件不存在时会 :func:`_create` 一把新的。
    这是"首次使用自动初始化"的设计，签名/验签入口需要它。

    **状态查询不要用这个函数** —— 见 :func:`_read_ring_readonly` /
    :func:`status`（V4.2-A.4 / N-3）。
    """
    global _CACHE
    path = key_file()
    # D-054 第 3 项：权限过宽时 load() 也拒绝（失败关闭）；只检查、不改权限。
    # 放在缓存之前：已缓存的密钥环在目录被放宽后同样拒绝，不靠缓存放行。
    problem = dir_perm_problem(path.parent)
    if problem:
        raise SealKeyError(problem)
    if _CACHE is not None and not force:
        return _CACHE
    ring = _read(path) if path.is_file() else _create(path)
    problem = dir_perm_problem(path.parent)
    if problem:
        raise SealKeyError(problem)
    if platform_tag() == "windows" and _strict_perms():
        _windows_strict_check(ring, path)
    _CACHE = ring
    return ring


@_scrub_locals_on_error
def _read_ring_readonly(path: Path) -> KeyRing:
    """**纯只读**地取密钥环（V4.2-A.4 / N-3）。

    ## 为什么不能复用 ``load()``

    ``load()`` 在密钥文件缺失时走 ``_create()`` —— 于是"查一下状态"这个动作会
    顺手生成一把新密钥。后果远不止"多一个文件"：

    * 只读审计里查一次状态，就把"密钥缺失"的现场改写成"密钥可用"，
      之后所有"密钥是否缺失"的判断全部失真；
    * 生产密钥被误删/目录被误清时，第一次排查动作反而让系统"看起来正常了"，
      真正的故障被掩盖到下一次真正需要签名时才爆出来；
    * 审计报告的"证据"变成了"我查过，所以存在"，而不是"现在确实存在"。

    ## 只做读，一件写的事都不做

    1. ``is_dir()`` / ``is_file()`` 判断 —— 缺失就报缺失，**不补建**；
    2. :func:`_read` —— 内含 POSIX 权限位检查、Windows 真实 DACL 校验、
       ``raw:`` 明文材料无条件拒绝，**一条安全检查都不少**；
    3. 严格模式下的 :func:`_windows_strict_check` —— 与 ``load()`` 同款冗余检查。

    刻意**不写** ``_CACHE``：状态查询不应该改变本进程后续的密钥来源。
    """
    parent = path.parent
    if not parent.is_dir():
        raise SealKeyError(
            f"密钥目录不存在：{parent}（只读检查，不会自动创建目录）")
    if not path.is_file():
        raise SealKeyError(
            f"密钥文件不存在：{path}（只读检查，不会自动生成密钥）")
    ring = _read(path)
    if platform_tag() == "windows" and _strict_perms():
        _windows_strict_check(ring, path)
    return ring


def reload() -> KeyRing:
    """丢掉缓存并从磁盘重读（跨进程/轮换测试用）。"""
    return load(force=True)


def reset_cache() -> None:
    """仅清空进程内缓存，不读写磁盘（测试用）。"""
    global _CACHE
    _CACHE = None


def _strict_perms() -> bool:
    """是否启用 Windows 严格模式。

    V4.2-A.3 / R-15：**默认值从「关」改成「开」**。

    旧实现默认 ``False``，意味着"生产环境只要没人记得设 ``TTAUTO_SEAL_STRICT_PERMS=1``
    就是宽松模式" —— 这是典型的 fail-open 默认值。现在的口径：

    * 未设置 → Windows 上严格（生产默认值必须是安全的那个）；
    * 显式设 ``0``/``false``/``off`` → 允许放宽，但会在 :func:`status` 里
      以 ``strict_perms: false`` 暴露出来，便于审计；
    * 显式设 ``1``/``true``/``yes``/``on`` → 严格。

    注意：``raw:`` 明文材料的拒绝**不依赖这个开关**（见 :func:`_unwrap`），
    ACL 校验也不依赖（见 :func:`_read`）。这个开关只控制额外的冗余检查。
    """
    raw = os.environ.get(ENV_STRICT_PERMS)
    if raw is None or not str(raw).strip():
        return platform_tag() == "windows"
    return str(raw).strip().lower() in {"1", "true", "yes", "on"}


def _windows_strict_check(ring: KeyRing, path: Path) -> None:
    """Windows 严格模式：拒绝 ``raw:`` 材料 **且校验真实 ACL**。

    V4.2-A.3 / R-13 第 9 条：旧实现只做了一次 ``'"raw:' in text`` 的字符串
    检查，对 ACL 一字未提 —— 于是 ``_windows_strict_check`` 这个名字给出了
    远超实际能力的暗示，`strict` 模式下密钥目录仍可被沙箱组读取。现在两件事
    都做：

    * 文本层面：任何 ``raw:`` 出现即拒绝（连 ``_unwrap`` 都不必走到）；
    * ACL 层面：文件与目录的实际 DACL 必须只有白名单主体。

    注意这两条在 :func:`_read` 里**已经无条件执行过一次**了。本函数是
    ``load()`` 上额外的一层冗余，挂在 ``_strict_perms()`` 之下；也就是说
    即使有人把 ``TTAUTO_SEAL_STRICT_PERMS`` 设成 ``0``，上面两条依然生效 ——
    "严格模式"这个开关已经没有能力放宽密钥安全，只能追加检查。
    """
    text = _read_key_text(path)
    if _RAW_MARKER in text:
        raise SealKeyError(
            "Windows 严格模式：密钥文件包含未加密的 raw 材料，拒绝使用")
    _acl_guard(path, is_dir=False, action="严格模式加载密钥")
    _acl_guard(path.parent, is_dir=True, action="严格模式加载密钥")


def acl_status() -> Dict[str, Any]:
    """报告用 ACL 快照（**只含 SID / 掩码 / 继承标志，不含密钥内容**）。"""
    path = key_file()
    mod = _acl()
    if not mod.is_windows():
        return {"platform": platform_tag(), "checked": False,
                "reason": "非 Windows 平台，改用 POSIX 权限位校验"}
    out: Dict[str, Any] = {"platform": platform_tag(), "checked": True,
                           "file": str(path), "dir": str(path.parent)}
    try:
        out["allowed_sids"] = acl_allowed_sids()
    except SealKeyError as exc:
        out["allowed_sids"] = []
        out["allowed_error"] = str(exc)
    for label, obj, is_dir in (("file", path, False), ("dir", path.parent, True)):
        entry: Dict[str, Any] = {"exists": obj.exists()}
        if obj.exists():
            try:
                desc = mod.describe(obj)
                entry.update({
                    "owner_sid": desc.get("owner_sid"),
                    "dacl_flags": desc.get("dacl_flags"),
                    "protected": desc.get("protected"),
                    "sids_normalized": desc.get("sids_normalized"),
                })
            except Exception as exc:            # noqa: BLE001
                entry["error"] = f"{type(exc).__name__}: {exc}"
            entry["problems"] = acl_problems(obj)
        out[label] = entry
    return out


def current() -> SealKey:
    """当前签名密钥。拿不到密钥 → 抛错（调用方必须拒绝，不得跳过校验）。"""
    return load().active


def rotate() -> Dict[str, Any]:
    """轮换密钥：旧密钥进 ``retired``（只验不签），新密钥成为 ``active``。"""
    ring = load(force=True)
    old = ring.active
    new = _new_key()
    now = _now()
    rotated = KeyRing(active=new, retired=[old] + ring.retired,
                      protection=ring.protection, path=ring.path,
                      created_at=ring.created_at or now, rotated_at=now)
    _atomic_write(Path(ring.path), _ring_to_json(rotated))
    global _CACHE
    _CACHE = None
    return {"previous_kid": old.kid, "active_kid": new.kid,
            "retired_count": len(rotated.retired), "rotated_at": now}


def status() -> Dict[str, Any]:
    """报告用状态。**失败也返回结构**（``available=False`` + 原因），不抛错。

    R-13：失败分支同样附带 ``acl`` 证据面 —— "为什么不可用"必须能指向具体
    主体，而不是只给一句"加载失败"。

    ## V4.2-A.4 / N-3：本函数现在是**纯只读**的

    旧实现内部调 :func:`load`，而 ``load`` 在文件缺失时会 ``_create`` 一把新密钥
    —— 于是"查状态"带上了**创建副作用**。在只读审计里这会把"密钥缺失"现场
    直接改写成"密钥可用"，让排查结论反过来。

    现在只做四件事：

    1. 解析密钥路径（纯计算，``Path.resolve`` 不落盘）；
    2. ``is_dir()`` / ``is_file()`` 判断存在性 —— 缺失就报缺失，**不补建**；
    3. :func:`_read_ring_readonly` 读并校验（POSIX 权限位 / Windows 真实 DACL /
       ``raw:`` 明文一律拒绝），安全检查一条不少；
    4. 汇总 ACL 证据面。

    **明确不做**：创建目录、生成密钥、初始化 keyring、修复 ACL、改权限位、
    写数据库、写日志状态、写配置文件、写进程内缓存。返回结构里的
    ``read_only: True`` 是给审计用的显式标记。
    """
    try:
        path = key_file()
    except Exception as exc:                        # noqa: BLE001
        return {
            "available": False,
            "reason": f"密钥路径无法解析：{type(exc).__name__}: {exc}",
            "read_only": True,
            "platform": platform_tag(),
            "acl": {"checked": False, "error": "路径不可解析，未尝试读取 ACL"},
        }

    try:
        out_acl = acl_status()
    except Exception as exc:                        # noqa: BLE001
        out_acl = {"checked": False, "error": f"{type(exc).__name__}: {exc}"}

    #: 两个分支都要有的公共字段（静态信息 + ACL 证据面 + 只读标记）
    base: Dict[str, Any] = {
        "path": str(path),
        "protection_expected": protection_name(),
        "strict_perms": _strict_perms(),
        "acl": out_acl,
        "read_only": True,
        "platform": platform_tag(),
    }

    try:
        ring = _read_ring_readonly(path)
    except SealKeyError as exc:
        return {**base, "available": False, "reason": str(exc),
                "dir_exists": path.parent.is_dir(),
                "file_exists": path.is_file()}
    except Exception as exc:                        # noqa: BLE001
        return {**base, "available": False,
                "reason": f"{type(exc).__name__}: {exc}",
                "dir_exists": path.parent.is_dir(),
                "file_exists": path.is_file()}

    out = ring.status()
    # 用**实际**路径覆盖文件里记录的历史路径：密钥目录可能被整体搬过，
    # 报告要指向"现在从哪读的"，而不是"当初写在哪"。
    out.update(base)
    out["dir_exists"] = True
    out["file_exists"] = True
    # D-053 第 3 项：已存在的密钥目录 group/other 有任何权限位 → 告警并判不可用
    # （cq gate 的 seal_key_available 随之不通过）；只读，不自动改权限。
    dir_problem = dir_perm_problem(path.parent)
    if dir_problem:
        out["warnings"] = list(out.get("warnings") or []) + [dir_problem]
        out["dir_perm_ok"] = False
        out["available"] = False
        out["reason"] = dir_problem
    else:
        out["dir_perm_ok"] = True
    out["env_key_file"] = bool(str(os.environ.get(ENV_KEY_FILE) or "").strip())
    out["env_key_dir"] = bool(str(os.environ.get(ENV_KEY_DIR) or "").strip())
    # 只报告缓存状态，**不刷新**缓存 —— 状态查询不得改变本进程后续的密钥来源。
    out["cache_loaded"] = _CACHE is not None
    out["cache_matches_disk"] = bool(
        _CACHE is not None and _CACHE.active.kid == ring.active.kid)
    return out


__all__ = [
    "SealKeyError", "SealKey", "KeyRing",
    "KEY_FORMAT", "KEY_BYTES", "ENV_KEY_DIR", "ENV_KEY_FILE", "ENV_STRICT_PERMS",
    "key_file", "default_key_dir", "in_project_tree", "key_id",
    "platform_tag", "protection_name", "perm_problem", "dir_perm_problem",
    "acl_allowed_sids", "acl_problems", "acl_status",
    "load", "reload", "reset_cache", "current", "rotate", "status",
]
