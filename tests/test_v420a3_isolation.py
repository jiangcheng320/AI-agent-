"""V4.2-A.3 阶段 0：测试密钥路径隔离的回归测试。

## 背景

V4.2-A.2 只读验收期间，一份一次性验证脚本只隔离了数据库（``TTAUTO_DB_ROLE=test``）
却忘了隔离密钥环，于是 ``seal_key.key_file()`` 落回 ``%LOCALAPPDATA%\\ttauto\\seal``，
对**生产密钥文件**做了两次写操作。事后虽已逐字节恢复，但说明「靠人记得设环境变量」
不是控制措施。

本文件的职责：把"隔离"这件事变成**可被 CI 反复证明**的断言，而不是一次性的手工检查。

## 覆盖矩阵

| 编号 | 场景 | 期望 |
|---|---|---|
| S0-1 | 本会话 ``TTAUTO_SEAL_KEY_DIR`` | 必须是临时目录，且在项目/生产密钥目录之外 |
| S0-2 | 本会话生产密钥 SHA256 | 与会话开始时一致 |
| S0-3 | 内部 ``seal_key.key_file()`` | 落在隔离目录内 |
| S0-4 | 子进程 pytest，``DIR`` 指向生产 | 退出码 3，一行测试都不跑 |
| S0-5 | 子进程 pytest，``FILE`` 指向生产 | 退出码 3 |
| S0-6 | 子进程 ``import _guard`` 直接调用 | ``SystemExit(3)`` |
| S0-7 | ``_guard`` 未设变量时 | 自动建临时目录，不碰生产 |
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
TESTS = ROOT / "tests"

#: 与 conftest 保持一致的语义：只要退出码是 3 就算"拒绝执行"
REFUSED = 3


def _conftest_module():
    """拿到已加载的 conftest 模块（可能拿不到，见各用例的 fixture 兜底）。

    pytest 不保证以 ``"conftest"`` 这个名字注册 —— 实际用的是
    ``conftest`` / ``tests.conftest`` / 带 rootdir 前缀的唯一名，某些版本
    甚至不写入 ``sys.modules``。所以这里只当作"尽力而为"，真正的数据来源
    是 conftest 暴露的 fixture。
    """
    target = (ROOT / "conftest.py").resolve()
    for mod in list(sys.modules.values()):
        f = getattr(mod, "__file__", None)
        if not f:
            continue
        try:
            if Path(f).resolve() == target:
                return mod
        except (OSError, ValueError):
            continue
    return None


def _prod_key_files(prod_key_baseline: dict["str", "str | None"] | None = None) -> set[str]:
    mod = _conftest_module()
    if mod is not None and hasattr(mod, "_PROD_KEY_FILES"):
        return set(mod._PROD_KEY_FILES)
    if prod_key_baseline:
        return set(prod_key_baseline)
    local = os.environ.get("LOCALAPPDATA") or ""
    assert local, "LOCALAPPDATA 缺失，无法定位生产密钥路径"
    return {str(Path(local) / "ttauto" / "seal" / "seal.key.json")}


def _prod_key_dirs() -> set[str]:
    local = os.environ.get("LOCALAPPDATA") or ""
    assert local, "LOCALAPPDATA 缺失，无法定位生产密钥目录"
    return {str((Path(local) / "ttauto" / "seal").resolve()).lower()}


def _sha256(path: str | Path):
    import hashlib

    try:
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()
    except OSError:
        return None


def _poisoned_env(**overrides) -> dict[str, str]:
    """构造子进程环境：在干净基线上叠加指定的密钥变量。"""
    env = {k: v for k, v in os.environ.items()
           if k not in ("TTAUTO_SEAL_KEY_DIR", "TTAUTO_SEAL_KEY_FILE")}
    env.update({k: v for k, v in overrides.items() if v is not None})
    return env


# ====================================================================
# S0-1 / S0-2 / S0-3：会话内自检
# ====================================================================
@pytest.mark.skipif(sys.platform != "win32", reason="非 Windows 平台跳过：本用例断言 Windows 生产密钥路径 %LOCALAPPDATA%\\ttauto\\seal 的隔离，Linux 无 LOCALAPPDATA 与该生产密钥；Windows 上照常执行，以 Windows 官方全量为准")
def test_s0_1_session_key_dir_is_isolated():
    """本会话的密钥目录必须存在、可写，且不在生产位置之下。"""
    raw = os.environ.get("TTAUTO_SEAL_KEY_DIR")
    assert raw, "conftest 未设置 TTAUTO_SEAL_KEY_DIR —— 隔离机制失效"
    d = Path(raw).resolve()
    assert d.is_dir(), f"隔离目录不存在：{d}"

    low = str(d).lower()
    for prod in _prod_key_files():
        assert low != str(Path(prod)).lower(), f"隔离目录就是生产密钥文件：{d}"
    for pdir in _prod_key_dirs():
        assert low != pdir and not low.startswith(pdir + os.sep), \
            f"隔离目录落在生产密钥目录之下：{d}"

    # 必须真的能写（某些沙箱会给一个存在但只读的目录）
    probe = d / ".write_probe"
    probe.write_text("ok", encoding="utf-8")
    assert probe.read_text(encoding="utf-8") == "ok"
    probe.unlink()


@pytest.mark.skipif(sys.platform != "win32", reason="非 Windows 平台跳过：本用例断言 Windows 生产密钥路径 %LOCALAPPDATA%\\ttauto\\seal 的隔离，Linux 无 LOCALAPPDATA 与该生产密钥；Windows 上照常执行，以 Windows 官方全量为准")
def test_s0_2_production_key_untouched(prod_key_baseline):
    """生产密钥文件与会话开始时逐字节一致。

    基线由 conftest 在**导入期**捕获（早于任何测试），因此这里比对的是
    真实的"会话开始 → 现在"变化，而不是测试自己临时拍的快照。
    """
    assert isinstance(prod_key_baseline, dict), "conftest 未暴露基线 fixture"
    assert prod_key_baseline, "生产密钥基线为空 —— 路径探测失败，等于没有保护"

    changed = []
    for path, before in prod_key_baseline.items():
        after = _sha256(path) if Path(path).is_file() else None
        if before != after:
            changed.append((path, before, after))
    assert not changed, (
        "测试期间生产密钥文件被改动：\n"
        + "\n".join(f"  {p}\n    before={b}\n    after ={a}" for p, b, a in changed)
    )

    # 基线本身不能是"文件不存在"，否则这条断言恒真，等于没测
    if not any(prod_key_baseline.values()):
        pytest.skip("隔离环境没有既存生产密钥，无法证明已有密钥字节不变")


@pytest.mark.skipif(sys.platform != "win32", reason="非 Windows 平台跳过：本用例断言 Windows 生产密钥路径 %LOCALAPPDATA%\\ttauto\\seal 的隔离，Linux 无 LOCALAPPDATA 与该生产密钥；Windows 上照常执行，以 Windows 官方全量为准")
def test_s0_3_internal_key_file_lands_in_isolated_dir():
    """内部 ``seal_key.key_file()`` 必须解析到隔离目录之内。"""
    from content_quality import seal_key

    kf = seal_key.key_file()
    resolved = Path(kf).resolve()
    iso = Path(os.environ["TTAUTO_SEAL_KEY_DIR"]).resolve()
    assert str(resolved).lower().startswith(str(iso).lower() + os.sep), \
        f"seal_key.key_file() 不在隔离目录内：{resolved} vs {iso}"

    low = str(resolved).lower()
    for prod in _prod_key_files():
        assert low != str(Path(prod)).lower(), f"seal_key.key_file() 指向生产密钥：{resolved}"


# ====================================================================
# S0-4 / S0-5：子进程 pytest 被投毒时必须拒绝执行
# ====================================================================
def _run_pytest_subprocess(env: dict[str, str]) -> subprocess.CompletedProcess:
    """在干净目标上跑一个极小测试集，只看"是否被拒绝执行"。"""
    return subprocess.run(
        [sys.executable, "-m", "pytest", "tests/test_config.py",
         "-q", "-p", "no:cacheprovider", "--no-header"],
        cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=180,
    )


@pytest.mark.skipif(sys.platform != "win32", reason="非 Windows 平台跳过：本用例断言 Windows 生产密钥路径 %LOCALAPPDATA%\\ttauto\\seal 的隔离，Linux 无 LOCALAPPDATA 与该生产密钥；Windows 上照常执行，以 Windows 官方全量为准")
def test_s0_4_subprocess_pytest_refuses_poisoned_dir():
    """``TTAUTO_SEAL_KEY_DIR`` 指向生产密钥目录 → 退出码 3，且没有测试被收集执行。"""
    prod_dir = str(Path(sorted(_prod_key_files())[0]).parent)
    proc = _run_pytest_subprocess(_poisoned_env(TTAUTO_SEAL_KEY_DIR=prod_dir))

    assert proc.returncode == REFUSED, (
        f"期望退出码 {REFUSED}，实际 {proc.returncode}\n"
        f"stdout:\n{proc.stdout[-1500:]}\nstderr:\n{proc.stderr[-1500:]}"
    )
    combined = proc.stdout + proc.stderr
    assert "测试密钥隔离失败" in combined, "拒绝原因未出现在输出里"
    # 一条测试都不该跑：--no-header + -q 下正常通过会是 "15 passed"
    assert " passed" not in combined, f"投毒后仍有测试被执行：\n{combined[-1500:]}"


@pytest.mark.skipif(sys.platform != "win32", reason="非 Windows 平台跳过：本用例断言 Windows 生产密钥路径 %LOCALAPPDATA%\\ttauto\\seal 的隔离，Linux 无 LOCALAPPDATA 与该生产密钥；Windows 上照常执行，以 Windows 官方全量为准")
def test_s0_5_subprocess_pytest_refuses_poisoned_file():
    """``TTAUTO_SEAL_KEY_FILE`` 指向生产密钥文件 → 退出码 3。"""
    prod_file = sorted(_prod_key_files())[0]
    proc = _run_pytest_subprocess(_poisoned_env(TTAUTO_SEAL_KEY_FILE=prod_file))

    assert proc.returncode == REFUSED, (
        f"期望退出码 {REFUSED}，实际 {proc.returncode}\n"
        f"stdout:\n{proc.stdout[-1500:]}\nstderr:\n{proc.stderr[-1500:]}"
    )
    combined = proc.stdout + proc.stderr
    assert "测试密钥隔离失败" in combined
    assert " passed" not in combined, f"投毒后仍有测试被执行：\n{combined[-1500:]}"


# ====================================================================
# S0-6 / S0-7：pytest 之外的守卫（A.2 事故的真实入口）
# ====================================================================
_GUARD_SNIPPET = """
import os, sys
sys.path.insert(0, {root!r})
sys.path.insert(0, {tests!r})
import _guard
try:
    d = _guard.require_isolated_key_dir(tag="s0-subprocess")
