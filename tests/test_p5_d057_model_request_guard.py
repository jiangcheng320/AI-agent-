"""D-057 第 1 项（负责人 20:33 授权）：model_client.chat 发请求前后的密钥与异常处理。

* 发请求前：密钥只允许可打印 ASCII（0x21–0x7E，不含空白、控制字符）；不合格报 ModelNotConfigured
  （消息不含密钥），不调用 session.post。
* 发请求时：session.post 抛任何 Exception，except 里只记异常类名并清空 headers/payload/提示词；离开 except 后
  报 ModelConnectionError（raise … from None），``__cause__``/``__context__`` 为 None，报错里没有下层帧。
* KeyboardInterrupt / SystemExit 不拦；requests 家族异常的映射与消息不变。
验证：``traceback.TracebackException(capture_locals=True)`` 逐帧 + 哨兵串，0 泄露。全部 mock，不联网。
"""
from __future__ import annotations

import sys
import traceback
from pathlib import Path

import pytest
import requests

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from ttauto.writer import model_client as mc  # noqa: E402

KEY = "sk-test-d057KEYsentinel0123456789abcd"
PROMPT = "PROMPTsentinel57-提示词原文"
NEEDLES = ("KEYsentinel", "d057KEY", "PROMPTsentinel57", "提示词原文", "测试密钥")
MC_FILE = str(Path(mc.__file__).resolve())


def _spec(key=KEY):
    return mc.ModelSpec(base_url="https://example.invalid/api/v3", model="m", api_key=key,
                        timeout_seconds=1)


class _Spy:
    def __init__(self, exc=None, resp=None):
        self.exc, self.resp, self.calls = exc, resp, 0

    def post(self, *a, **k):  # noqa: ARG002
        self.calls += 1
        if self.exc is not None:
            raise self.exc
        return self.resp


class _Resp:
    status_code = 200

    def __init__(self, data):
        self._d = data
        self.text = repr(data)

    def json(self):
        return self._d


