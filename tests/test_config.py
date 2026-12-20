"""配置加载与校验测试。"""
from __future__ import annotations

import pytest

from ttauto.config import ConfigError, load_config


def test_load_valid_config(make_config):
    path = make_config()
    cfg = load_config(path, use_env=False)
    assert cfg.app.mode == "dry_run"
    assert cfg.is_dry_run is True
    assert cfg.collector.timeout_seconds == 5
    assert cfg.limits.daily_target == 5
    assert cfg.target_total() == 5
    assert cfg.source_file == path


def test_explicit_missing_config_raises(tmp_path):
    with pytest.raises(ConfigError):
        load_config(tmp_path / "not-exists.yaml", use_env=False)


def test_project_config_loads_with_defaults():
    """不传路径时读取项目根 config.yaml，且默认必须是 dry_run。"""
    cfg = load_config(use_env=False)
    assert cfg.app.mode == "dry_run"
    assert cfg.is_dry_run is True
    assert len(cfg.enabled_sources) >= 1
    assert cfg.limits.daily_target == 15


def test_project_prompt_version_matches_code():
    """回归：提示词改了但没改 config.yaml 的 llm.prompt_version。

    任务记录里的 prompt_version 来自配置，不是模块常量。两者不一致时，
    落库的版本号会与真实提示词不符，事后无法判断某条文案是哪版提示词产出的。
    """
    from ttauto.writer.service import PROMPT_VERSION

    cfg = load_config(use_env=False)
    assert cfg.llm.prompt_version == PROMPT_VERSION


def test_invalid_mode_rejected(make_config):
    path = make_config(mode="whatever")
    with pytest.raises(ConfigError):
        load_config(path, use_env=False)


def test_invalid_journal_mode_rejected(make_config):
    path = make_config(
        raw_text="""
app:
  mode: dry_run
database:
  journal_mode: NOPE
"""
    )
    with pytest.raises(ConfigError):
        load_config(path, use_env=False)


def test_bad_yaml_rejected(make_config):
    path = make_config(raw_text="app: [unclosed\n  mode: dry_run\n")
    with pytest.raises(ConfigError):
        load_config(path, use_env=False)


def test_negative_retries_rejected(make_config):
    path = make_config(
        raw_text="""
app:
  mode: dry_run
collector:
  max_retries: -1
"""
    )
    with pytest.raises(ConfigError):
        load_config(path, use_env=False)


def test_source_config_requires_fields(make_config):
    path = make_config(
        raw_text="""
app:
  mode: dry_run
collector:
  sources:
    - name: broken
      url: "https://example.com/api"
"""
    )
    with pytest.raises(ConfigError):
        load_config(path, use_env=False)


def test_duplicate_source_names_rejected(make_config):
    path = make_config(
        raw_text="""
app:
  mode: dry_run
collector:
  sources:
    - name: dup
      adapter: douyin_billboard
      url: "https://example.com/a"
    - name: dup
      adapter: douyin_web_hot
      url: "https://example.com/b"
"""
    )
    with pytest.raises(ConfigError):
        load_config(path, use_env=False)


def test_publish_mode_flag(make_config):
    cfg = load_config(make_config(mode="publish"), use_env=False)
    assert cfg.app.mode == "publish"
    assert cfg.is_dry_run is False


def test_env_override_mode(make_config, monkeypatch):
    path = make_config(mode="dry_run")
    monkeypatch.setenv("TTAUTO_MODE", "publish")
    cfg = load_config(path, use_env=False)
    assert cfg.app.mode == "publish"


def test_db_path_is_absolute(make_config):
    cfg = load_config(make_config(), use_env=False)
    assert cfg.db_path.is_absolute()
    assert cfg.db_path.name == "tasks.db"


def test_source_enabled_filter(make_config):
    cfg = load_config(make_config(sources=[
        {"name": "a", "adapter": "douyin_billboard", "url": "https://example.com/a", "enabled": True},
        {"name": "b", "adapter": "douyin_web_hot", "url": "https://example.com/b", "enabled": False},
    ]), use_env=False)
    assert [s.name for s in cfg.enabled_sources] == ["a"]


def test_no_credentials_in_config_file():
    """config.yaml 只允许出现「环境变量名」，不得写入任何凭证值。

    阶段 3 引入 llm 配置后，`api_key_env`（环境变量名）与 `max_tokens`
    （数值参数）都会命中 "api_key"/"token" 子串，因此这里把校验从
    「简单子串黑名单」升级为「不得持有凭证字段 / 不得出现密钥值形态」。
    """
    import re

    from ttauto.paths import CONFIG_FILE

    text = CONFIG_FILE.read_text(encoding="utf-8")

    # 1) 绝不出现密钥值的形态
    assert "sk-" not in text, "config.yaml 中不应出现 sk- 形式的密钥"
    assert not re.search(r"(?i)bearer\s+[A-Za-z0-9._\-]{8,}", text), "不应出现 Bearer Token"

    # 2) 任何键都不得是凭证本体（只允许 api_key_env 这类间接引用）
    banned_keys = {
        "password", "passwd", "cookie", "secret", "apikey", "api_key",
        "token", "access_token", "refresh_token", "client_secret",
    }
    for m in re.finditer(r"(?m)^\s*([A-Za-z_][A-Za-z0-9_]*)\s*[:=]", text):
        key = m.group(1).lower()
        assert key not in banned_keys, f"config.yaml 不应直接持有凭证字段 {key!r}"

    # 3) 模型密钥必须以环境变量名的方式间接引用
    assert "api_key_env" in text
