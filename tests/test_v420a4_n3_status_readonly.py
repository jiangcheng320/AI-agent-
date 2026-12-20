"""V4.2-A.4 / N-3：``seal_key.status()`` 纯只读化验收（A–G 七类）。

## N-3 是什么

``content_quality/seal_key.py`` 的 ``status()`` 原本内部调用 ``load()``：

```
status()  →  load()  →  path.is_file() ? _read(path) : _create(path)
                                                   ^^^^^^^^^^^^^^
                                                   创建目录 + 生成新密钥 + 落盘
```

也就是说**"查一下密钥状态"这个动作会顺手生成一把新密钥**。在只读审计里
这会把"密钥缺失"的现场直接改写成"密钥可用"，之后所有基于 ``status()`` 的
判断（包括发布前 ``seal_key_available`` 这道闸门）全部失真。

## 修复口径

``status()`` 只允许"读"和"检查"：

| 允许 | 禁止 |
|---|---|
| 解析路径、``is_dir`` / ``is_file`` 判存在 | 创建目录、生成密钥、初始化 keyring |
| 读文件、解析、DPAPI 解密 | 改 ACL、改权限位、改 owner |
| 校验 POSIX 权限位 / Windows 真实 DACL / 拒绝 ``raw:`` | 写数据库、写日志状态、写配置文件 |
| 汇总 ACL 证据面 | 写进程内缓存（``_CACHE``） |
| 失败时返回 ``available=False`` + 具体原因 | 捕获异常后调初始化函数掩盖缺失 |

**安全等级不降级**：``_read()`` 里的权限位检查、DACL 校验、``raw:`` 无条件
拒绝一条不少；严格模式下的 ``_windows_strict_check`` 照旧执行。

## 七类用例

| 类 | 场景 | 关键断言 |
|---|---|---|
| A | 密钥目录不存在 | 报"目录不存在"，且**目录事后仍不存在** |
| B | 目录存在、密钥文件不存在 | 报"文件不存在"，且**文件事后仍不存在** |
| C | 目录存在但密钥损坏 | 报解析失败；损坏文件内容**逐字节未变** |
| D | keyring 缺 ``active`` | 报缺少 active；文件未被"修复" |
| E | Windows 权限异常（DACL 污染） | 报 ACL 不合规；``status()`` **没有顺手修 ACL** |
| F | 多次调用 ``status()`` | 目录文件清单 / SHA256 / mtime 完全一致，无新增文件 |
| G | 跨进程调用 ``status()`` | 子进程同样不创建、不写入 |
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from content_quality import seal_key  # noqa: E402

WIN_ONLY = pytest.mark.skipif(sys.platform != "win32", reason="仅 Windows 有 DACL")


# ====================================================================
# 工具
# ====================================================================
def _snapshot(d: Path) -> dict:
    """目录快照：``文件名 → (大小, SHA256, mtime_ns)``。目录不存在返回 {}。"""
    if not d.is_dir():
        return {}
    out = {}
    for f in sorted(d.iterdir()):
        if f.is_file():
            out[f.name] = (f.stat().st_size,
                           hashlib.sha256(f.read_bytes()).hexdigest(),
                           f.stat().st_mtime_ns)
        else:
            out[f.name] = ("<dir>", "", 0)
    return out


def _use_dir(monkeypatch, d: Path) -> Path:
    monkeypatch.setenv(seal_key.ENV_KEY_DIR, str(d))
    monkeypatch.delenv(seal_key.ENV_KEY_FILE, raising=False)
    monkeypatch.delenv(seal_key.ENV_STRICT_PERMS, raising=False)
    seal_key.reset_cache()
    return d


def _ring_path(d: Path) -> Path:
    return d / "seal.key.json"


def _assert_readonly_flag(st: dict) -> None:
    assert st.get("read_only") is True, (
        f"status() 没有把自己标成只读，审计无从判断它是否动过磁盘：{st}")


# ====================================================================
# A. 密钥目录不存在
# ====================================================================
def test_a_missing_dir_is_reported_not_created(tmp_path, monkeypatch):
    """目录不存在 → 报"目录不存在"，且**绝不创建目录**。"""
    d = _use_dir(monkeypatch, tmp_path / "no-such-dir" / "seal")
    assert not d.exists(), "前置条件不成立：目录竟然存在"

    st = seal_key.status()

    _assert_readonly_flag(st)
    assert st["available"] is False, st
    assert "目录不存在" in st["reason"], st["reason"]
    assert st["dir_exists"] is False
    assert st["file_exists"] is False
    # 核心断言：查了状态之后目录必须**仍然不存在**
    assert not d.exists(), "status() 创建了密钥目录 —— N-3 未修复"
    assert not d.parent.exists(), "status() 连父目录都创建了"


def test_a2_repeated_status_never_creates_dir(tmp_path, monkeypatch):
    """重复查询也不能"第一次不建、第三次建了"。"""
    d = _use_dir(monkeypatch, tmp_path / "still-missing")
    for i in range(5):
        st = seal_key.status()
        assert st["available"] is False, f"第 {i + 1} 次查询竟报告可用"
        assert not d.exists(), f"第 {i + 1} 次查询创建了目录"


# ====================================================================
# B. 目录存在、密钥文件不存在
# ====================================================================
def test_b_missing_file_is_reported_not_created(tmp_path, monkeypatch):
    """目录在、文件不在 → 报"文件不存在"，且**绝不生成密钥**。"""
    d = tmp_path / "seal-emptydir"
    d.mkdir()
    _use_dir(monkeypatch, d)
    snap_before = _snapshot(d)
    assert snap_before == {}, "前置条件不成立：目录里已经有东西"

    st = seal_key.status()

    _assert_readonly_flag(st)
    assert st["available"] is False, st
    assert "文件不存在" in st["reason"], st["reason"]
    assert st["dir_exists"] is True
    assert st["file_exists"] is False
    # 核心断言：目录里必须**仍然一个文件都没有**
    assert _snapshot(d) == {}, (
        f"status() 在密钥缺失时写入了文件 —— N-3 未修复：{_snapshot(d)}")


def test_b2_missing_file_reason_mentions_no_generation(tmp_path, monkeypatch):
    """拒绝原因要能让人看出"这是只读检查"，而不是"生成失败"。"""
    d = tmp_path / "seal-emptydir2"
    d.mkdir()
    _use_dir(monkeypatch, d)
    reason = seal_key.status()["reason"]
    assert "只读" in reason, f"原因里没有说明这是只读检查：{reason}"


# ====================================================================
# C. 目录存在但密钥损坏
# ====================================================================
def test_c_corrupt_file_is_reported_and_left_untouched(tmp_path, monkeypatch):
    """损坏的密钥文件 → 报解析失败，且**不得被"修好"或删除重建**。"""
    d = tmp_path / "seal"
    _use_dir(monkeypatch, d)
    seal_key.load()                                  # 先正常建一把
    path = _ring_path(d)
    corrupted = b"{not json at all"
    path.write_bytes(corrupted)
    seal_key.reset_cache()

    st = seal_key.status()

    _assert_readonly_flag(st)
    assert st["available"] is False, st
    assert "JSON" in st["reason"] or "解析" in st["reason"], st["reason"]
    # 文件必须逐字节保持损坏状态 —— 不允许"发现坏了就重新生成一把"
    assert path.read_bytes() == corrupted, "status() 改写了损坏的密钥文件"
    assert path.stat().st_size == len(corrupted)


def test_c2_empty_file_is_reported_not_replaced(tmp_path, monkeypatch):
    """空文件同样只报错，不重建。"""
    d = tmp_path / "seal-empty"
    _use_dir(monkeypatch, d)
    seal_key.load()
    path = _ring_path(d)
    path.write_bytes(b"")
    seal_key.reset_cache()

    st = seal_key.status()
    assert st["available"] is False
    assert "为空" in st["reason"], st["reason"]
    assert path.read_bytes() == b"", "status() 往空文件里写了内容"


# ====================================================================
# D. keyring 缺 active
# ====================================================================
def test_d_missing_active_section_is_reported(tmp_path, monkeypatch):
    """结构缺 ``active`` → 报缺少 active 段，文件不被补写。"""
    d = tmp_path / "seal"
    _use_dir(monkeypatch, d)
    seal_key.load()
    path = _ring_path(d)
    data = json.loads(path.read_text(encoding="utf-8"))
    data.pop("active", None)
    broken = json.dumps(data, ensure_ascii=False, indent=2)
    path.write_text(broken, encoding="utf-8")
    seal_key.reset_cache()

    st = seal_key.status()

    _assert_readonly_flag(st)
    assert st["available"] is False, st
    assert "active" in st["reason"], st["reason"]
    assert path.read_text(encoding="utf-8") == broken, "status() 补写了 active 段"


def test_d2_non_dict_active_is_reported(tmp_path, monkeypatch):
    """``active`` 不是对象 → 同样拒绝，不尝试修复。"""
    d = tmp_path / "seal2"
    _use_dir(monkeypatch, d)
    seal_key.load()
    path = _ring_path(d)
    data = json.loads(path.read_text(encoding="utf-8"))
    data["active"] = "not-a-dict"
    path.write_text(json.dumps(data), encoding="utf-8")
    seal_key.reset_cache()

    st = seal_key.status()
    assert st["available"] is False
    assert "active" in st["reason"], st["reason"]


# ====================================================================
# E. Windows 权限异常
# ====================================================================
@WIN_ONLY
def test_e_acl_pollution_is_reported_and_not_repaired(tmp_path, monkeypatch):
    """密钥目录被追加非白名单主体 → 报 ACL 不合规，且 **status() 不修 ACL**。"""
    from content_quality import _win_acl

    foreign = "S-1-5-11"                                     # Authenticated Users
    allowed = ["S-1-5-18", "S-1-5-32-544", _win_acl.current_user_sid()]

    d = tmp_path / "seal-acl"
    _use_dir(monkeypatch, d)
    seal_key.load()
    res = _win_acl.harden(d, is_dir=True, sids=allowed + [foreign])
    assert res["ok"], res
    seal_key.reset_cache()

    st = seal_key.status()

    _assert_readonly_flag(st)
    assert st["available"] is False, st
    assert "ACL" in st["reason"], st["reason"]
    assert (st.get("acl") or {}).get("checked") is True
    assert (st.get("acl") or {})["dir"]["problems"], "status 没报出目录 ACL 问题"

    # 核心断言：status() 只是"报告"，不得顺手把 ACL 收紧
    sids_after = _win_acl.describe(d)["sids_normalized"]
    assert foreign in sids_after, (
        "status() 把外来 ACE 抹掉了 —— 这属于「修一下继续」，是禁止行为；"
        f"现状={sids_after}")


@WIN_ONLY
def test_e2_denied_read_is_reported_without_acl_change(tmp_path, monkeypatch):
    """对密钥文件加拒读 ACE → 报不可用；``status()`` 不得改写该文件的 DACL。"""
    from content_quality import _win_acl

    d = tmp_path / "seal-deny"
    _use_dir(monkeypatch, d)
    seal_key.load()
    key = _ring_path(d)
    proc = subprocess.run(
        ["icacls", str(key), "/deny", f"*{_win_acl.current_user_sid()}:(RD)"],
        capture_output=True, timeout=60)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    seal_key.reset_cache()
    # 关键：加完 deny 之后再取基线 —— 否则会把 icacls 自己造成的改动
    # 误记到 status() 头上。
    sddl_before = _win_acl.read_sddl(key)
    try:
        st = seal_key.status()
        assert st["available"] is False, st
        assert st["reason"], "拒绝但没给原因"
        sddl_after = _win_acl.read_sddl(key)
        # 只在两次都读得到时才比对：读不到说明连 READ_CONTROL 都没了，
        # 那本身就是"未改动"的更强证据（改 DACL 需要 WRITE_DAC）。
        if sddl_before is not None and sddl_after is not None:
            assert sddl_after == sddl_before, (
                "status() 改写了被拒绝读取的密钥文件 DACL")
    finally:
        subprocess.run(["icacls", str(key), "/remove:d",
                        f"*{_win_acl.current_user_sid()}"],
                       capture_output=True, timeout=60)
        seal_key.reset_cache()


@WIN_ONLY
def test_e3_status_and_load_agree_on_acl_pollution(tmp_path, monkeypatch):
    """安全等级不降级：ACL 污染时 ``load()`` 抛错，``status()`` 必须报不可用。"""
    from content_quality import _win_acl

    foreign = "S-1-5-11"
    allowed = ["S-1-5-18", "S-1-5-32-544", _win_acl.current_user_sid()]

    d = tmp_path / "seal-agree"
    _use_dir(monkeypatch, d)
    seal_key.load()
    _win_acl.harden(d, is_dir=True, sids=allowed + [foreign])
    seal_key.reset_cache()

    with pytest.raises(seal_key.SealKeyError):
        seal_key.load()
    seal_key.reset_cache()
    assert seal_key.status()["available"] is False


@WIN_ONLY
def test_e4_status_still_rejects_plaintext_raw_material(tmp_path, monkeypatch):
    """``status()`` 走只读路径，但 ``raw:`` 明文拒绝必须照旧生效（R-15）。"""
    d = tmp_path / "seal-raw"
    _use_dir(monkeypatch, d)
    seal_key.load()
    path = _ring_path(d)
    data = json.loads(path.read_text(encoding="utf-8"))
    plain = b"\x07" * seal_key.KEY_BYTES
    data["active"]["material"] = "raw:" + base64.b64encode(plain).decode()
    data["active"]["kid"] = seal_key.key_id(plain)
    path.write_text(json.dumps(data), encoding="utf-8")
    seal_key.reset_cache()

    st = seal_key.status()
    assert st["available"] is False, "只读路径把明文密钥放行了 —— 安全等级被降低"
    assert "raw" in st["reason"], st["reason"]


# ====================================================================
# F. 多次调用 status：文件清单 / SHA256 一致，无额外文件
# ====================================================================
def test_f_repeated_status_is_byte_identical(tmp_path, monkeypatch):
    """密钥正常时，反复查状态不得产生任何写入（含临时文件）。"""
    d = tmp_path / "seal"
    _use_dir(monkeypatch, d)
    seal_key.load()
    seal_key.reset_cache()                            # 让 status 真去读磁盘

    snap_before = _snapshot(d)
    assert snap_before, "前置条件不成立：密钥目录是空的"

    for i in range(6):
        st = seal_key.status()
        assert st["available"] is True, f"第 {i + 1} 次查询不可用：{st.get('reason')}"
        assert _snapshot(d) == snap_before, (
            f"第 {i + 1} 次 status() 之后目录变了："
            f"{set(_snapshot(d)) ^ set(snap_before)}")


def test_f2_status_does_not_write_process_cache(tmp_path, monkeypatch):
    """``status()`` 不得写进程内缓存 —— 否则后续 ``current()`` 会用查询时的旧值。"""
    d = tmp_path / "seal"
    _use_dir(monkeypatch, d)
    seal_key.load()
    seal_key.reset_cache()
    assert seal_key._CACHE is None

    st = seal_key.status()
    assert st["available"] is True, st
    assert seal_key._CACHE is None, "status() 写了 _CACHE —— 状态查询改变了后续密钥来源"
    assert st["cache_loaded"] is False


def test_f3_status_reflects_rotation_without_filling_cache(tmp_path, monkeypatch):
    """磁盘被轮换过时，``status()`` 如实报告新 kid，同时**不**回填进程缓存。"""
    d = tmp_path / "seal"
    _use_dir(monkeypatch, d)
    old_kid = seal_key.load().active.kid
    seal_key.rotate()                                  # 磁盘上的 active 已换，缓存被清空
    assert seal_key._CACHE is None

    st = seal_key.status()

    assert st["available"] is True, st
    active = [k for k, role in (st.get("kids") or {}).items() if role == "active"]
    assert active, f"status 没报告 active kid：{st.get('kids')}"
    assert active[0] != old_kid, f"status 没读到轮换后的 active：{st.get('kids')}"
    assert old_kid in (st.get("kids") or {}), "旧 kid 应作为 retired 出现"
    # 核心：状态查询不得把磁盘内容塞回缓存
    assert seal_key._CACHE is None, "status() 回填了 _CACHE"
    assert st["cache_loaded"] is False
    assert st["cache_matches_disk"] is False


# ====================================================================
# G. 跨进程 status：仍无文件创建 / 写入
# ====================================================================
CHILD_CODE = textwrap.dedent("""
    import json, sys
    from content_quality import seal_key
    st = seal_key.status()
    print(json.dumps({
        "available": st.get("available"),
        "reason": st.get("reason") or "",
        "read_only": st.get("read_only"),
    }, ensure_ascii=False))
