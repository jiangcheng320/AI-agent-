"""D-052 第 6 项（授权 16:58）：ark_image_generator 错误码按「HTTP 状态码 + error.code」精确映射。

官方错误码：https://ark.volcengine.com/region:cn-beijing/docs/error-codes
全部 mock HTTP，禁止真实调用。
"""
from __future__ import annotations

import json

import pytest
import requests

from ttauto.media import ai_illustration as ai
from ttauto.media.ai_illustration import (
    AI_ILLUST_AUTH_FAILED,
    AI_ILLUST_BUDGET_EXCEEDED,
    AI_ILLUST_CONTENT_BLOCKED,
    AI_ILLUST_MODEL_NOT_ENABLED,
    AI_ILLUST_RATE_LIMITED,
    AI_ILLUST_TIMEOUT_OR_SERVER_ERROR,
    AI_ILLUST_UNKNOWN_ERROR,
    NEUTRAL_RETRY_PROMPT,
    IllustrationService,
)
from ttauto.media.ark_image_generator import (
    ArkImageGenerator, ImageCallBudget, classify_ark_error, redact_text, reset_default_budget,
)
from ttauto.writer import ARTICLE, ContentDraft

from test_p5_d051_illustration import FakeResp, FakeSession, _ok_payload, _png

FAKE_KEY = "sk-d052-fake-image-key-0123456789"
FAKE_LLM_KEY = "llm-d052-fake-key-9876543210"


@pytest.fixture
def image_env(monkeypatch):
    def reject_network(*args, **kwargs):
        raise AssertionError("offline image fixture attempted network access")
    monkeypatch.setattr("socket.socket.connect", reject_network)
    monkeypatch.setenv("TTAUTO_IMAGE_PAID_CALLS_AUTHORIZED", "1")
    monkeypatch.setenv("TTAUTO_IMAGE_API_KEY", FAKE_KEY)
    monkeypatch.setenv("TTAUTO_LLM_API_KEY", FAKE_LLM_KEY)
    for k in ("TTAUTO_IMAGE_BASE_URL", "TTAUTO_IMAGE_MODEL", "TTAUTO_VISION_MODEL"):
        monkeypatch.delenv(k, raising=False)
    reset_default_budget()
    yield
    reset_default_budget()


class HdrResp(FakeResp):
    def __init__(self, status=200, payload=None, headers=None):
        super().__init__(status, payload)
        self.headers = dict(headers or {})


class RaisingSession:
    def __init__(self, exc):
        self.exc = exc
        self.calls = []

    def post(self, url, headers=None, json=None, timeout=None, allow_redirects=True):  # noqa: A002
        assert allow_redirects is False
        self.calls.append({"url": url})
        raise self.exc


def _err(status, code, message="m", headers=None):
    return HdrResp(status, {"error": {"code": code, "message": message, "type": "BadRequest"}},
                   headers=headers)


def _gen(responses, budget=None):
    session = FakeSession(responses)
    return ArkImageGenerator(session=session, budget=budget or ImageCallBudget()), session


