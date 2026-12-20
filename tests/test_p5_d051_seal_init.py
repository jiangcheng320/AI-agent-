"""D-051 封签密钥初始化 CLI：一律使用 tmp 路径，不在仓库或默认路径生成真实密钥。"""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from content_quality.seal_key import (
    ENV_KEY_FILE,
    default_key_dir,
    key_file,
    reset_cache,
)
from ttauto import cli


def test_seal_init_creates_then_does_not_overwrite(tmp_path, monkeypatch, capsys):
    key_path = tmp_path / "seal.key.json"
    default_dir = default_key_dir()
    default_file = default_dir / "seal.key.json"
    default_existed = default_file.exists()
    monkeypatch.setenv(ENV_KEY_FILE, str(key_path))
    reset_cache()

    rc1 = cli.cmd_seal_init(SimpleNamespace(key_file=None, config=None))
    out1 = capsys.readouterr().out
    assert rc1 == cli.EXIT_OK
    assert key_path.is_file()
    assert "kid=" in out1
    assert "path=" in out1
    assert "created=true" in out1
    # 不得输出密钥材料
    text = key_path.read_text(encoding="utf-8")
    # 文件里会有包装后的材料，但 CLI 输出不得出现 raw:/dpapi: 或长 base64
    assert "raw:" not in out1 and "dpapi:" not in out1
    kid_line = next(l for l in out1.splitlines() if l.startswith("kid="))
    kid = kid_line.split("=", 1)[1].strip()
    assert len(kid) == 8
    first_bytes = key_path.read_bytes()

    reset_cache()
    rc2 = cli.cmd_seal_init(SimpleNamespace(key_file=None, config=None))
    out2 = capsys.readouterr().out
    assert rc2 == cli.EXIT_OK
    assert "already_exists=true" in out2
    assert "未覆盖" in out2
    assert f"kid={kid}" in out2
    assert key_path.read_bytes() == first_bytes

    # 不得在默认路径或仓库内生成
    assert default_file.exists() is default_existed
    repo = Path(__file__).resolve().parents[1]
    assert not any(repo.glob("seal*.json"))
    # 清理本测试密钥（仅 tmp）
    reset_cache()


def test_seal_init_key_file_argument_uses_tmp(tmp_path, monkeypatch, capsys):
    key_path = tmp_path / "custom-seal.json"
    monkeypatch.delenv(ENV_KEY_FILE, raising=False)
    reset_cache()
    rc = cli.cmd_seal_init(SimpleNamespace(key_file=str(key_path), config=None))
    out = capsys.readouterr().out
    assert rc == cli.EXIT_OK
    assert key_path.is_file()
    assert str(key_path.resolve()) in out or str(key_path) in out
    assert "kid=" in out
    reset_cache()


def test_parser_has_seal_init():
    p = cli.build_parser()
    assert "seal-init" in p._subparsers._group_actions[0].choices


def test_seal_init_key_file_does_not_leak_env(tmp_path, monkeypatch, capsys):
    key_path = tmp_path / "seal-noleak.json"
    monkeypatch.delenv(ENV_KEY_FILE, raising=False)
    reset_cache()
    assert ENV_KEY_FILE not in __import__("os").environ
    rc = cli.cmd_seal_init(SimpleNamespace(key_file=str(key_path), config=None))
    capsys.readouterr()
    assert rc == cli.EXIT_OK
    assert ENV_KEY_FILE not in __import__("os").environ
    reset_cache()
