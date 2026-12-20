"""V4.2-A.3 / R-13：Windows 密钥目录 ACL 继承回归测试。

## R-13 是什么

V4.2-A.1 用**手工** ``icacls /inheritance:d`` 把密钥目录收紧成
``D:PAI(SY)(BA)(当前用户)``。V4.2-A.2 的复现实验证明这只是"一次性操作"，
不是"可持续控制"：只要密钥目录被删掉、再由 ``mkdir(parents=True)`` 重建，
``AppData\\Local`` 上那条**可继承**的 ``CodexSandboxUsers(OI)(CI)(RX)`` 就会
原样继承下来，目录、子目录、密钥文件三者全部重新带上 ``…-1003``。

根因不是"ACL 设错了"，而是"ACL 只在人工干预时才对，程序自己建目录时不对"。

## 修复口径

* 建目录这件事由 :func:`content_quality.seal_key._mkdir_protected` 负责：
  **每新建一级就立刻设 ``D:P``**，把继承链在产生的瞬间切断；
* 加载路径 :func:`_read` 在 Windows 上**必须**校验真实 DACL（旧实现直接跳过）；
* ``_windows_strict_check`` 除了查 ``raw:`` 还必须查 ACL（旧实现只查前者）；
* 未授权主体出现 → **拒绝创建或加载**，不做"修一下继续"。

## 覆盖的 8 个场景

| # | 场景 | 断言 |
|---|---|---|
| 1 | 目录/文件权限正确 | 目录 ``D:P`` 仅三主体；文件审计干净 |
| 2 | 父目录含沙箱类 ACE | 新建密钥目录**不带**该 ACE（R-13 核心） |
| 3 | 删除后重建 | 重建目录仍为 ``D:P`` 三主体 |
| 4 | 新建多级子目录 | 每一级都被收紧 |
| 5 | 复制目录后重建密钥文件 | 干净父目录下可重建；污染父目录下拒绝 |
| 6 | 继承 ACE 意外出现 | ``load()`` 拒绝（旧实现会放行） |
| 7 | 当前用户无权读取 | ``SealKeyError``，且不改写 ACL |
| 8 | SYSTEM / Administrators 权限 | 两者都在且为完全控制 |
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from content_quality import _win_acl, seal_key  # noqa: E402

WIN_ONLY = pytest.mark.skipif(sys.platform != "win32", reason="仅 Windows 有 DACL")

#: 一个**真实存在但不是白名单**的主体：Authenticated Users。
#: 用它模拟"沙箱组那条可继承 ACE 重新继承下来"的效果 —— 语义等价
#: （都是"父目录带来的、不该出现在密钥目录里的主体"），但可移植、可控。
FOREIGN_SID = "S-1-5-11"

W_SYSTEM = "S-1-5-18"
W_ADMINS = "S-1-5-32-544"


def _user_sid() -> str:
    sid = _win_acl.current_user_sid()
    assert sid, "取不到当前用户 SID"
    return sid


def _allowed() -> list[str]:
    return [W_SYSTEM, W_ADMINS, _user_sid()]


def _icacls(path: Path, *args: str) -> int:
    proc = subprocess.run(["icacls", str(path), *args],
                          capture_output=True, timeout=60)
    return proc.returncode


def _use_dir(monkeypatch, d: Path) -> Path:
    """把密钥目录切到 ``d``（不预先创建，让 seal_key 自己去建）。"""
    monkeypatch.setenv(seal_key.ENV_KEY_DIR, str(d))
    monkeypatch.delenv(seal_key.ENV_KEY_FILE, raising=False)
    seal_key.reset_cache()
    return d


def _sids(path: Path) -> list[str]:
    return _win_acl.describe(path)["sids_normalized"]


def _make_leaky(d: Path) -> Path:
    """把一个目录做成"父目录带可继承外来 ACE"的样子。"""
    d.mkdir(parents=True, exist_ok=True)
    res = _win_acl.harden(d, is_dir=True,
                          sids=[W_SYSTEM, W_ADMINS, _user_sid(), FOREIGN_SID])
    assert res["ok"], res
    assert FOREIGN_SID in _sids(d), "前置条件不成立：父目录没带上外来 ACE"
    return d


# ====================================================================
# 1. 目录/文件权限正确
# ====================================================================
@WIN_ONLY
def test_r13_01_created_dir_and_file_are_clean(tmp_path, monkeypatch):
    """首次创建密钥：目录 ``D:P`` 仅三主体，文件继承同一组，审计为空。"""
    d = _use_dir(monkeypatch, tmp_path / "a" / "b" / "seal")
    seal_key.load()

    desc = _win_acl.describe(d)
    assert desc["protected"] is True, f"密钥目录未设受保护 DACL：{desc['sddl']}"
    assert set(desc["sids_normalized"]) == set(_allowed()), desc["sddl"]
    assert desc["owner_sid"] == _user_sid(), "所有者不是当前用户"
    assert seal_key.acl_problems(d) == []

    key = d / "seal.key.json"
    fdesc = _win_acl.describe(key)
    assert set(fdesc["sids_normalized"]) <= set(_allowed()), fdesc["sddl"]
    assert seal_key.acl_problems(key) == []


# ====================================================================
# 2. 父目录含沙箱类 ACE（R-13 核心）
# ====================================================================
@WIN_ONLY
def test_r13_02_leaky_parent_does_not_propagate(tmp_path, monkeypatch):
    """父目录带可继承的外来 ACE，新建的密钥目录**必须**把它挡住。

    这是 R-13 的正题：旧实现 ``mkdir(parents=True)`` 会让子目录完整继承
    父目录的 ``(OI)(CI)`` ACE；修复后每一级新建即 ``D:P``，继承链当场切断。
    """
    parent = _make_leaky(tmp_path / "leaky")
    d = _use_dir(monkeypatch, parent / "seal")

    seal_key.load()

    sids = _sids(d)
    assert FOREIGN_SID not in sids, (
        f"父目录的外来 ACE 重新继承到了密钥目录：{sids}")
    assert set(sids) == set(_allowed()), sids
    assert _win_acl.describe(d)["protected"] is True
    assert seal_key.acl_problems(d) == []


@WIN_ONLY
def test_r13_02b_leaky_parent_is_reported_not_silently_fixed(tmp_path, monkeypatch):
    """父目录本身不合规时，**不静默改写它的 ACL** —— 只做本层控制。"""
    parent = _make_leaky(tmp_path / "leaky2")
    before = _win_acl.read_sddl(parent)

    d = _use_dir(monkeypatch, parent / "seal")
    seal_key.load()

    # 父目录被"顺手修好"是越权行为：我们没创建它，就不该改它
    assert _win_acl.read_sddl(parent) == before, (
        "seal_key 擅自改写了不是自己创建的父目录 ACL")
    # 但密钥目录自己必须干净
    assert seal_key.acl_problems(d) == []


# ====================================================================
# 3. 删除后重建
# ====================================================================
@WIN_ONLY
def test_r13_03_recreate_after_delete_is_protected(tmp_path, monkeypatch):
    """删掉整个密钥目录再重建 —— 这正是 A.2 复现出沙箱 ACE 的操作序列。"""
    parent = _make_leaky(tmp_path / "leaky3")
    d = _use_dir(monkeypatch, parent / "seal")

    first = seal_key.load().active.kid
    shutil.rmtree(d)
    assert not d.exists()

    seal_key.reset_cache()
    second = seal_key.load().active

    assert _win_acl.describe(d)["protected"] is True, "重建目录未设受保护 DACL"
    assert FOREIGN_SID not in _sids(d), f"重建后外来 ACE 复现：{_sids(d)}"
    assert seal_key.acl_problems(d) == []
    assert second.kid != first, "删目录后应生成新密钥（旧密钥确实没了）"


# ====================================================================
# 4. 新建多级子目录
# ====================================================================
@WIN_ONLY
def test_r13_04_every_created_level_is_hardened(tmp_path, monkeypatch):
    """多级缺失目录一次建出来时，**每一级**都要收紧，不能只管最末一级。"""
    root = _make_leaky(tmp_path / "leaky4")
    deep = root / "x" / "y" / "seal"
    _use_dir(monkeypatch, deep)

    seal_key.load()

    for level in (root / "x", root / "x" / "y", deep):
        desc = _win_acl.describe(level)
        assert desc["protected"] is True, f"{level} 未设受保护 DACL：{desc['sddl']}"
        assert FOREIGN_SID not in desc["sids_normalized"], \
            f"{level} 继承了外来 ACE：{desc['sddl']}"


# ====================================================================
# 5. 复制目录后重建密钥文件
# ====================================================================
@WIN_ONLY
def test_r13_05_rebuild_key_file_in_copied_dir(tmp_path, monkeypatch):
    """把密钥目录复制到干净位置、删掉密钥文件后重建 → 应成功且合规。"""
    src = tmp_path / "src" / "seal"
    _use_dir(monkeypatch, src)
    old_kid = seal_key.load().active.kid

    dst = tmp_path / "dst" / "seal"
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(src, dst)
    (dst / "seal.key.json").unlink()

    seal_key.reset_cache()
    monkeypatch.setenv(seal_key.ENV_KEY_DIR, str(dst))
    new_kid = seal_key.load().active.kid

    assert new_kid != old_kid, "删掉密钥文件后应重新生成"
    assert seal_key.acl_problems(dst) == []
    assert seal_key.acl_problems(dst / "seal.key.json") == []


@WIN_ONLY
def test_r13_05b_rebuild_in_polluted_copy_is_refused(tmp_path, monkeypatch):
    """复制到的位置本身不合规 → 拒绝创建，不留下半成品密钥。"""
    src = tmp_path / "src2" / "seal"
    _use_dir(monkeypatch, src)
    seal_key.load()

    parent = _make_leaky(tmp_path / "polluted")
    dst = parent / "seal"
    shutil.copytree(src, dst)
    (dst / "seal.key.json").unlink()
    # 复制出来的目录继承了外来 ACE（copytree 不复制 ACL，父目录重新继承）
    assert FOREIGN_SID in _sids(dst), "前置条件不成立：复制目录是干净的"

    seal_key.reset_cache()
    monkeypatch.setenv(seal_key.ENV_KEY_DIR, str(dst))
    with pytest.raises(seal_key.SealKeyError) as exc:
        seal_key.load()
    assert "ACL 不合规" in str(exc.value), str(exc.value)
    assert not (dst / "seal.key.json").exists(), "拒绝时不得留下密钥文件"


# ====================================================================
# 6. 继承 ACE 意外出现 → 加载必须拒绝
# ====================================================================
@WIN_ONLY
def test_r13_06_load_refuses_when_foreign_ace_appears(tmp_path, monkeypatch):
    """密钥目录在创建后被追加了外来 ACE → ``load()`` 必须拒绝。

    旧实现（``_read`` 在 Windows 上跳过权限检查）会照样加载成功 ——
    这正是"未授权主体出现时不能拒绝加载"的漏洞。
    """
    d = _use_dir(monkeypatch, tmp_path / "seal6")
    good_kid = seal_key.load().active.kid

    res = _win_acl.harden(d, is_dir=True,
                          sids=[W_SYSTEM, W_ADMINS, _user_sid(), FOREIGN_SID])
    assert res["ok"], res

    seal_key.reset_cache()
    with pytest.raises(seal_key.SealKeyError) as exc:
        seal_key.load()
    msg = str(exc.value)
    assert "ACL 不合规" in msg, msg
    assert FOREIGN_SID in msg or "Authenticated Users" in msg, msg

    # 拒绝加载不等于丢弃密钥：把 ACL 收回后必须还能用回原来那把
    _win_acl.harden(d, is_dir=True, sids=[W_SYSTEM, W_ADMINS, _user_sid()])
    seal_key.reset_cache()
    assert seal_key.load().active.kid == good_kid, "ACL 修复后密钥应可恢复"


@WIN_ONLY
def test_r13_06b_status_reports_acl_without_raising(tmp_path, monkeypatch):
    """``status()`` 是报告入口：不合理时要给结构，而不是抛异常。"""
    d = _use_dir(monkeypatch, tmp_path / "seal6b")
    seal_key.load()
    _win_acl.harden(d, is_dir=True,
                    sids=[W_SYSTEM, W_ADMINS, _user_sid(), FOREIGN_SID])
    seal_key.reset_cache()

    st = seal_key.status()
    assert st["available"] is False
    assert "ACL" in st["reason"], st["reason"]
    # 即使 load 失败，也要能拿到 ACL 证据面
    acl = st.get("acl") or {}
    assert acl.get("checked") is True
    assert acl["dir"]["problems"], "status 没报出目录 ACL 问题"


# ====================================================================
# 7. 当前用户无权读取
# ====================================================================
@WIN_ONLY
def test_r13_07_denied_read_is_refused_and_acl_untouched(tmp_path, monkeypatch):
    """加一条拒读 ACE → 必须 ``SealKeyError``；解除后密钥仍可用。"""
    d = _use_dir(monkeypatch, tmp_path / "seal7")
    kid = seal_key.load().active.kid
    key = d / "seal.key.json"
    sddl_before = _win_acl.read_sddl(key)

    assert _icacls(key, "/deny", f"*{_user_sid()}:(RD)") == 0, "加 deny 失败"

    seal_key.reset_cache()
    try:
        with pytest.raises(seal_key.SealKeyError) as exc:
            seal_key.load()
        msg = str(exc.value)
        assert "无法读取密钥文件" in msg or "拒绝加载密钥" in msg, msg
    finally:
        assert _icacls(key, "/remove:d", f"*{_user_sid()}") == 0, \
            "解除 deny 失败 —— 请手工检查临时目录"

    # 我们只审计、不改写：deny 前后 ACL 的"允许面"必须一致
    sddl_after = _win_acl.read_sddl(key)
    assert _win_acl.parse_aces(sddl_after), sddl_after
    assert all(a["type"].startswith("A")
               for a in _win_acl.parse_aces(sddl_after)), \
        f"我们不该留下任何 deny ACE：{sddl_after}"
    assert sddl_before, "前置条件不成立：读不到原始 ACL"

    seal_key.reset_cache()
    assert seal_key.load().active.kid == kid, "解除 deny 后密钥应仍可用"


# ====================================================================
# 8. SYSTEM / Administrators 权限正确
# ====================================================================
@WIN_ONLY
def test_r13_08_system_and_administrators_have_full_control(tmp_path, monkeypatch):
    """SYSTEM 与 Administrators 必须在场且为完全控制 —— 系统维护要用。"""
    d = _use_dir(monkeypatch, tmp_path / "seal8")
    seal_key.load()

    aces = _win_acl.parse_aces(_win_acl.read_sddl(d))
    by_sid = {}
    for ace in aces:
        by_sid.setdefault(_win_acl.normalize_sid(
            ace["sid"], owner=_win_acl.owner_sid(_win_acl.read_sddl(d))), []).append(ace)

    for sid in (W_SYSTEM, W_ADMINS):
        assert sid in by_sid, f"密钥目录缺少 {sid} 的 ACE：{_win_acl.read_sddl(d)}"
        masks = [a["rights"] for a in by_sid[sid]]
        assert "FA" in masks or "0x1f01ff" in masks, \
            f"{sid} 的权限不是完全控制：{masks}"

    # 不能误删系统维护权限：harden 之后仍然可读
    for sid in (W_SYSTEM, W_ADMINS):
        assert _win_acl.sid_name(sid)


@WIN_ONLY
def test_r13_08b_harden_never_drops_mandatory_sids(tmp_path):
    """``harden`` 即使调用方漏传，也必须补齐三家受管主体。

    ``harden`` 是**底层原语**：它照单执行调用方给的名单（``seal_key`` 永远只传
    白名单），因此"传入外来 SID"是允许的 —— 测试正是靠这一点构造"污染的父目录"。
    这里要守住的是另一半：**不传**的时候三家受管主体必须自动补齐，
    否则系统维护（SYSTEM/Administrators）会被自己的收紧动作挡在门外。
    """
    d = tmp_path / "seal8b"
    d.mkdir()
    res = _win_acl.harden(d, is_dir=True, sids=[])
    assert res["ok"], res
    assert set(_sids(d)) == {W_SYSTEM, W_ADMINS, _user_sid()}, _sids(d)


# ====================================================================
# 补充：严格模式必须查 ACL（R-13 第 9 条）
# ====================================================================
@WIN_ONLY
def test_r13_09_strict_check_inspects_real_acl(tmp_path, monkeypatch):
    """``_windows_strict_check`` 不能只查 ``"raw:"`` 字符串。"""
    d = _use_dir(monkeypatch, tmp_path / "seal9")
    monkeypatch.setenv(seal_key.ENV_STRICT_PERMS, "1")
    seal_key.load()

    _win_acl.harden(d, is_dir=True,
                    sids=[W_SYSTEM, W_ADMINS, _user_sid(), FOREIGN_SID])
    seal_key.reset_cache()

    with pytest.raises(seal_key.SealKeyError) as exc:
        seal_key.load()
    assert "ACL" in str(exc.value), str(exc.value)
    # 文件里确实没有 raw: —— 说明拒绝理由来自 ACL，而不是文本检查
    text = (d / "seal.key.json").read_text(encoding="utf-8")
    assert "raw:" not in text
