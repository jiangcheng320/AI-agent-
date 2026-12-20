"""确保项目根目录在 sys.path 中，使 `import ttauto` 在任何运行方式下都成立。

## 测试密钥目录隔离（V4.2-A / R-02 起，V4.2-A.3 加固）

* 不污染真实的用户密钥目录（``%LOCALAPPDATA%/ttauto/seal``）；
* 同一会话内所有测试、以及测试里拉起的子进程，都看到**同一把密钥** ——
  跨进程验证测试才有意义；
* 通过环境变量传递，子进程 ``subprocess.run`` 默认继承，无需逐个显式传参。

## V4.2-A.3：为什么这里多了三道硬保护

V4.2-A.2 只读验收期间发生过一次真实事故：验证脚本只隔离了数据库
（``TTAUTO_DB_ROLE=test``）而**忘了隔离密钥环**，于是 ``seal_key.key_file()``
落回默认路径，对**生产密钥文件**执行了 ``icacls /deny`` 与「把 DPAPI 密文改成
``raw:`` 明文」两次写操作。虽然事后逐字节恢复，但这类失误不该有第二次机会。

因此本文件在**会话最早期**（模块导入时，早于任何测试收集）就：

1. 算出「生产密钥路径」的规范集合（默认目录 + 可能被环境变量覆盖的等价路径）；
2. 强制把 ``TTAUTO_SEAL_KEY_DIR`` 指向本次会话专属的临时目录；
3. **断言**该目录不在生产密钥路径之下，否则直接终止会话（``pytest.exit``）；
4. 每个测试开始前再校验一次（防止某个用例中途改写环境变量后忘记还原）；
5. 会话结束时复查生产密钥文件 SHA256 与会话开始时一致，不一致则让会话失败。

第 3、4 条是硬闸门：**只要路径指向生产密钥目录，就拒绝执行**，不给"小心一点"
的余地。第 5 条让"静默写坏生产密钥"这件事无法以绿色测试结束。
"""
from __future__ import annotations

import hashlib
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


# ====================================================================
# 生产密钥路径：唯一真身
# ====================================================================
def _production_key_files() -> set[str]:
    """本项目**可能**被当作生产密钥文件的路径集合（小写、已 resolve）。

    覆盖 ``seal_key.default_key_dir()`` 的全部三个分支，避免"换了个环境变量
    就绕过了这条判定"。
    """
    out: set[str] = set()
    candidates = []
    local = str(os.environ.get("LOCALAPPDATA") or "").strip()
    if local:
        candidates.append(Path(local) / "ttauto" / "seal" / "seal.key.json")
    xdg = str(os.environ.get("XDG_CONFIG_HOME") or "").strip()
    if xdg:
        candidates.append(Path(xdg) / "ttauto" / "seal" / "seal.key.json")
    candidates.append(Path.home() / ".config" / "ttauto" / "seal" / "seal.key.json")
    for p in candidates:
        try:
            out.add(str(p.expanduser().resolve()).lower())
        except (OSError, RuntimeError, ValueError):
            out.add(str(p).lower())
    return out


_PROD_KEY_FILES = _production_key_files()
#: 生产密钥**目录**集合（密钥文件所在目录）
_PROD_KEY_DIRS = {str(Path(p).parent) for p in _PROD_KEY_FILES}


def _key_path_problem(value: object) -> str:
    """判断一个"密钥目录 / 密钥文件"值是否指向生产位置。

    返回空串表示安全；否则返回人类可读的原因（用于断言失败信息）。
    """
    raw = str(value or "").strip()
    if not raw:
        return ""
    try:
        p = Path(raw).expanduser().resolve()
    except (OSError, RuntimeError, ValueError) as exc:
        return f"路径无法解析：{raw!r}（{exc}）"
    s = str(p).lower()
    if s in _PROD_KEY_FILES:
        return f"直接指向生产密钥文件：{p}"
    for d in _PROD_KEY_DIRS:
        if s == d or s.startswith(d + os.sep):
            return f"位于生产密钥目录之下：{p}"
    return ""


