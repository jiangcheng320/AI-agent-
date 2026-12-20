"""D-054 第 3 项（负责人 18:35 授权）：权限过宽时 ``seal_key.load()`` 也拒绝（失败关闭）。

检查范围：密钥目录本身（group/other 任何权限位，沿用 D-053）+ 上一级目录（默认布局下的
``ttauto`` 目录，group/other 不得有写权限）。不自动改权限；Windows 行为不变。

一律使用 pytest 的 tmp 目录；不读取、不 stat、不触碰 ``~/.config/ttauto`` 下的任何真实文件。
"""
from __future__ import annotations

import hashlib
import os
import stat
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
TESTS = Path(__file__).resolve().parent
for _p in (ROOT, TESTS):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from content_quality import ReleaseGate  # noqa: E402
from content_quality import seal_key  # noqa: E402
from content_quality.seal_key import ENV_KEY_DIR, ENV_KEY_FILE  # noqa: E402
from ttauto.queue import status as st  # noqa: E402

from _seed_helpers import TRUSTED_ADAPTER, TRUSTED_SOURCE, TRUSTED_URL  # noqa: E402

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX 权限位语义；Windows 行为不变")

DIR_WIDE = [0o750, 0o705, 0o755, 0o777, 0o710, 0o701, 0o720, 0o702, 0o770]
PARENT_BAD = [0o775, 0o757, 0o1777, 0o777, 0o770, 0o720, 0o702, 0o722, 0o1770]
PARENT_OK = [0o755, 0o700, 0o750, 0o711, 0o705, 0o1755, 0o555]


def _mode(p: Path) -> int:
    return stat.S_IMODE(os.stat(p).st_mode)