except SystemExit as exc:
    print("REFUSED", exc.code)
    raise
print("ALLOWED", d)
"""


def _run_guard(env: dict[str, str]) -> subprocess.CompletedProcess:
    code = _GUARD_SNIPPET.format(root=str(ROOT), tests=str(TESTS))
    return subprocess.run([sys.executable, "-c", code],
                          cwd=str(ROOT), env=env, capture_output=True,
                          text=True, timeout=120)


@pytest.mark.skipif(sys.platform != "win32", reason="非 Windows 平台跳过：本用例断言 Windows 生产密钥路径 %LOCALAPPDATA%\\ttauto\\seal 的隔离，Linux 无 LOCALAPPDATA 与该生产密钥；Windows 上照常执行，以 Windows 官方全量为准")
def test_s0_6_guard_module_refuses_production_paths():
    """独立脚本入口：直接 ``import _guard`` 也必须拒绝生产路径。"""
    prod_dir = str(Path(sorted(_prod_key_files())[0]).parent)
    prod_file = sorted(_prod_key_files())[0]

    for name, value in (("TTAUTO_SEAL_KEY_DIR", prod_dir),
                        ("TTAUTO_SEAL_KEY_FILE", prod_file)):
        proc = _run_guard(_poisoned_env(**{name: value}))
        assert proc.returncode == REFUSED, (
            f"{name} 投毒未被拒绝（退出码 {proc.returncode}）\n"
            f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
        )
        assert f"REFUSED {REFUSED}" in proc.stdout
        assert "测试密钥隔离失败" in proc.stderr


@pytest.mark.skipif(sys.platform != "win32", reason="非 Windows 平台跳过：本用例断言 Windows 生产密钥路径 %LOCALAPPDATA%\\ttauto\\seal 的隔离，Linux 无 LOCALAPPDATA 与该生产密钥；Windows 上照常执行，以 Windows 官方全量为准")
def test_s0_7_guard_module_auto_isolates_when_unset():
    """未设置任何变量时，守卫自动建临时目录 —— fail-safe 而不是 fail-open。"""
    proc = _run_guard(_poisoned_env())
    assert proc.returncode == 0, f"守卫意外失败：\n{proc.stdout}\n{proc.stderr}"
    assert "ALLOWED" in proc.stdout

    reported = proc.stdout.split("ALLOWED", 1)[1].strip()
    low = reported.lower()
    for pdir in _prod_key_dirs():
        assert low != pdir and not low.startswith(pdir + os.sep), \
            f"守卫给的目录落在生产位置：{reported}"
    # 必须是个真实存在过的临时目录
    assert "temp" in low or "tmp" in low, f"守卫目录不像临时目录：{reported}"
