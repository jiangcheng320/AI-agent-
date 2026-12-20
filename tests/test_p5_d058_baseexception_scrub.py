"""D-058 第 2 项（负责人 20:56 授权）：chat 与 ark_vision 遇到 KeyboardInterrupt / SystemExit。

* except BaseException 里先置空含密钥、提示词/图片/主题与响应原文的局部变量（并清掉已结束的被调方帧），
  再裸 raise：抛出的是同一对象（is）、同一类型，SystemExit.code 不变，traceback 链仍在。
* Exception 子类仍走原有分支：chat 的映射（ModelTimeout / ModelConnectionError）与 ark_vision 的失败关闭不变。
验证：``traceback.TracebackException(capture_locals=True)`` 逐帧 + 哨兵串，产品帧与被调方帧 0 泄露。
全部 mock，不联网（真实 requests.Session 的用例把 HTTPAdapter.send 换成抛异常，不建连接）。
"""
from __future__ import annotations

import base64
import json
import traceback
from pathlib import Path

import pytest
import requests

import ttauto.media.ark_vision as av
from ttauto.writer import model_client as mc

KEY = "sk-test-d058KEYsentinel0123456789abcd"
PROMPT = "PROMPTsentinel58-提示词原文"
TOPIC = "TOPICsentinel58-主题原文"
RESP = "RESPsentinel58-响应原文"
IMG = b"\x89PNG\r\n\x1a\n" + b"IMGsentinel58raw" * 4
IMG_B64 = base64.b64encode(IMG).decode()[12:40]
NEEDLES = ("KEYsentinel", "d058KEY", "PROMPTsentinel58", "提示词原文", "TOPICsentinel58", "主题原文",
           "RESPsentinel58", "响应原文", "IMGsentinel58raw", IMG_B64)
TEST_FILE = str(Path(__file__).resolve())
ALL_OK = {k: False for k in av.RISK_FIELDS}
ALL_OK[av.TOPIC_FIELD] = True


def _frame_hits(exc):
    """除本测试文件里调用方帧（测试函数自身持有哨兵，同 QA 口径不计）之外，逐帧找哨兵。"""
    te = traceback.TracebackException(type(exc), exc, exc.__traceback__, capture_locals=True)
    hits = {}
    for fs in te.stack:
        if str(Path(fs.filename).resolve()) == TEST_FILE and fs.name.startswith("test_"):
            continue
        for name, val in (fs.locals or {}).items():
            for n in NEEDLES:
                if n in val:
                    hits.setdefault(f"{Path(fs.filename).name}:{fs.name}:{name}", set()).add(n)
    return hits, [f"{Path(fs.filename).name}:{fs.name}" for fs in te.stack]


class Spy:
    def __init__(self, item):
        self.item = item
        self.calls = 0

    def post(self, url, headers=None, json=None, timeout=None):  # noqa: A002
        self.calls += 1
        if isinstance(self.item, BaseException):
            raise self.item
        return self.item


class Resp:
    status_code = 200

    def __init__(self, data, exc=None):
        self._d = data
        self._e = exc
        self.text = RESP

    def json(self):
        if self._e is not None:
            raise self._e
        return self._d


def _excs():
    return {"kbi": KeyboardInterrupt(), "sysexit": SystemExit(3), "sysexit_str": SystemExit(RESP)}


# ---------------- chat ----------------
def _client(session):
    spec = mc.ModelSpec(base_url="https://example.invalid/api/v3", model="m", api_key=KEY,
                        timeout_seconds=1)
    return mc.OpenAIChatClient(spec, session=session)


@pytest.mark.parametrize("name", sorted(_excs()))
def test_chat_post_baseexception_same_object_and_frames_clean(name):
    original = _excs()[name]
    spy = Spy(original)
    with pytest.raises(BaseException) as ei:
        _client(spy).chat("system " + PROMPT, "user " + PROMPT)
    assert ei.value is original and type(ei.value) is type(original)
    if isinstance(original, SystemExit):
        assert ei.value.code == original.code
    hits, frames = _frame_hits(ei.value)
    assert hits == {}, hits
    assert "model_client.py:chat" in frames and frames[-1].endswith(":post")   # 链仍在，只是局部变量清空
    assert spy.calls == 1


@pytest.mark.parametrize("name", sorted(_excs()))
def test_chat_json_baseexception_same_object_and_frames_clean(name):
    original = _excs()[name]
    with pytest.raises(BaseException) as ei:
        _client(Spy(Resp({"id": RESP}, original))).chat("system " + PROMPT, "user " + PROMPT)
    assert ei.value is original
    hits, frames = _frame_hits(ei.value)
    assert hits == {}, hits
    assert frames[-1].endswith(":json")


