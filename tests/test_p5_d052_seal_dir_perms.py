"""D-052 第 5 项（授权 16:57）：seal_key 在 POSIX 上新建目录显式 chmod 0700，不依赖 umask。

一律使用 tmp 路径，不在仓库或默认路径生成真实密钥；不读取任何既有密钥文件。
"""
from __future__ import annotations

import os
import stat
import sys

import pytest

from content_quality import seal_key
from content_quality.seal_key import ENV_KEY_DIR, ENV_KEY_FILE, SealKeyError

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX 权限位语义")


@pytest.fixture
def umask022():
    old = os.umask(0o022)
    try:
        yield
    finally:
        os.umask(old)


@pytest.fixture
def tmp_key(tmp_path, monkeypatch):
    monkeypatch.delenv(ENV_KEY_DIR, raising=False)
    monkeypatch.delenv(ENV_KEY_FILE, raising=False)
    path = tmp_path / "lv1" / "lv2" / "seal" / "seal.key.json"
    monkeypatch.setenv(ENV_KEY_FILE, str(path))
    seal_key.reset_cache()
    yield path
    seal_key.reset_cache()


def _mode(p):
    return stat.S_IMODE(os.stat(p).st_mode)


def test_new_dirs_are_0700_under_umask_022(umask022, tmp_path, tmp_key):
    # 对照：同一 umask 下普通 mkdir 得到 0755，证明测试条件确实不是 077
    probe = tmp_path / "probe"
    probe.mkdir()
    assert _mode(probe) == 0o755
    before_tmp = _mode(tmp_path)

    seal_key.load(force=True)

    assert tmp_key.is_file()
    for d in (tmp_path / "lv1", tmp_path / "lv1" / "lv2", tmp_key.parent):
        assert _mode(d) == 0o700, (d, oct(_mode(d)))
    # 已存在的目录不改
    assert _mode(tmp_path) == before_tmp
    # 密钥文件：os.open(…, 0o600) 后显式 chmod 0600，不依赖 umask
    assert _mode(tmp_key) == 0o600


def test_mkdir_protected_direct_under_umask_022(umask022, tmp_path):
    target = tmp_path / "a" / "b"
    created = seal_key._mkdir_protected(target)
    assert created == [tmp_path / "a", target]
    assert _mode(tmp_path / "a") == 0o700
    assert _mode(target) == 0o700


def test_existing_dir_not_rewritten(umask022, tmp_path):
    existing = tmp_path / "exists"
    existing.mkdir(mode=0o750)
    os.chmod(existing, 0o750)
    assert seal_key._mkdir_protected(existing) == []
    assert _mode(existing) == 0o750


def test_rotate_keeps_dir_and_file_perms(umask022, tmp_path, tmp_key):
    seal_key.load(force=True)
    seal_key.rotate()
    assert _mode(tmp_key.parent) == 0o700
    assert _mode(tmp_key) == 0o600


def test_chmod_failure_is_seal_key_error(umask022, tmp_path, monkeypatch):
    real = os.chmod

    def boom(p, mode, *a, **k):
        if os.path.isdir(p):
            raise PermissionError("denied")
        return real(p, mode, *a, **k)

    monkeypatch.setattr(seal_key.os, "chmod", boom)
    with pytest.raises(SealKeyError):
        seal_key._mkdir_protected(tmp_path / "x")
