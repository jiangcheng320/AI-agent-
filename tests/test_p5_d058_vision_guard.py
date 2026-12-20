"""D-058 第 1 项（授权 20:56）：ark_vision 对齐 chat 的守门。

- 密钥只允许 0x21–0x7E；不合格不发请求，走现有「未配置」路径 VISION_NO_API_KEY（不新增码）。
- post / 解析出错：只记异常类名，headers、payload、body、响应对象、数据置空；对外仍失败关闭、原错误码、不外抛。
- 正常路径：请求发出后也立即置空。
全部 mock，不得真实联网。帧检查用 sys.setprofile 在 check_image 返回时取局部变量 + 哨兵串。
"""
from __future__ import annotations

import base64
import json
import sys

import pytest
import requests

import ttauto.media.ark_vision as av

KEY = "QAKEYsentinelD058A"
RESP = "QARESPsentinelD058B"
IMG = b"\x89PNG\r\n\x1a\n" + b"QAIMGsentinelD058C" * 4
IMG_B64_PART = base64.b64encode(IMG).decode()[12:40]
ALL_OK = {k: False for k in av.RISK_FIELDS}
ALL_OK[av.TOPIC_FIELD] = True


class Resp:
    def __init__(self, status, payload=None, jexc=None):
        self.status_code = status
        self._p = payload
        self._e = jexc
        self.text = RESP
        self.headers = {}

    def json(self):
        if self._e is not None:
            raise self._e
        return self._p


class Sess:
    def __init__(self, item):
        self.item = item
        self.calls = []

    def post(self, url, headers=None, json=None, timeout=None):  # noqa: A002
        self.calls.append({"url": url, "headers": dict(headers or {})})
        if isinstance(self.item, BaseException):
            raise self.item
        return self.item


def _body(content, **extra):
    d = {"choices": [{"message": {"content": content}}], "id": RESP}
    d.update(extra)
    return d


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    for k in ("TTAUTO_IMAGE_API_KEY", "TTAUTO_LLM_API_KEY", "TTAUTO_IMAGE_BASE_URL",
              "TTAUTO_IMAGE_MODEL", "TTAUTO_VISION_MODEL"):
        monkeypatch.delenv(k, raising=False)
    av.reset_default_vision_budget()
    yield
    av.reset_default_vision_budget()


@pytest.fixture
def img(tmp_path):
    p = tmp_path / "a.png"
    p.write_bytes(IMG)
    return p


def _run(img, item, *, budget=None):
    s = Sess(item)
    b = budget or av.VisionCallBudget()
    chk = av.ArkVisionChecker(session=s, budget=b)
    frames = []

    def prof(frame, event, arg):
        if (event == "return" and frame.f_code.co_name == "check_image"
                and frame.f_code.co_filename.endswith("ark_vision.py")):
            frames.append({k: repr(v) for k, v in frame.f_locals.items()})

    old = sys.getprofile()
    sys.setprofile(prof)
    try:
        v = chk.check_image(img, topic_text="主题")
    finally:
        sys.setprofile(old)
    return v, s, b, chk, frames


def _hits(frames):
    out = {}
    for d in frames:
        for name, val in d.items():
            for tag, s in (("key", KEY), ("resp", RESP), ("img_b64", IMG_B64_PART),
                           ("img_raw", "QAIMGsentinelD058C")):
                if s in val:
                    out.setdefault(name, set()).add(tag)
    return out


# ---------------- 密钥守门 ----------------
BAD_KEYS = {
    "non_latin": "sk-测试" + KEY,
    "newline_inside": KEY + "\nX",
    "crlf_inside": KEY + "\r\nX",
    "space_inside": "sk " + KEY,
    "tab_inside": "sk\t" + KEY,
    "ctrl_01": KEY + "\x01",
    "del_7f": KEY + "\x7f",
    "nbsp_inside": "sk\u00a0" + KEY,
    "zero_width": "sk\u200b" + KEY,
    "latin1_e9": "sk\u00e9" + KEY,
}


@pytest.mark.parametrize("name", sorted(BAD_KEYS))
@pytest.mark.parametrize("var", ["TTAUTO_IMAGE_API_KEY", "TTAUTO_LLM_API_KEY"])
def test_bad_key_no_request_no_api_key_code(img, monkeypatch, name, var):
    monkeypatch.setenv(var, BAD_KEYS[name])
    v, s, b, chk, frames = _run(img, Resp(200, _body(json.dumps(ALL_OK))))
    assert v.ok is False and v.code == av.VISION_NO_API_KEY
    assert v.called is False and v.cached is False and v.fields == {}
    assert "未发请求" in v.reason and "失败关闭" in v.reason
    assert s.calls == [] and b.calls == 0 and chk._cache == {}
    dumped = json.dumps(v.to_dict(), ensure_ascii=False)
    assert KEY not in dumped and BAD_KEYS[name] not in dumped
    assert "key" not in {t for ts in _hits(frames).values() for t in ts}