# ---------------- 每类错误各一个用例 ----------------
CASES = [
    # 模型未开通
    ("model_not_open_404", 404, "ModelNotOpen",
     "Your account 2100xxxx has not activated the model doubao-seedream-5-0-flash. "
     "Please activate the model service in the Ark Console. Request ID: 0217aa01",
     AI_ILLUST_MODEL_NOT_ENABLED),
    ("service_not_open_403", 403, "OperationDenied.ServiceNotOpen",
     "Operation is denied because the model service is unavailable, please go to the "
     "Volcano Ark console activation management page to activate the corresponding model service.",
     AI_ILLUST_MODEL_NOT_ENABLED),
    # 内容审核拦截
    ("input_text_sensitive", 400, "InputTextSensitiveContentDetected",
     "The request failed because the input text may contain sensitive information."
     "Request ID: 0217bb02", AI_ILLUST_CONTENT_BLOCKED),
    ("output_image_sensitive", 400, "OutputImageSensitiveContentDetected",
     "The request failed because the output image may contain sensitive information.",
     AI_ILLUST_CONTENT_BLOCKED),
    ("output_image_policy", 400, "OutputImageSensitiveContentDetected.PolicyViolation",
     "may be related to copyright restrictions. Request ID: 0217bb03", AI_ILLUST_CONTENT_BLOCKED),
    ("input_text_risk", 400, "InputTextRiskDetection",
     "violates ContentSecurityDetection.ARKRequest ID:0217bb04;CSDRequestId:x;Label:103",
     AI_ILLUST_CONTENT_BLOCKED),
    # 限流 429
    ("rate_limit_429", 429, "ModelAccountIpmRateLimitExceeded",
     "IPM (Images Per Minute) limit of the model is exceeded.", AI_ILLUST_RATE_LIMITED),
    # 鉴权失败
    ("auth_401", 401, "AuthenticationError",
     "The API key or AK/SK in the request is missing or invalid. Request ID: 0217cc05",
     AI_ILLUST_AUTH_FAILED),
    # 超时或 5xx
    ("timeout_408", 408, "RequestTimeout", "Request to service is timeout",
     AI_ILLUST_TIMEOUT_OR_SERVER_ERROR),
    ("server_500", 500, "InternalServiceError",
     "The service encountered an unexpected internal error. Request ID: 0217dd06",
     AI_ILLUST_TIMEOUT_OR_SERVER_ERROR),
    ("server_503", 503, "NoAvailableService", "No available service Request id: 0217dd07",
     AI_ILLUST_TIMEOUT_OR_SERVER_ERROR),
    # 未知错误：一律 UNKNOWN_ERROR，不兜底成 MODEL_NOT_ENABLED
    ("closed_endpoint_400", 400, "InvalidEndpoint.ClosedEndpoint",
     "The request targeted an endpoint that is currently closed or temporarily unavailable. "
     "Request ID: 0217ee08", AI_ILLUST_UNKNOWN_ERROR),
    ("endpoint_not_found_404", 404, "InvalidEndpointOrModel.NotFound",
     "The model or endpoint doubao-x does not exist or you do not have access to it.",
     AI_ILLUST_UNKNOWN_ERROR),
    ("model_id_access_disabled_404", 404, "InvalidEndpointOrModel.ModelIDAccessDisabled",
     "Accessing the model via Model ID is not allowed for your account.", AI_ILLUST_UNKNOWN_ERROR),
    ("invalid_param_with_old_needles", 400, "InvalidParameter",
     "model not found; does not exist; not activated; not open; 未开通", AI_ILLUST_UNKNOWN_ERROR),
    ("model_not_open_wrong_status", 400, "ModelNotOpen", "x", AI_ILLUST_UNKNOWN_ERROR),
    ("overdue_403", 403, "AccountOverdueError", "overdue", AI_ILLUST_UNKNOWN_ERROR),
    ("ok_status_with_error", 200, "SomethingNew", "x", AI_ILLUST_UNKNOWN_ERROR),
    ("empty_code_400", 400, "", "", AI_ILLUST_UNKNOWN_ERROR),
]


@pytest.mark.parametrize("name,status,code,message,expected", CASES, ids=[c[0] for c in CASES])
def test_each_error_class_mapped_exactly(image_env, name, status, code, message, expected):
    gen, session = _gen([_err(status, code, message)])
    raw = gen.generate("p", context={"bind_id": f"art-{name}"})
    assert raw.ok is False
    assert raw.code == expected, (name, raw.code)
    assert len(session.calls) == 1               # 生成器本身从不重试
    assert raw.api_error["http_status"] == status
    assert raw.api_error["code"] == code
    assert raw.api_error["mapped_code"] == expected
    if expected != AI_ILLUST_MODEL_NOT_ENABLED:
        assert raw.code != AI_ILLUST_MODEL_NOT_ENABLED


def test_classify_table_direct():
    assert classify_ark_error(404, "ModelNotOpen") == (AI_ILLUST_MODEL_NOT_ENABLED, False)
    assert classify_ark_error(400, "InputTextSensitiveContentDetected") == (AI_ILLUST_CONTENT_BLOCKED, True)
    assert classify_ark_error(400, "SensitiveContentDetected.Violence") == (AI_ILLUST_CONTENT_BLOCKED, True)
    assert classify_ark_error(400, "OutputImageRiskDetection") == (AI_ILLUST_CONTENT_BLOCKED, True)
    # 审核类 code 但状态码不是 400 → 未知
    assert classify_ark_error(500, "InputTextSensitiveContentDetected")[0] == AI_ILLUST_TIMEOUT_OR_SERVER_ERROR
    assert classify_ark_error(403, "InputTextSensitiveContentDetected")[0] == AI_ILLUST_UNKNOWN_ERROR
    # 风险识别服务自身故障不算审核拦截
    assert classify_ark_error(400, "ContentSecurityDetectionError")[0] == AI_ILLUST_UNKNOWN_ERROR
    for status in (429,):
        assert classify_ark_error(status, "QuotaExceeded")[0] == AI_ILLUST_RATE_LIMITED
    assert classify_ark_error(0, "")[0] == AI_ILLUST_UNKNOWN_ERROR


def test_timeout_exception_mapped(image_env):
    session = RaisingSession(requests.exceptions.ReadTimeout("read timed out " + FAKE_KEY))
    raw = ArkImageGenerator(session=session, budget=ImageCallBudget()).generate(
        "p", context={"bind_id": "art-to"})
    assert raw.code == AI_ILLUST_TIMEOUT_OR_SERVER_ERROR
    assert len(session.calls) == 1
    assert FAKE_KEY not in repr(raw)