@pytest.mark.parametrize("name", ["kbi", "sysexit"])
def test_chat_real_session_baseexception_requests_frames_clean(monkeypatch, name):
    original = _excs()[name]

    def boom(self, request, **kw):  # noqa: ARG001
        raise original

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", boom)
    with pytest.raises(BaseException) as ei:
        _client(requests.Session()).chat("system " + PROMPT, "user " + PROMPT)
    assert ei.value is original
    hits, frames = _frame_hits(ei.value)
    assert hits == {}, hits
    assert any(f.startswith("sessions.py:") for f in frames)


@pytest.mark.parametrize("exc,cls", [
    (requests.exceptions.Timeout("t"), mc.ModelTimeout),
    (requests.exceptions.ConnectionError(KEY), mc.ModelConnectionError),
    (TypeError(KEY), mc.ModelConnectionError),
    (UnicodeEncodeError("latin-1", KEY + "测", 0, 1, "x"), mc.ModelConnectionError),
])
def test_chat_exception_subclasses_keep_existing_mapping(exc, cls):
    with pytest.raises(mc.ModelError) as ei:
        _client(Spy(exc)).chat("s", "u")
    assert type(ei.value) is cls
    assert ei.value.__cause__ is None and ei.value.__context__ is None
    assert "KEYsentinel" not in str(ei.value)


def test_chat_normal_path_unchanged():
    r = _client(Spy(Resp({"model": "m2", "choices": [{"message": {"content": "好"},
                                                      "finish_reason": "stop"}]}))).chat("s", "u")
    assert (r.ok, r.text, r.model, r.finish_reason) == (True, "好", "m2", "stop")


# ---------------- ark_vision ----------------
@pytest.fixture(autouse=True)
def _env(monkeypatch):
    for k in ("TTAUTO_IMAGE_API_KEY", "TTAUTO_LLM_API_KEY", "TTAUTO_IMAGE_BASE_URL",
              "TTAUTO_IMAGE_MODEL", "TTAUTO_VISION_MODEL"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("TTAUTO_IMAGE_API_KEY", KEY)
    av.reset_default_vision_budget()
    yield
    av.reset_default_vision_budget()


@pytest.fixture
def img(tmp_path):
    p = tmp_path / "a.png"
    p.write_bytes(IMG)
    return p


@pytest.mark.parametrize("name", sorted(_excs()))
@pytest.mark.parametrize("stage", ["post", "json"])
def test_vision_baseexception_same_object_and_frames_clean(img, name, stage):
    original = _excs()[name]
    item = original if stage == "post" else Resp({"id": RESP}, original)
    b = av.VisionCallBudget()
    chk = av.ArkVisionChecker(session=Spy(item), budget=b)
    with pytest.raises(BaseException) as ei:
        chk.check_image(img, topic_text=TOPIC)
    assert ei.value is original and type(ei.value) is type(original)
    hits, frames = _frame_hits(ei.value)
    assert hits == {}, hits
    assert "ark_vision.py:check_image" in frames and frames[-1].endswith(":" + stage)
    # 与改前一致：已占 1 次调用、不进缓存
    assert b.calls == 1 and chk._cache == {}


@pytest.mark.parametrize("name", ["kbi", "sysexit"])
def test_vision_real_session_baseexception_requests_frames_clean(img, monkeypatch, name):
    original = _excs()[name]

    def boom(self, request, **kw):  # noqa: ARG001
        raise original

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", boom)
    chk = av.ArkVisionChecker(session=requests.Session(), budget=av.VisionCallBudget())
    with pytest.raises(BaseException) as ei:
        chk.check_image(img, topic_text=TOPIC)
    assert ei.value is original
    hits, frames = _frame_hits(ei.value)
    assert hits == {}, hits
    assert any(f.startswith("sessions.py:") for f in frames)


@pytest.mark.parametrize("exc,code", [
    (requests.exceptions.Timeout(KEY), av.VISION_TIMEOUT),
    (requests.exceptions.ConnectionError(KEY), av.VISION_API_ERROR),
    (TypeError(KEY), av.VISION_API_ERROR),
    (ValueError(KEY), av.VISION_API_ERROR),
])
def test_vision_exception_subclasses_still_fail_closed(img, exc, code):
    v = av.ArkVisionChecker(session=Spy(exc), budget=av.VisionCallBudget()).check_image(img, topic_text=TOPIC)
    assert v.ok is False and v.code == code and v.called is True


def test_vision_json_exception_still_parse_failed(img):
    v = av.ArkVisionChecker(session=Spy(Resp(None, ValueError(RESP))),
                            budget=av.VisionCallBudget()).check_image(img, topic_text=TOPIC)
    assert v.code == av.VISION_PARSE_FAILED and v.reason == "视觉接口响应结构无法解析，失败关闭"


def test_vision_normal_path_unchanged(img):
    data = {"model": "vm", "choices": [{"message": {"content": json.dumps(ALL_OK)}}]}
    v = av.ArkVisionChecker(session=Spy(Resp(data)), budget=av.VisionCallBudget()).check_image(img, topic_text=TOPIC)
    assert (v.ok, v.code, v.model, v.called) == (True, av.VISION_OK, "vm", True)