def test_bad_key_not_cached_second_call_still_rejected(img, monkeypatch):
    monkeypatch.setenv("TTAUTO_IMAGE_API_KEY", KEY + "\n")  # 首尾空白照旧去掉 → 合格
    v, s, *_ = _run(img, Resp(200, _body(json.dumps(ALL_OK))))
    assert v.code == av.VISION_OK and len(s.calls) == 1
    monkeypatch.setenv("TTAUTO_IMAGE_API_KEY", "sk\x1f" + KEY)  # 首尾的 \x1c–\x1f 会被既有 strip 去掉，放中间
    for _ in range(2):
        v, s, b, chk, _f = _run(img, Resp(200, _body(json.dumps(ALL_OK))))
        assert v.code == av.VISION_NO_API_KEY and s.calls == [] and v.cached is False


@pytest.mark.parametrize("key", [KEY, "  " + KEY + "\t", "!~" + KEY])
def test_good_key_unchanged_selection_and_header(img, monkeypatch, key):
    monkeypatch.setenv("TTAUTO_IMAGE_API_KEY", key)
    monkeypatch.setenv("TTAUTO_LLM_API_KEY", "llm-should-not-be-used")
    v, s, *_ = _run(img, Resp(200, _body(json.dumps(ALL_OK))))
    assert v.code == av.VISION_OK and v.called is True
    assert s.calls[0]["headers"]["Authorization"] == "Bearer " + key.strip()


def test_llm_fallback_good_key(img, monkeypatch):
    monkeypatch.setenv("TTAUTO_LLM_API_KEY", KEY)
    v, s, *_ = _run(img, Resp(200, _body(json.dumps(ALL_OK))))
    assert v.code == av.VISION_OK
    assert s.calls[0]["headers"]["Authorization"] == "Bearer " + KEY


def test_bad_key_does_not_consume_budget_of_full_batch(img, monkeypatch):
    monkeypatch.setenv("TTAUTO_IMAGE_API_KEY", "sk-测试")
    b = av.VisionCallBudget(max_calls=1)
    v, s, b, *_ = _run(img, Resp(200, _body(json.dumps(ALL_OK))), budget=b)
    assert v.code == av.VISION_NO_API_KEY and b.calls == 0


# ---------------- 失败关闭 + 置空（对外返回值与 833ef6a 一致） ----------------
POST_FAIL = {
    "timeout": (requests.exceptions.Timeout(RESP), av.VISION_TIMEOUT, "视觉接口超时，失败关闭（不重试）"),
    "read_timeout": (requests.exceptions.ReadTimeout(KEY, RESP), av.VISION_TIMEOUT, "视觉接口超时，失败关闭（不重试）"),
    "conn": (requests.exceptions.ConnectionError(KEY, RESP), av.VISION_API_ERROR, "视觉接口调用失败，失败关闭（不重试）：ConnectionError"),
    "invalid_header": (requests.exceptions.InvalidHeader(KEY), av.VISION_API_ERROR, "视觉接口调用失败，失败关闭（不重试）：InvalidHeader"),
    "req_exc": (requests.exceptions.RequestException(KEY), av.VISION_API_ERROR, "视觉接口调用失败，失败关闭（不重试）：RequestException"),
    "unicode": (UnicodeEncodeError("latin-1", "Bearer " + KEY + "测", 7, 8, "x"), av.VISION_API_ERROR, "视觉接口调用失败，失败关闭（不重试）：UnicodeEncodeError"),
    "type": (TypeError(KEY), av.VISION_API_ERROR, "视觉接口调用失败，失败关闭（不重试）：TypeError"),
    "key": (KeyError(KEY), av.VISION_API_ERROR, "视觉接口调用失败，失败关闭（不重试）：KeyError"),
    "os": (OSError(5, KEY), av.VISION_API_ERROR, "视觉接口调用失败，失败关闭（不重试）：OSError"),
    "custom": (type("Weird", (Exception,), {})(KEY, RESP), av.VISION_API_ERROR, "视觉接口调用失败，失败关闭（不重试）：Weird"),
}


@pytest.mark.parametrize("name", sorted(POST_FAIL))
def test_post_failure_same_verdict_and_locals_clean(img, monkeypatch, name):
    monkeypatch.setenv("TTAUTO_IMAGE_API_KEY", KEY)
    exc, code, reason = POST_FAIL[name]
    v, s, b, chk, frames = _run(img, exc)
    assert (v.ok, v.code, v.reason, v.called, v.cached, v.fields) == (False, code, reason, True, False, {})
    assert len(s.calls) == 1 and b.calls == 1 and len(chk._cache) == 1
    assert _hits(frames) == {}, _hits(frames)