ISOLATION_EXIT_CODE = 3


def key_env_problems() -> list[str]:
    """当前环境下 ``TTAUTO_SEAL_KEY_DIR`` / ``_FILE`` 指向生产位置的问题列表。"""
    problems = []
    for name in ("TTAUTO_SEAL_KEY_DIR", "TTAUTO_SEAL_KEY_FILE"):
        val = os.environ.get(name)
        problem = _key_path_problem(val)
        if problem:
            problems.append(f"{name}={val!r} → {problem}")
    return problems


def _isolation_message(problems: list[str], where: str) -> str:
    return (
        "【测试密钥隔离失败】检测到测试试图访问生产密钥位置，已拒绝执行：\n  "
        + "\n  ".join(problems)
        + f"\n（触发点：{where}）\n"
        "请设置 TTAUTO_SEAL_KEY_DIR 指向独立临时目录后重试。"
    )


def assert_isolated_key_path(*, where: str) -> None:
    """断言当前密钥环境变量**没有**指向生产位置。不满足就中止整个会话。"""
    problems = key_env_problems()
    if problems:
        import pytest
        pytest.exit(_isolation_message(problems, where), returncode=ISOLATION_EXIT_CODE)


# ====================================================================
# 会话级隔离
# ====================================================================
def _sha256_of(path: str | Path) -> str | None:
    try:
        h = hashlib.sha256()
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return None


def _refuse_at_import(msg: str) -> None:
    """导入期拒绝执行。

    这里**不能**用 ``pytest.exit()``：在 conftest 模块导入阶段它会被 pytest 当成
    ``ImportError`` 处理，退出码变成 4（USAGE_ERROR），与"密钥隔离失败"混在一起
    无法区分。直接 ``SystemExit(3)`` 才能给出稳定、可 grep 的信号。

    此刻还没有创建或读取任何密钥文件，``SystemExit`` 跳过 pytest 的清理是安全的。
    """
    print(msg, file=sys.stderr, flush=True)
    raise SystemExit(ISOLATION_EXIT_CODE)


#: 会话专属临时密钥目录（跨进程测试要用它，故会话结束前不删）
_SEAL_KEY_DIR: Path
_EXPLICIT_DIR = str(os.environ.get("TTAUTO_SEAL_KEY_DIR") or "").strip()

# 关键顺序：**先整体体检，再决定接管方式**。
# 只在"已经设置了 DIR"时才体检是一个漏洞：只设 TTAUTO_SEAL_KEY_FILE 指向生产
# 密钥文件的情形会被后面那句 pop 悄悄清掉，错误被掩盖。所以这里无条件先查。
_pre = key_env_problems()
if _pre:
    _refuse_at_import(_isolation_message(_pre, "conftest 导入期"))

# 如果外部已经显式指定了密钥目录，我们不去覆盖它 —— 但那必须是安全位置
# （上面已经校验过）。只有外部完全没指定时，才由我们创建临时目录兜底。
if _EXPLICIT_DIR:
    _SEAL_KEY_DIR = Path(_EXPLICIT_DIR).expanduser().resolve()
    _SEAL_KEY_DIR.mkdir(parents=True, exist_ok=True)
else:
    # D-054 第 3 项：密钥上级目录也不得有 group/other 写权限；mkdtemp 直接落在 /tmp（1777）下
    # 会被 load() 拒绝，所以建 0700 的会话临时上级目录，在其中建 0700 的 seal 子目录。
    _SEAL_KEY_BASE = Path(tempfile.mkdtemp(prefix="ttauto-sealkey-"))
    _SEAL_KEY_DIR = _SEAL_KEY_BASE / "seal"
    _SEAL_KEY_DIR.mkdir(mode=0o700)

