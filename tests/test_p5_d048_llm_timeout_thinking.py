"""D-048 第 3 项：LLM 超时默认可配置为 300 秒；思考模式可选，缺省不传。"""
from __future__ import annotations

import json

import pytest
import requests

from ttauto.config import ConfigError, load_config
from ttauto.config.loader import LLMSection
from ttauto.writer.model_client import (
    ModelSpec,
    OpenAIChatClient,
    resolve_model_spec,
)


class _Resp:
    def __init__(self, status=200, payload=None):
        self.status_code = status
        self._payload = payload or {}
        self.text = json.dumps(self._payload)

    def json(self):
        return self._payload


class _Session:
    def __init__(self):
        self.last_json = None
        self.last_timeout = None

    def post(self, url, headers=None, json=None, timeout=None):  # noqa: A002
        self.last_json = json
        self.last_timeout = timeout
        return _Resp(200, {"model": "m", "choices": [
            {"message": {"content": '{"ok":true}'}, "finish_reason": "stop"}]})


def _yaml(tmp_path, llm_extra=""):
    p = tmp_path / "cfg.yaml"
    p.write_text(
        f"""
app:
  mode: dry_run
llm:
  enabled: true
  provider: openai_compatible
  allow_local_model_config: false
  {llm_extra}
database:
  path: "{(tmp_path / 't.db').as_posix()}"
""",
        encoding="utf-8",
    )
    return p


def test_code_default_timeout_is_300_when_key_absent(tmp_path, monkeypatch):
    """配置未写 timeout_seconds 时，代码缺省为 300（本项目 config.yaml 的 llm.timeout_seconds 已授权改为 300）。"""
    assert LLMSection().timeout_seconds == 300
    path = _yaml(tmp_path)  # 不写 timeout_seconds
    cfg = load_config(path, use_env=False)
    assert cfg.llm.timeout_seconds == 300
    monkeypatch.setenv("TTAUTO_LLM_BASE_URL", "https://api.example.com/v1")
    monkeypatch.setenv("TTAUTO_LLM_MODEL", "my-model")
    monkeypatch.setenv("TTAUTO_LLM_API_KEY", "sk-test-key")
    spec = resolve_model_spec(cfg)
    assert spec.timeout_seconds == 300


def test_project_config_yaml_timeout_seconds_is_300():
    from pathlib import Path
    cfg = load_config(Path(__file__).resolve().parents[1] / "config.yaml", use_env=False)
    assert cfg.llm.timeout_seconds == 300
    assert cfg.llm.thinking_type == ""


def test_timeout_is_configurable_and_used_by_client(tmp_path, monkeypatch):
    path = _yaml(tmp_path, "timeout_seconds: 45")
    cfg = load_config(path, use_env=False)
    assert cfg.llm.timeout_seconds == 45
    monkeypatch.setenv("TTAUTO_LLM_BASE_URL", "https://api.example.com/v1")
    monkeypatch.setenv("TTAUTO_LLM_MODEL", "my-model")
    monkeypatch.setenv("TTAUTO_LLM_API_KEY", "sk-test-key")
    spec = resolve_model_spec(cfg)
    session = _Session()
    OpenAIChatClient(spec, session=session).chat("s", "u")
    assert session.last_timeout == 45


@pytest.mark.parametrize("value,expected_field", [
    ("", None),
    (None, None),
    ("enabled", {"type": "enabled"}),
    ("disabled", {"type": "disabled"}),
    ("auto", {"type": "auto"}),
    ("ENABLED", {"type": "enabled"}),
])
def test_thinking_payload_shape(tmp_path, monkeypatch, value, expected_field):
    extra = "" if value is None else f'thinking_type: "{value}"'
    path = _yaml(tmp_path, extra)
    cfg = load_config(path, use_env=False)
    monkeypatch.setenv("TTAUTO_LLM_BASE_URL", "https://api.example.com/v1")
    monkeypatch.setenv("TTAUTO_LLM_MODEL", "my-model")
    monkeypatch.setenv("TTAUTO_LLM_API_KEY", "sk-test-key")
    spec = resolve_model_spec(cfg)
    session = _Session()
    OpenAIChatClient(spec, session=session).chat("s", "u")
    if expected_field is None:
        assert "thinking" not in session.last_json
    else:
        assert session.last_json["thinking"] == expected_field


def test_default_model_spec_omits_thinking():
    session = _Session()
    spec = ModelSpec(base_url="https://api.x.com", model="m", api_key="k")
    assert spec.thinking_type == ""
    OpenAIChatClient(spec, session=session).chat("s", "u")
    assert "thinking" not in session.last_json
    assert session.last_timeout == 300


def test_invalid_thinking_type_fails_closed(tmp_path):
    path = _yaml(tmp_path, 'thinking_type: "maybe"')
    with pytest.raises(ConfigError, match="thinking_type"):
        load_config(path, use_env=False)