OK = {"model": "m", "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}]}


def _check(exc: BaseException, extra=()):
    te = traceback.TracebackException(type(exc), exc, exc.__traceback__, capture_locals=True)
    own = [f for f in te.stack if str(Path(f.filename).resolve()) == MC_FILE]
    assert [f.name for f in own] == ["chat"], [f"{f.filename}:{f.name}" for f in te.stack]
    assert te.stack[-1].name == "chat"          # 报错里没有下层帧
    for f in te.stack:
        for var, rep in (f.locals or {}).items():
            if f in own:
                for nd in NEEDLES + tuple(extra):
                    assert nd not in rep, f"chat 局部变量 {var} 泄露 {nd!r}"
    chat = own[0].locals
    for var in ("headers", "payload", "system", "user"):
        if var in chat:
            assert chat[var] == "None", (var, chat[var])
    text = "".join(te.format()) + str(exc) + repr(exc.args)
    for nd in NEEDLES + tuple(extra):
        assert nd not in "".join(traceback.TracebackException(
            type(exc), exc, exc.__traceback__).format()) and nd not in str(exc) + repr(exc.args)
    assert exc.__cause__ is None and exc.__context__ is None
    assert "During handling" not in text and "direct cause" not in text


# ---------------- 发请求前：密钥校验 ----------------
BAD_KEYS = {
    "newline": KEY + "\n", "crlf": KEY + "\r\n", "space": "sk-test-d057KEY sentinel", "tab": KEY + "\t",
    "nul": KEY + "\x00", "del": KEY + "\x7f", "esc": "\x1b" + KEY, "nbsp": KEY + "\u00a0",
    "ideographic_space": KEY + "\u3000", "zwsp": KEY + "\u200b", "bom": "\ufeff" + KEY,
    "cjk": "sk-测试密钥d057KEYsentinel", "latin1": "sk-test-d057KEYsentinel-é", "fullwidth": "ｓｋ-d057KEYsentinel",
    "emoji": KEY + "🔑",
}


@pytest.mark.parametrize("name", sorted(BAD_KEYS))
def test_bad_key_rejected_before_request(name):
    spy = _Spy(resp=_Resp(OK))
    client = mc.OpenAIChatClient(_spec(BAD_KEYS[name]), session=spy)
    with pytest.raises(mc.ModelNotConfigured) as ei:
        client.chat("系统 " + PROMPT, "用户 " + PROMPT)
    assert spy.calls == 0
    assert "未发请求" in str(ei.value)
    _check(ei.value, extra=(BAD_KEYS[name].strip(),))


def test_bad_key_with_real_requests_session_no_socket():
    # 测试报告的复现：非 latin-1 密钥 + 真实 requests；现在发请求前即拒绝
    client = mc.OpenAIChatClient(_spec("sk-测试密钥d057KEYsentinel"), session=requests.Session())
    with pytest.raises(mc.ModelNotConfigured) as ei:
        client.chat("系统 " + PROMPT, "用户 " + PROMPT)
    _check(ei.value)


@pytest.mark.parametrize("key", [KEY, "a", "sk-~!@#$%^&*()_+{}|:<>?`-=[];',./\"\\", "0123456789ABCDEF"])
def test_printable_ascii_key_sends(key):
    seen = {}

    class S:
        def post(self, url, headers=None, json=None, timeout=None):  # noqa: A002
            seen["auth"] = headers["Authorization"]
            return _Resp(OK)
    res = mc.OpenAIChatClient(_spec(key), session=S()).chat("s", "u")
    assert res.ok and res.text == "ok" and seen["auth"] == "Bearer " + key


def test_empty_key_behavior_unchanged():
    spy = _Spy(resp=_Resp(OK))
    assert mc.OpenAIChatClient(_spec(""), session=spy).chat("s", "u").ok and spy.calls == 1


def test_key_check_helper():
    assert mc._api_key_printable_ascii("sk-ABC_123")
    assert not mc._api_key_printable_ascii("sk ABC")
    assert not mc._api_key_printable_ascii("sk-é")


# ---------------- 发请求时：非 requests 异常 ----------------
NON_REQ = {
    "unicode_encode": lambda: UnicodeEncodeError("latin-1", "Bearer " + KEY + " 测试密钥", 7, 8,
                                                 "ordinal not in range(256)"),
    "value": lambda: ValueError("bad " + KEY),
    "runtime": lambda: RuntimeError("boom " + PROMPT),
    "type": lambda: TypeError(KEY),
    "key": lambda: KeyError(KEY),
    "attribute": lambda: AttributeError("x " + KEY),
    "os": lambda: OSError(5, "io " + KEY),
    "custom": lambda: type("WeirdErr", (Exception,), {})(KEY, PROMPT),
}


@pytest.mark.parametrize("name", sorted(NON_REQ))
def test_non_requests_exception_mapped_and_clean(name):
    exc = NON_REQ[name]()
    cls = type(exc).__name__
    client = mc.OpenAIChatClient(_spec(), session=_Spy(exc=exc))
    del exc
    with pytest.raises(mc.ModelConnectionError) as ei:
        client.chat("系统 " + PROMPT, "用户 " + PROMPT)
    assert str(ei.value) == f"模型连接失败：{cls}"
    _check(ei.value)


@pytest.mark.parametrize("exc", [KeyboardInterrupt(), SystemExit(3)], ids=["kbi", "sysexit"])
def test_base_exceptions_not_intercepted(exc):
    client = mc.OpenAIChatClient(_spec(), session=_Spy(exc=exc))
    with pytest.raises(type(exc)) as ei:
        client.chat("s", "u")
    assert ei.value is exc


# ---------------- requests 家族：映射与消息不变 ----------------
@pytest.mark.parametrize("exc,etype,msg", [
    (requests.exceptions.ReadTimeout("rt"), mc.ModelTimeout, "模型调用超时（1s）"),
    (requests.exceptions.ConnectTimeout("ct"), mc.ModelTimeout, "模型调用超时（1s）"),
    (requests.exceptions.Timeout("t"), mc.ModelTimeout, "模型调用超时（1s）"),
    (requests.exceptions.ConnectionError("refused"), mc.ModelConnectionError,
     "模型连接失败：ConnectionError: refused"),
    (requests.exceptions.SSLError("ssl"), mc.ModelConnectionError, "模型连接失败：SSLError: ssl"),
    (requests.exceptions.InvalidHeader("Invalid header value 'Bearer " + KEY + "'"),
     mc.ModelConnectionError, None),
    (requests.exceptions.TooManyRedirects("r"), mc.ModelConnectionError,
     "模型连接失败：TooManyRedirects: r"),
], ids=["read_timeout", "connect_timeout", "timeout", "conn", "ssl", "invalid_header", "redirects"])
def test_requests_family_mapping_unchanged(exc, etype, msg):
    client = mc.OpenAIChatClient(_spec(), session=_Spy(exc=exc))
    with pytest.raises(etype) as ei:
        client.chat("系统 " + PROMPT, "用户 " + PROMPT)
    assert type(ei.value) is etype
    if msg is not None:
        assert str(ei.value) == msg
    else:
        assert str(ei.value).startswith("模型连接失败：InvalidHeader: ")
    _check(ei.value)