_ISOLATION_PROBLEM = _key_path_problem(_SEAL_KEY_DIR)
if _ISOLATION_PROBLEM:
    # 临时目录本身落在生产位置 —— 属于环境异常（TMP 被指到 profile 深处），
    # 不能继续，否则后面的"隔离"是假的。
    _refuse_at_import(
        f"【测试密钥隔离失败】临时密钥目录落在生产位置：{_SEAL_KEY_DIR}（{_ISOLATION_PROBLEM}）")

os.environ["TTAUTO_SEAL_KEY_DIR"] = str(_SEAL_KEY_DIR)
os.environ.pop("TTAUTO_SEAL_KEY_FILE", None)
#: 外部指定的目录不归我们所有，会话结束不删（避免删掉别人准备好的 fixture）
_OWNS_KEY_DIR = not _EXPLICIT_DIR

#: 会话开始时生产密钥的指纹，结束时用来证明"没被写过"
_PROD_KEY_SHA_AT_START: dict[str, str | None] = {
    p: (_sha256_of(p) if Path(p).is_file() else None) for p in _PROD_KEY_FILES
}


# ====================================================================
# 供测试自查的 fixture
# ====================================================================
#: pytest 不保证把 conftest 以 ``"conftest"`` 之名注册进 ``sys.modules``，
#: 测试代码想读上面的模块级状态只能走 fixture —— 这也是 pytest 的惯用法。
try:
    import pytest as _pytest

    @_pytest.fixture(scope="session")
    def prod_key_baseline() -> dict[str, str | None]:
        """会话开始时生产密钥文件的 SHA256 快照（路径 → 哈希，不存在为 None）。"""
        return dict(_PROD_KEY_SHA_AT_START)

    @_pytest.fixture(scope="session")
    def isolated_key_dir() -> Path:
        """本会话使用的隔离密钥目录。"""
        return _SEAL_KEY_DIR

    @_pytest.fixture(scope="session")
    def production_key_files() -> set[str]:
        """生产密钥文件的候选路径集合（小写、已 resolve）。"""
        return set(_PROD_KEY_FILES)
except Exception:                       # pragma: no cover - pytest 缺席时的兜底
    pass


# ====================================================================
# pytest 钩子
# ====================================================================
def pytest_configure(config):          # noqa: ARG001 - pytest 钩子
    """收集开始前做一次全量校验。"""
    assert_isolated_key_path(where="pytest_configure")


def pytest_collection_finish(session):  # noqa: ARG001 - pytest 钩子
    assert_isolated_key_path(where="pytest_collection_finish")


def pytest_runtest_setup(item):        # noqa: ARG001 - pytest 钩子
    """每个测试开始前再确认一次。

    成本是一次 ``Path.resolve()``，可以忽略；换来的是"某个用例中途改了
    环境变量却没还原"不会污染后续用例的保证。
    """
    assert_isolated_key_path(where=f"pytest_runtest_setup[{item.nodeid}]")


def pytest_sessionfinish(session, exitstatus):   # noqa: ARG001 - pytest 钩子
    """会话结束：①清临时密钥目录；②复查生产密钥未被改动。"""
    import shutil

    # ---- ② 生产密钥完整性（在清理之前做，与清理无关）----
    changed = []
    for path, before in _PROD_KEY_SHA_AT_START.items():
        after = _sha256_of(path) if Path(path).is_file() else None
        if before != after:
            changed.append((path, before, after))
    if changed:
        print("\n【严重】测试会话期间生产密钥文件发生变化：")
        for path, before, after in changed:
            print(f"  {path}\n    before={before}\n    after ={after}")
        print("  本次会话的测试结果不可采信，请立即排查。")
        # 让会话以失败结束：绿色结果不能掩盖"写坏了生产密钥"
        session.exitstatus = 1

    # ---- ① 清理临时目录（失败不影响结果）----
    # 只删我们自己创建的，外部显式指定的目录不归我们处置。
    if _OWNS_KEY_DIR:
        shutil.rmtree(_SEAL_KEY_DIR.parent, ignore_errors=True)
