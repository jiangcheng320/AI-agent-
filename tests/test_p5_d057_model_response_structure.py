"""D-057 第 2 项（负责人 20:33 授权）：model_client.chat 响应结构校验。

JSON 不是对象、choices 不是非空列表、choices[0]/message 不是对象、message 或 content 缺失、content 不是字符串，
一律按非法响应抛 ModelInvalidResponse（与非法 JSON 同一类，raise … from None），不再出现
AttributeError / KeyError / TypeError；抛出前 data、choices、message、content 与响应对象都已置空。
结构非法的消息只写固定说明，不带响应内容。验证：capture_locals 逐帧 + 哨兵串 0 泄露。全部 mock，不联网。
"""
from __future__ import annotations

import json
import sys
import traceback
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from ttauto.writer import model_client as mc  # noqa: E402

KEY = "sk-test-d057RSPkeySENTINEL0123456789"
R = "RESPsentinel57-响应原文"
PROMPT = "PROMPTsentinel57b"
NEEDLES = ("RESPsentinel57", "响应原文", "d057RSPkey", "PROMPTsentinel57b")
MC_FILE = str(Path(mc.__file__).resolve())


class _Resp:
    status_code = 200

    def __init__(self, data=None, text=None):
        self._d = data
        self.text = text if text is not None else json.dumps(data, ensure_ascii=False)

    def json(self):
        return json.loads(self.text)

    def __repr__(self):
        return f"_Resp({self.text!r})"


class _Sess:
    def __init__(self, resp):
        self.resp = resp

    def post(self, *a, **k):  # noqa: ARG002
        return self.resp


def _client(resp):
    spec = mc.ModelSpec(base_url="https://example.invalid/api/v3", model="m", api_key=KEY,
                        timeout_seconds=1)
    return mc.OpenAIChatClient(spec, session=_Sess(resp))


def _check(exc):
    assert type(exc) is mc.ModelInvalidResponse
    assert exc.__cause__ is None and exc.__context__ is None
    te = traceback.TracebackException(type(exc), exc, exc.__traceback__, capture_locals=True)
    assert te.stack[-1].name == "chat"
    own = [f for f in te.stack if str(Path(f.filename).resolve()) == MC_FILE]
    assert [f.name for f in own] == ["chat"]
    for var, rep in (own[0].locals or {}).items():
        for nd in NEEDLES:
            assert nd not in rep, f"chat 局部变量 {var} 泄露 {nd!r}"
    for var in ("resp", "data", "choices", "message", "content", "headers", "payload", "system", "user"):
        assert own[0].locals.get(var) == "None", (var, own[0].locals.get(var))
    plain = "".join(traceback.TracebackException(type(exc), exc, exc.__traceback__).format())
    for nd in NEEDLES:
        assert nd not in str(exc) and nd not in repr(exc.args) and nd not in plain


BAD = {
    "json_list": ([R], "JSON 顶层不是对象"),
    "json_str": (R, "JSON 顶层不是对象"),
    "json_int": (57, "JSON 顶层不是对象"),
    "json_null": (None, "JSON 顶层不是对象"),
    "json_bool": (True, "JSON 顶层不是对象"),
    "choices_missing": ({"id": R}, "缺少 choices"),
    "choices_null": ({"id": R, "choices": None}, "缺少 choices"),
    "choices_empty": ({"id": R, "choices": []}, "缺少 choices"),
    "choices_dict": ({"choices": {"k": R}}, "choices 不是非空列表"),
    "choices_str": ({"choices": R}, "choices 不是非空列表"),
    "choices_int": ({"choices": 3, "id": R}, "choices 不是非空列表"),
    "choices_empty_dict": ({"choices": {}, "id": R}, "choices 不是非空列表"),
    "choice0_str": ({"choices": [R]}, "choices[0] 不是对象"),
    "choice0_null": ({"choices": [None], "id": R}, "choices[0] 不是对象"),
    "choice0_list": ({"choices": [[R]]}, "choices[0] 不是对象"),
    "message_missing": ({"choices": [{"x": R}]}, "缺少 message.content"),
    "message_null": ({"choices": [{"message": None, "x": R}]}, "缺少 message.content"),
    "message_str": ({"choices": [{"message": R}]}, "message 不是对象"),
    "message_list": ({"choices": [{"message": [R]}]}, "message 不是对象"),
    "content_missing": ({"choices": [{"message": {"role": R}}]}, "缺少 message.content"),
    "content_null": ({"choices": [{"message": {"content": None, "role": R}}]}, "缺少 message.content"),
    "content_int": ({"choices": [{"message": {"content": 7, "role": R}}]}, "content 不是字符串"),
    "content_list": ({"choices": [{"message": {"content": [{"type": "text", "text": R}]}}]},
                     "content 不是字符串"),
    "content_dict": ({"choices": [{"message": {"content": {"t": R}}}]}, "content 不是字符串"),
    "content_bool": ({"choices": [{"message": {"content": False, "role": R}}]}, "content 不是字符串"),
}


@pytest.mark.parametrize("name", sorted(BAD))
def test_bad_structure_is_invalid_response(name):
    data, why = BAD[name]
    with pytest.raises(mc.ModelInvalidResponse) as ei:
        _client(_Resp(data)).chat("系统 " + PROMPT, "用户 " + PROMPT)
    assert why in str(ei.value)
    _check(ei.value)


@pytest.mark.parametrize("name", sorted(BAD))
def test_no_attribute_or_key_error(name):
    data, _ = BAD[name]
    try:
        _client(_Resp(data)).chat("s", "u")
    except mc.ModelInvalidResponse:
        pass
    except (AttributeError, KeyError, TypeError, IndexError) as exc:  # pragma: no cover
        pytest.fail(f"{name} 抛出未包装的 {type(exc).__name__}")


def test_bad_json_same_class_message_unchanged():
    with pytest.raises(mc.ModelInvalidResponse) as ei:
        _client(_Resp(text="{bad json")).chat("s", "u")
    assert str(ei.value) == "模型响应不是合法 JSON：{bad json"
    assert ei.value.__cause__ is None and ei.value.__context__ is None


def test_existing_messages_unchanged():
    with pytest.raises(mc.ModelInvalidResponse, match="^模型响应缺少 choices$"):
        _client(_Resp({"choices": []})).chat("s", "u")
    with pytest.raises(mc.ModelInvalidResponse, match=r"^模型响应缺少 message\.content$"):
        _client(_Resp({"choices": [{"message": {}}]})).chat("s", "u")


@pytest.mark.parametrize("content", ["ok", "", "多行\n内容"])
def test_valid_response_unchanged(content):
    data = {"model": "m2", "choices": [{"message": {"content": content}, "finish_reason": "stop"}],
            "usage": {"t": 1}}
    res = _client(_Resp(data)).chat("s", "u")
    assert res.ok and res.text == content and res.model == "m2" and res.finish_reason == "stop"
    assert res.usage == {"t": 1}