PARSE = "视觉接口响应结构无法解析，失败关闭"
STRUCT = {
    "json_valueerror": (Resp(200, None, ValueError(RESP)), av.VISION_PARSE_FAILED, PARSE),
    "json_typeerror": (Resp(200, None, TypeError(KEY)), av.VISION_PARSE_FAILED, PARSE),
    "data_list": (Resp(200, [RESP]), av.VISION_PARSE_FAILED, PARSE),
    "data_str": (Resp(200, RESP), av.VISION_PARSE_FAILED, PARSE),
    "data_int": (Resp(200, 57), av.VISION_PARSE_FAILED, PARSE),
    "data_null": (Resp(200, None), av.VISION_PARSE_FAILED, PARSE),
    "choices_missing": (Resp(200, {"id": RESP}), av.VISION_PARSE_FAILED, PARSE),
    "choices_str": (Resp(200, {"choices": RESP}), av.VISION_PARSE_FAILED, PARSE),
    "choices_dict": (Resp(200, {"choices": {"0": {"message": {"content": RESP}}}}), av.VISION_PARSE_FAILED, PARSE),
    "choices_empty": (Resp(200, {"choices": [], "id": RESP}), av.VISION_PARSE_FAILED, PARSE),
    "choice0_str": (Resp(200, {"choices": [RESP]}), av.VISION_PARSE_FAILED, PARSE),
    "message_str": (Resp(200, {"choices": [{"message": RESP}]}), av.VISION_PARSE_FAILED, PARSE),
    "message_missing": (Resp(200, {"choices": [{"x": RESP}]}), av.VISION_PARSE_FAILED, PARSE),
    "content_list": (Resp(200, _body([{"text": RESP}])), av.VISION_PARSE_FAILED, "视觉模型返回为空，失败关闭"),
    "content_dict": (Resp(200, _body({"t": RESP})), av.VISION_PARSE_FAILED, "视觉模型返回为空，失败关闭"),
    "content_int": (Resp(200, _body(57)), av.VISION_PARSE_FAILED, "视觉模型返回为空，失败关闭"),
    "content_none": (Resp(200, _body(None)), av.VISION_PARSE_FAILED, "视觉模型返回为空，失败关闭"),
    "content_bad_json": (Resp(200, _body("not json " + RESP)), av.VISION_PARSE_FAILED, "视觉模型返回不是合法 JSON，失败关闭"),
    "content_json_list": (Resp(200, _body(json.dumps([RESP]))), av.VISION_PARSE_FAILED, "视觉模型返回不是 JSON 对象，失败关闭"),
    "http_500": (Resp(500, {"error": RESP}), av.VISION_HTTP_ERROR, "视觉接口返回 HTTP 500，失败关闭（不重试）"),
}


@pytest.mark.parametrize("name", sorted(STRUCT))
def test_structure_invalid_same_verdict_and_locals_clean(img, monkeypatch, name):
    monkeypatch.setenv("TTAUTO_IMAGE_API_KEY", KEY)
    item, code, reason = STRUCT[name]
    v, s, b, chk, frames = _run(img, item)
    assert (v.ok, v.code, v.reason, v.called, v.fields) == (False, code, reason, True, {})
    assert RESP not in json.dumps(v.to_dict(), ensure_ascii=False)
    assert _hits(frames) == {}, _hits(frames)


@pytest.mark.parametrize("over,code", [({}, av.VISION_OK), ({"has_logo": True}, av.VISION_RISK),
                                       ({"matches_topic": False}, av.VISION_OFF_TOPIC)])
def test_normal_path_locals_cleared_after_request(img, monkeypatch, over, code):
    monkeypatch.setenv("TTAUTO_IMAGE_API_KEY", KEY)
    d = dict(ALL_OK)
    d.update(over)
    v, s, b, chk, frames = _run(img, Resp(200, _body(json.dumps(d), model="vm-d058")))
    assert v.code == code and v.called is True and v.model == "vm-d058" and v.fields == d
    assert _hits(frames) == {}, _hits(frames)
    # 请求体本身照旧带图片与密钥（只是发出后不在帧里留存）
    assert s.calls[0]["headers"]["Authorization"] == "Bearer " + KEY


def test_fields_missing_verdict_unchanged(img, monkeypatch):
    monkeypatch.setenv("TTAUTO_IMAGE_API_KEY", KEY)
    v, s, b, chk, frames = _run(img, Resp(200, _body(json.dumps({"matches_topic": True}))))
    assert v.code == av.VISION_FIELDS_MISSING and v.called is True
    assert _hits(frames) == {}