def _digest(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


@pytest.fixture
def tmp_key(tmp_path, monkeypatch):
    """tmp_path/ttauto/seal/seal.key.json：模拟默认布局 ``ttauto/seal``，全部在 tmp 下。"""
    monkeypatch.delenv(ENV_KEY_DIR, raising=False)
    monkeypatch.delenv(ENV_KEY_FILE, raising=False)
    home = tmp_path / "ttauto"
    home.mkdir(mode=0o700)
    path = home / "seal" / "seal.key.json"
    monkeypatch.setenv(ENV_KEY_FILE, str(path))
    seal_key.reset_cache()
    seal_key.load(force=True)
    seal_key.reset_cache()
    assert _mode(path.parent) == 0o700 and _mode(home) == 0o700
    assert str(path).startswith(str(tmp_path))
    yield path
    try:
        os.chmod(path.parent, 0o700)
        os.chmod(home, 0o700)
    finally:
        seal_key.reset_cache()


def test_tmp_only_never_default_location(tmp_key, tmp_path):
    assert seal_key.key_file() == tmp_key
    assert Path(seal_key.key_file()).is_relative_to(tmp_path)


def test_0700_both_levels_load_ok(tmp_key):
    ring = seal_key.load(force=True)
    assert ring is not None
    assert seal_key.status()["available"] is True


@pytest.mark.parametrize("mode", DIR_WIDE, ids=[oct(m) for m in DIR_WIDE])
def test_load_refuses_wide_seal_dir(tmp_key, mode):
    before = _digest(tmp_key)
    os.chmod(tmp_key.parent, mode)
    with pytest.raises(seal_key.SealKeyError, match="密钥目录权限过宽") as ei:
        seal_key.load(force=True)
    assert oct(mode) in str(ei.value)
    assert _mode(tmp_key.parent) == mode           # 不自动改权限
    assert _digest(tmp_key) == before              # 不动密钥文件
    assert seal_key.status()["available"] is False


@pytest.mark.parametrize("mode", PARENT_BAD, ids=[oct(m) for m in PARENT_BAD])
def test_load_and_status_refuse_parent_group_other_write(tmp_key, mode):
    home = tmp_key.parent.parent
    before = _digest(tmp_key)
    os.chmod(home, mode)
    with pytest.raises(seal_key.SealKeyError, match="密钥上级目录权限过宽") as ei:
        seal_key.load(force=True)
    assert oct(mode) in str(ei.value)
    s = seal_key.status()
    assert s["available"] is False
    assert "上级目录权限过宽" in s["reason"]
    assert _mode(home) == mode
    assert _mode(tmp_key.parent) == 0o700
    assert _digest(tmp_key) == before


@pytest.mark.parametrize("mode", PARENT_OK, ids=[oct(m) for m in PARENT_OK])
def test_parent_without_group_other_write_is_allowed(tmp_key, mode):
    home = tmp_key.parent.parent
    os.chmod(home, mode)
    try:
        seal_key.load(force=True)
        assert seal_key.status()["available"] is True
        assert _mode(home) == mode
    finally:
        os.chmod(home, 0o700)


def test_cached_ring_is_refused_after_dir_widened(tmp_key):
    seal_key.load()                                 # 先进缓存
    os.chmod(tmp_key.parent.parent, 0o777)
    with pytest.raises(seal_key.SealKeyError, match="上级目录权限过宽"):
        seal_key.load()                             # 不带 force 也不得靠缓存放行
    os.chmod(tmp_key.parent.parent, 0o700)
    os.chmod(tmp_key.parent, 0o755)
    with pytest.raises(seal_key.SealKeyError, match="密钥目录权限过宽"):
        seal_key.load()


def test_bad_parent_refuses_before_creating_key(tmp_path, monkeypatch):
    monkeypatch.delenv(ENV_KEY_DIR, raising=False)
    home = tmp_path / "ttauto"
    home.mkdir(mode=0o700)
    os.chmod(home, 0o775)
    path = home / "seal" / "seal.key.json"
    monkeypatch.setenv(ENV_KEY_FILE, str(path))
    seal_key.reset_cache()
    try:
        with pytest.raises(seal_key.SealKeyError, match="上级目录权限过宽"):
            seal_key.load(force=True)
        assert not path.exists() and not path.parent.exists()   # 失败关闭：不新建密钥
        assert _mode(home) == 0o775
    finally:
        os.chmod(home, 0o700)
        seal_key.reset_cache()


def test_tmp_sticky_parent_is_refused(tmp_path):
    """/tmp 式 1777（带 sticky）的上一级同样拒绝：不为 sticky 开豁免。"""
    home = tmp_path / "shared"
    home.mkdir(mode=0o700)
    os.chmod(home, 0o1777)
    d = home / "seal"
    d.mkdir(mode=0o700)
    try:
        assert "0o1777" in seal_key.dir_perm_problem(d)
    finally:
        os.chmod(home, 0o700)


def test_dir_perm_problem_helper_parent(tmp_path):
    home = tmp_path / "ttauto"
    home.mkdir(mode=0o700)
    d = home / "seal"
    d.mkdir(mode=0o700)
    assert seal_key.dir_perm_problem(d) == ""
    os.chmod(home, 0o720)
    assert "0o720" in seal_key.dir_perm_problem(d)
    os.chmod(home, 0o702)
    assert "0o702" in seal_key.dir_perm_problem(d)
    os.chmod(home, 0o755)
    assert seal_key.dir_perm_problem(d) == ""
    os.chmod(home, 0o700)


def test_windows_behavior_unchanged(tmp_path, monkeypatch):
    home = tmp_path / "ttauto"
    home.mkdir(mode=0o700)
    d = home / "seal"
    d.mkdir(mode=0o700)
    os.chmod(home, 0o777)
    os.chmod(d, 0o777)
    try:
        monkeypatch.setattr(seal_key, "platform_tag", lambda: "windows")
        assert seal_key.dir_perm_problem(d) == ""
    finally:
        os.chmod(d, 0o700)
        os.chmod(home, 0o700)


def _ready_task(tmp_path):
    from ttauto.queue import TaskQueue
    q = TaskQueue(tmp_path / "q_d054.db")
    q.init_db()
    now = datetime.now(timezone(timedelta(hours=8)))
    title = "王曼昱横扫佐藤瞳夺冠"
    task, _ = q.create_task(
        task_type="hotspot", dedup_key=f"d054-seal-{now.timestamp()}", title=title,
        source=TRUSTED_SOURCE, source_url=TRUSTED_URL, trend_id="tr-d054",
        payload={"title": title, "source": TRUSTED_SOURCE,
                 "adapter_key": TRUSTED_ADAPTER, "source_url": TRUSTED_URL,
                 "trend_id": "tr-d054", "hot_value": 1, "rank": 1,
                 "collected_at": now.isoformat(), "extra": {}},
        status=st.READY,
    )
    return q, task


class _NoRecorder:
    def latest_matching(self, content_id, sha):        # noqa: ARG002
        return None


def _seal_check(q, task):
    gate = ReleaseGate(_NoRecorder(), timezone="Asia/Shanghai", task_queue=q)
    checks = {c.name: c for c in gate._final_evidence_review(task, tid=task.task_id)}
    return checks["seal_key_available"]


def test_gate_passes_with_0700_both_levels(tmp_key, tmp_path):
    q, task = _ready_task(tmp_path)
    assert _seal_check(q, task).ok is True


@pytest.mark.parametrize("mode", [0o775, 0o757, 0o1777], ids=["0o775", "0o757", "0o1777"])
def test_gate_seal_key_available_fails_on_bad_parent(tmp_key, tmp_path, mode):
    q, task = _ready_task(tmp_path)
    home = tmp_key.parent.parent
    os.chmod(home, mode)
    try:
        c = _seal_check(q, task)
        assert c.ok is False
        assert "上级目录权限过宽" in c.detail and oct(mode) in c.detail
        assert _mode(home) == mode
    finally:
        os.chmod(home, 0o700)
