"""HTTP 层测试：超时、重试、退避、HTTP 错误、JSON 解析失败。

对应要求 E 与 H。
"""
from __future__ import annotations

import json

import pytest
import requests

from ttauto.collector import HttpClient, SourceFetchError, SourceParseError


def _client(session, *, retries=2, sleep=None):
    return HttpClient(
        timeout_seconds=1,
        max_retries=retries,
        backoff_base_seconds=1.0,
        session=session,
        sleeper=sleep or (lambda s: None),
    )


def test_success_first_attempt(fake_session_cls, fake_response_cls):
    body = json.dumps({"ok": 1}).encode()
    session = fake_session_cls([fake_response_cls(status_code=200, content=body)])
    client = _client(session)
    res = client.get("https://example.test/api")
    assert res.status == 200
    assert res.json() == {"ok": 1}
    assert session.calls == 1


def test_retry_then_success_with_backoff(fake_session_cls, fake_response_cls, sleep_recorder):
    body = b'{"ok": true}'
    session = fake_session_cls([
        requests.exceptions.ConnectionError("boom"),
        requests.exceptions.Timeout("slow"),
        fake_response_cls(status_code=200, content=body),
    ])
    client = _client(session, retries=2, sleep=sleep_recorder)
    res = client.get("https://example.test/api")
    assert res.status == 200
    assert session.calls == 3
    assert sleep_recorder.calls == [1.0, 2.0]  # 指数退避


def test_timeout_exhausted_raises_and_attempts_counted(fake_session_cls):
    session = fake_session_cls([requests.exceptions.Timeout("slow")])
    client = _client(session, retries=2)
    with pytest.raises(SourceFetchError) as exc:
        client.get("https://example.test/api")
    assert "超时" in str(exc.value)
    assert session.calls == 3          # 1 次首试 + 2 次重试
    assert client.last_attempts == 3


def test_5xx_is_retried_then_fails(fake_session_cls, fake_response_cls):
    session = fake_session_cls([fake_response_cls(status_code=503, content=b"err")])
    client = _client(session, retries=2)
    with pytest.raises(SourceFetchError) as exc:
        client.get("https://example.test/api")
    assert "503" in str(exc.value)
    assert session.calls == 3


def test_404_not_retried(fake_session_cls, fake_response_cls):
    session = fake_session_cls([fake_response_cls(status_code=404, content=b"nope")])
    client = _client(session, retries=3)
    with pytest.raises(SourceFetchError) as exc:
        client.get("https://example.test/api")
    assert "404" in str(exc.value)
    assert session.calls == 1          # 非临时错误不重试


def test_429_is_retried(fake_session_cls, fake_response_cls):
    session = fake_session_cls([fake_response_cls(status_code=429, content=b"slow down")])
    client = _client(session, retries=1)
    with pytest.raises(SourceFetchError):
        client.get("https://example.test/api")
    assert session.calls == 2


def test_invalid_json_raises_parse_error(fake_session_cls, fake_response_cls):
    session = fake_session_cls([fake_response_cls(status_code=200, content="<html>错误页</html>".encode())])
    client = _client(session)
    res = client.get("https://example.test/api")
    with pytest.raises(SourceParseError):
        res.json()


def test_non_2xx_never_returns_result(fake_session_cls, fake_response_cls):
    """H：网络失败绝不伪装成成功。"""
    session = fake_session_cls([fake_response_cls(status_code=500, content=b"")])
    client = _client(session, retries=0)
    with pytest.raises(SourceFetchError):
        client.get("https://example.test/api")