def test_other_exception_is_unknown(image_env):
    session = RaisingSession(requests.exceptions.ConnectionError("conn " + FAKE_KEY))
    raw = ArkImageGenerator(session=session, budget=ImageCallBudget()).generate(
        "p", context={"bind_id": "art-ce"})
    assert raw.code == AI_ILLUST_UNKNOWN_ERROR
    assert FAKE_KEY not in repr(raw)


# ---------------- 脱敏：原始 code / message / request_id 保存，不含密钥 ----------------
def test_api_error_redacted_and_request_id_saved(image_env):
    msg = (f"bad key {FAKE_KEY} Authorization: Bearer {FAKE_KEY} api_key={FAKE_LLM_KEY} "
           "Request ID: 0217ff09abc")
    gen, _ = _gen([_err(401, "AuthenticationError", msg)])
    raw = gen.generate("p", context={"bind_id": "art-red"})
    err = raw.api_error
    assert err["code"] == "AuthenticationError"
    assert err["request_id"] == "0217ff09abc"
    assert "[REDACTED]" in err["message"]
    blob = json.dumps(err, ensure_ascii=False) + raw.reason + repr(raw)
    assert FAKE_KEY not in blob and FAKE_LLM_KEY not in blob
    assert "Bearer sk-" not in blob


def test_request_id_from_header_preferred(image_env):
    gen, _ = _gen([_err(429, "AccountRateLimitExceeded", "Requests are too frequent.",
                        headers={"X-Request-Id": "hdr-req-123456"})])
    raw = gen.generate("p", context={"bind_id": "art-hdr"})
    assert raw.code == AI_ILLUST_RATE_LIMITED
    assert raw.api_error["request_id"] == "hdr-req-123456"


def test_redact_text_truncates_and_masks(monkeypatch):
    monkeypatch.setenv("TTAUTO_IMAGE_API_KEY", FAKE_KEY)
    out = redact_text(FAKE_KEY + " x" * 400)
    assert FAKE_KEY not in out and len(out) <= 301


def test_request_never_logs_key_into_error_summary(image_env):
    gen, session = _gen([_err(500, "InternalServiceError", "x")])
    raw = gen.generate("p", context={"bind_id": "art-k"})
    assert session.calls[0]["headers"]["Authorization"] == "Bearer " + FAKE_KEY   # 仅在请求头
    assert FAKE_KEY not in json.dumps(raw.api_error)


# ---------------- 内容审核拦截：换中性提示词重试 1 次 ----------------
def _svc(responses, budget=None):
    gen, session = _gen(responses, budget=budget)
    return IllustrationService(gen), session


def _draft():
    return ContentDraft(ARTICLE, title="网球总决赛", body="正文。\n\n本文由AI生成。")


def test_neutral_prompt_is_abstract_no_person_logo_text():
    p = NEUTRAL_RETRY_PROMPT
    for must in ("抽象", "不得出现任何人物", "logo", "不得出现任何文字"):
        assert must in p
    for banned in ("网球", "滑雪", "运动员", "球场", "雪道"):
        assert banned not in p
    assert ai.MAX_CONTENT_BLOCK_RETRIES == 1


def test_content_block_then_retry_success_records_attempt(image_env, media_service):
    budget = ImageCallBudget()
    svc, session = _svc([
        _err(400, "OutputImageSensitiveContentDetected",
             f"may contain sensitive information. {FAKE_KEY} Request ID: 0217aa77"),
        FakeResp(200, _ok_payload(_png(color=(1, 2, 3)))),
    ], budget=budget)
    d = _draft()
    out = svc.ensure_for_topic(media_service, {"title": "网球"}, draft=d, task_id="t-cb1")
    assert out.ok is True, out.reason
    assert len(session.calls) == 2
    first, second = session.calls[0]["json"]["prompt"], session.calls[1]["json"]["prompt"]
    assert first != NEUTRAL_RETRY_PROMPT and second == NEUTRAL_RETRY_PROMPT
    assert budget.article_calls == {"t-cb1": 2}
    prov = out.provenance
    assert prov["prompt"] == NEUTRAL_RETRY_PROMPT
    assert prov["retry_neutral_prompt"] is True
    att = prov["api_attempts"]
    assert len(att) == 1 and att[0]["code"] == AI_ILLUST_CONTENT_BLOCKED
    assert att[0]["api_error"]["code"] == "OutputImageSensitiveContentDetected"
    assert att[0]["api_error"]["request_id"] == "0217aa77"
    # 素材记录（registry payload）里同样保存，且不含密钥
    rec = media_service.registry.get(out.asset_id) if hasattr(media_service, "registry") else out.record
    payload = getattr(rec, "payload", {}) or {}
    gs = payload.get("generation_source") or {}
    assert gs.get("api_attempts", [{}])[0].get("api_error", {}).get("request_id") == "0217aa77"
    dump = json.dumps(payload, ensure_ascii=False) + json.dumps(prov, ensure_ascii=False) + repr(d.extra)
    assert FAKE_KEY not in dump and FAKE_LLM_KEY not in dump