""")


def _run_child(key_dir: Path | None) -> dict:
    env = os.environ.copy()
    env["PYTHONPATH"] = str(ROOT)
    env["PYTHONIOENCODING"] = "utf-8"
    if key_dir is None:
        env.pop(seal_key.ENV_KEY_DIR, None)
    else:
        env[seal_key.ENV_KEY_DIR] = str(key_dir)
    env.pop(seal_key.ENV_KEY_FILE, None)
    proc = subprocess.run([sys.executable, "-c", CHILD_CODE],
                          capture_output=True, text=True, timeout=180,
                          cwd=str(ROOT), env=env)
    assert proc.returncode == 0, f"子进程失败：{proc.stdout}\n{proc.stderr}"
    line = [ln for ln in proc.stdout.strip().splitlines() if ln.startswith("{")]
    assert line, f"子进程没有输出结果：{proc.stdout!r} / {proc.stderr!r}"
    return json.loads(line[-1])


def test_g_child_process_does_not_create_missing_dir(tmp_path):
    """子进程查一个不存在的密钥目录 → 报不可用，且目录事后仍不存在。"""
    d = tmp_path / "child-missing" / "seal"
    assert not d.exists()

    out = _run_child(d)

    assert out["read_only"] is True, out
    assert out["available"] is False, out
    assert "目录不存在" in out["reason"], out
    assert not d.exists(), "子进程的 status() 创建了密钥目录 —— 跨进程同样有副作用"


def test_g2_child_process_does_not_touch_existing_key(tmp_path):
    """子进程查一把已存在的密钥 → 逐字节不变、无新增文件。"""
    d = tmp_path / "child-existing"
    # 用子进程自己建一把（避免主进程缓存干扰）
    build = textwrap.dedent("""
        from content_quality import seal_key
        seal_key.load()
    """)
    env = os.environ.copy()
    env["PYTHONPATH"] = str(ROOT)
    env["PYTHONIOENCODING"] = "utf-8"
    env[seal_key.ENV_KEY_DIR] = str(d)
    env.pop(seal_key.ENV_KEY_FILE, None)
    proc = subprocess.run([sys.executable, "-c", build], capture_output=True,
                          text=True, timeout=180, cwd=str(ROOT), env=env)
    assert proc.returncode == 0, proc.stderr
    snap_before = _snapshot(d)
    assert snap_before, "前置条件不成立：子进程没建出密钥"

    out = _run_child(d)

    assert out["available"] is True, out
    assert _snapshot(d) == snap_before, "子进程 status() 改动了密钥目录"


# ====================================================================
# 静态约束：status() 的实现里不得出现创建类调用
# ====================================================================
def test_h_status_source_has_no_create_calls():
    """源码级约束：``status()`` 函数体内不得出现 ``load(`` / ``_create(`` /
    ``mkdir`` / ``_mkdir_protected`` / ``_harden_path`` / ``_atomic_write``。

    这不是"测函数行为"，而是防回归：只要有人把 ``load()`` 加回去，
    上面 A–G 的行为可能因为缓存等原因仍然"看起来正常"，但副作用链条又回来了。
    """
    import inspect
    src = inspect.getsource(seal_key.status)
    banned = ["load(", "_create(", "mkdir", "_mkdir_protected", "_harden_path",
              "_atomic_write", "harden("]
    hits = [b for b in banned if b in src]
    assert not hits, f"status() 里出现了创建/写入类调用：{hits}\n{src}"
    # 必须用的是只读读取函数
    assert "_read_ring_readonly" in src, "status() 没有走只读读取路径"
