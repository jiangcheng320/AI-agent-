"""测试密钥隔离守卫 —— 供**不经过 pytest** 的验证脚本使用。

## 这个文件为什么存在

V4.2-A.2 的验证脚本是一次性 ``python script.py`` 程序，**不会加载**
``conftest.py``。那次事故的直接原因就是：脚本隔离了数据库却忘了隔离密钥环，
``seal_key.key_file()`` 落回默认路径，两次写操作打在**生产密钥文件**上。

``conftest.py`` 的钩子只能保护 pytest。因此把同一套判定抽到这里，
让任何独立脚本都能用一行代码获得同等保护：

    import sys; sys.path.insert(0, r"<项目根>"); sys.path.insert(0, r"<项目根>\tests")
    import _guard
    _guard.require_isolated_key_dir()                     # 无隔离 → 自动建临时目录
    _guard.require_isolated_key_dir(tag="my-probe")       # 同上，可带标签

## 设计原则

* **默认创建临时目录**：调用方什么都不做也是安全的（fail-safe，不是 fail-open）。
* **显式指定但不安全 → 立即退出 (code 3)**：不给"我以为设对了"的空间。
* **不读、不输出、不复制密钥内容**：本模块只做路径判断，绝不开密钥文件。
* 判定口径与 ``conftest.py`` 完全一致，避免两套规则打架 —— 这里 import 它的
  纯函数，不复制实现。
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path
from typing import Optional

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

#: 与 conftest 一致的退出码（便于在 shell 里 grep）
GUARD_EXIT_CODE = 3


def _conftest():
    """取项目根 ``conftest.py`` 的纯函数。

    直接 import ``conftest`` 会执行其模块级代码（强制接管密钥目录），对独立
    脚本来说正是我们想要的副作用 —— 但不利于"只想问一句安不安全"。所以这里
    按文件路径加载，并复用它的判定函数，避免两套规则漂移。
    """
    import importlib.util

    path = ROOT / "conftest.py"
    if not path.is_file():
        return None
    spec = importlib.util.spec_from_file_location("_ttauto_tests_conftest", path)
    if spec is None or spec.loader is None:
        return None
    mod = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(mod)
    except SystemExit:
        # conftest 自己在导入期就拒绝了 —— 原样向上抛，别吞掉
        raise
    except Exception:            # pragma: no cover - 环境异常
        return None
    return mod


def production_key_files() -> set[str]:
    """生产密钥文件路径集合（小写、已 resolve）。"""
    mod = _conftest()
    if mod is not None:
        return set(mod._PROD_KEY_FILES)
    local = str(os.environ.get("LOCALAPPDATA") or "").strip()
    out = set()
    if local:
        out.add(str((Path(local) / "ttauto" / "seal" / "seal.key.json").resolve()).lower())
    out.add(str((Path.home() / ".config" / "ttauto" / "seal" / "seal.key.json").resolve()).lower())
    return out


def key_path_problem(value: object) -> str:
    """单个值是否指向生产密钥位置。空串 = 安全。"""
    mod = _conftest()
    if mod is not None:
        return mod._key_path_problem(value)
    raw = str(value or "").strip()
    if not raw:
        return ""
    try:
        p = Path(raw).expanduser().resolve()
    except (OSError, RuntimeError, ValueError) as exc:
        return f"路径无法解析：{raw!r}（{exc}）"
    prod = production_key_files()
    dirs = {str(Path(x).parent) for x in prod}
    s = str(p).lower()
    if s in prod:
        return f"直接指向生产密钥文件：{p}"
    for d in dirs:
        if s == d or s.startswith(d + os.sep):
            return f"位于生产密钥目录之下：{p}"
    return ""


def key_env_problems() -> list[str]:
    """当前环境里所有不合规的密钥路径设置。"""
    problems = []
    for name in ("TTAUTO_SEAL_KEY_DIR", "TTAUTO_SEAL_KEY_FILE"):
        problem = key_path_problem(os.environ.get(name))
        if problem:
            problems.append(f"{name}={os.environ.get(name)!r} → {problem}")
    return problems


def require_isolated_key_dir(*, tag: str = "ttauto-probe",
                             temporary: bool = True) -> Path:
    """确保密钥目录已隔离；返回可用的目录 Path。

    * 未设置 → 建一个 ``tempfile.mkdtemp`` 目录并写入环境变量；
    * 已设置且安全 → 原样返回（不覆盖调用方的选择）；
    * 已设置但指向生产 → ``SystemExit(GUARD_EXIT_CODE)``，**在动任何文件之前**。

    ``temporary=False`` 时若未设置就直接退出（用于"必须显式隔离"的严格场景）。
    """
    current = str(os.environ.get("TTAUTO_SEAL_KEY_DIR") or "").strip()

    # 入口第一件事：整体体检。**先拒绝，再补救** —— 曾经这里直接落到
    # "建临时目录"分支并把 TTAUTO_SEAL_KEY_FILE 悄悄 pop 掉，结果是
    # "只设了 FILE 指向生产密钥"这种错误被静默掩盖（探针 CASE D 抓到的缺口）。
    # 静默清掉虽然安全，但把一个应当暴露的调用方缺陷藏起来了。
    pre = key_env_problems()
    if pre:
        _die(pre, tag)

    if current:
        problem = key_path_problem(current)
        if problem:
            _die([f"TTAUTO_SEAL_KEY_DIR={current!r} → {problem}"], tag)
        target = Path(current).expanduser().resolve()
        target.mkdir(parents=True, exist_ok=True)
        return target

    if not temporary:
        _die(["TTAUTO_SEAL_KEY_DIR 未设置；本场景要求显式隔离，拒绝使用默认路径"], tag)

    # D-054 第 3 项：密钥上级目录也不得有 group/other 写权限；mkdtemp 直接落在 /tmp（1777）
    # 下会被 load() 拒绝，所以先建 0700 的临时上级目录，再在其中建 0700 的 seal 子目录。
    target = Path(tempfile.mkdtemp(prefix=f"{tag}-")) / "seal"
    target.mkdir(mode=0o700)
    problem = key_path_problem(target)
    if problem:
        _die([f"临时目录落在生产位置：{target} → {problem}"], tag)
    os.environ["TTAUTO_SEAL_KEY_DIR"] = str(target)
    os.environ.pop("TTAUTO_SEAL_KEY_FILE", None)
    return target


def _die(problems, tag: str) -> None:
    msg = (
        "【测试密钥隔离失败】检测到脚本试图访问生产密钥位置，已拒绝执行：\n  "
        + "\n  ".join(problems)
        + f"\n（触发点：{tag}）\n"
        "请设置 TTAUTO_SEAL_KEY_DIR 指向独立临时目录后重试。"
    )
    print(msg, file=sys.stderr)
    raise SystemExit(GUARD_EXIT_CODE)


def production_key_sha256() -> dict[str, Optional[str]]:
    """生产密钥文件的 SHA256 快照（**只算哈希，不读取内容到内存之外**）。"""
    import hashlib

    out: dict[str, Optional[str]] = {}
    for p in sorted(production_key_files()):
        try:
            h = hashlib.sha256()
            with open(p, "rb") as f:
                for chunk in iter(lambda: f.read(1 << 20), b""):
                    h.update(chunk)
            out[p] = h.hexdigest()
        except OSError:
            out[p] = None
    return out


__all__ = [
    "require_isolated_key_dir", "key_path_problem", "key_env_problems",
    "production_key_files", "production_key_sha256", "GUARD_EXIT_CODE",
]