def test_content_block_twice_stops_after_two_calls(image_env, media_service):
    svc, session = _svc([
        _err(400, "InputTextSensitiveContentDetected", "Request ID: 0217aa88"),
        _err(400, "OutputImageSensitiveContentDetected", "Request ID: 0217aa89"),
        FakeResp(200, _ok_payload()),
    ])
    out = svc.ensure_for_topic(media_service, {"title": "网球"}, draft=_draft(), task_id="t-cb2")
    assert out.ok is False
    assert out.code == AI_ILLUST_CONTENT_BLOCKED
    assert len(session.calls) == 2                # 整篇最多 2 次
    att = out.provenance["attempts"]
    assert [a["api_error"]["request_id"] for a in att] == ["0217aa88", "0217aa89"]
    assert out.provenance["api_error"]["code"] == "OutputImageSensitiveContentDetected"


@pytest.mark.parametrize("status,code,expected", [
    (404, "ModelNotOpen", AI_ILLUST_MODEL_NOT_ENABLED),
    (429, "AccountRateLimitExceeded", AI_ILLUST_RATE_LIMITED),
    (401, "AuthenticationError", AI_ILLUST_AUTH_FAILED),
    (500, "InternalServiceError", AI_ILLUST_TIMEOUT_OR_SERVER_ERROR),
    (400, "InvalidEndpoint.ClosedEndpoint", AI_ILLUST_UNKNOWN_ERROR),
])
def test_other_errors_never_retry(image_env, media_service, status, code, expected):
    svc, session = _svc([_err(status, code, "Request ID: 0217ab01"), FakeResp(200, _ok_payload())])
    out = svc.ensure_for_topic(media_service, {"title": "网球"}, draft=_draft(), task_id=f"t-{status}")
    assert out.ok is False and out.code == expected
    assert len(session.calls) == 1
    assert out.provenance["api_error"]["request_id"] == "0217ab01"
    assert len(out.provenance["attempts"]) == 1


def test_retry_respects_per_article_budget(image_env, media_service):
    budget = ImageCallBudget()
    budget.consume("t-used")                      # 本篇此前已调用 1 次
    svc, session = _svc([
        _err(400, "InputTextSensitiveContentDetected", "x"),
        FakeResp(200, _ok_payload()),
    ], budget=budget)
    out = svc.ensure_for_topic(media_service, {"title": "网球"}, draft=_draft(), task_id="t-used")
    assert out.ok is False and out.code == AI_ILLUST_BUDGET_EXCEEDED
    assert len(session.calls) == 1
    assert budget.article_calls["t-used"] == 2


def test_retry_respects_batch_budget(image_env, media_service):
    budget = ImageCallBudget()
    for k in ("a", "b", "c"):
        budget.consume(k)                         # 全批已用 3 次，上限 4
    svc, session = _svc([
        _err(400, "OutputImageSensitiveContentDetected", "x"),
        FakeResp(200, _ok_payload()),
    ], budget=budget)
    out = svc.ensure_for_topic(media_service, {"title": "网球"}, draft=_draft(), task_id="t-bat")
    assert out.ok is False and out.code == AI_ILLUST_BUDGET_EXCEEDED
    assert len(session.calls) == 1
    assert budget.batch_calls == 4 and budget.max_per_batch == 4


def test_ski_success_then_tennis_blocked_is_not_model_not_enabled(image_env, media_service):
    """复现运维场景：同模型同 key，滑雪成功、网球被内容审核拦截 → 不得报 MODEL_NOT_ENABLED。"""
    budget = ImageCallBudget()
    svc, session = _svc([
        FakeResp(200, _ok_payload(_png(color=(9, 9, 9)))),
        _err(400, "InputTextSensitiveContentDetected", "Request ID: 0217t1"),
        _err(400, "OutputImageSensitiveContentDetected", "Request ID: 0217t2"),
    ], budget=budget)
    ski = svc.ensure_for_topic(media_service, {"title": "滑雪"}, draft=_draft(), task_id="ski")
    tennis = svc.ensure_for_topic(media_service, {"title": "网球"}, draft=_draft(), task_id="tennis")
    assert ski.ok is True
    assert tennis.ok is False
    assert tennis.code == AI_ILLUST_CONTENT_BLOCKED != AI_ILLUST_MODEL_NOT_ENABLED
    assert budget.batch_calls == 3
