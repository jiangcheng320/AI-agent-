"""火山方舟（Ark）图像生成后端：实现 ``ImageGenerator`` 协议。

调用 ``POST {base}/images/generations``。本模块不发起真实调用以外的网络，
密钥只在构造请求头时从环境变量读取，不写文件、日志、provenance 或异常信息，
也不复制成新变量长期保存。

官方文档（核查于 2026-11-27）：
- 接口与参数：https://ark.volcengine.com/region:cn-beijing/docs/image-generation-api
- Seedream 5.0 flash 教程（含 watermark / size）：https://ark.volcengine.com/region:cn-beijing/docs/seedream-5-0-pro
  及 https://docs.volcengine.com/docs/ark/seedream-5-0-pro
- 价格：https://ark.volcengine.com/region:cn-beijing/docs/model-pricing
  ``doubao-seedream-5-0-flash`` 输出图 0.12 元/张（输入图免费）。
- 错误码（D-052 第 6 项，核查于 2026-11-27，页面更新时间 2026-11-16）：
  https://ark.volcengine.com/region:cn-beijing/docs/error-codes
  按「HTTP 状态码 + error.code」精确映射，见 :func:`classify_ark_error`。

size：图片生成场景方式 2 总像素下限即为 1280x720（921600），宽高比 16:9 合法。
watermark：官方参数，默认 true，true 时在图片右下角添加「AI 生成」水印。
"""
from __future__ import annotations

import base64
import io
import os
import re
from typing import Any, Dict, Optional, Tuple
from urllib.parse import urljoin

from ttauto.media.ai_illustration import (
    AI_ILLUST_AUTH_FAILED,
    AI_ILLUST_BUDGET_EXCEEDED,
    AI_ILLUST_CONTENT_BLOCKED,
    AI_ILLUST_GENERATE_FAILED,
    AI_ILLUST_MODEL_NOT_ENABLED,
    AI_ILLUST_NO_API_KEY,
    AI_ILLUST_OUTPUT_TOO_SMALL,
    AI_ILLUST_RATE_LIMITED,
    AI_ILLUST_TIMEOUT_OR_SERVER_ERROR,
    AI_ILLUST_UNKNOWN_ERROR,
    GenerationRaw,
    IllustrationService,
)

from ttauto.media.image_budget import (
    ImageCallBudget, MAX_CALLS_PER_ARTICLE, MAX_CALLS_PER_BATCH,
    MAX_COST_YUAN, UNIT_COST_YUAN, remote_image_allowed,
)

DEFAULT_BASE_URL = "https://ark.cn-beijing.volces.com/api/v3"
DEFAULT_MODEL = "doubao-seedream-5-0-flash-260915"
DEFAULT_SIZE = "1280x720"
MIN_WIDTH = 640
MIN_HEIGHT = 360
GENERATIONS_PATH = "images/generations"


_DEFAULT_BUDGET = ImageCallBudget()


def reset_default_budget() -> ImageCallBudget:
    global _DEFAULT_BUDGET
    _DEFAULT_BUDGET = ImageCallBudget()
    return _DEFAULT_BUDGET


def default_budget() -> ImageCallBudget:
    return _DEFAULT_BUDGET


def image_backend_configured() -> bool:
    """仅当显式配置了图像后端（密钥/基址/模型）时视为已配置。

    不把仅有 ``TTAUTO_LLM_API_KEY`` 当作已配置，以免普通文案生成路径误注入配图后端。
    生成器被显式调用时，密钥仍可回退到 ``TTAUTO_LLM_API_KEY``。
    """
    return bool(
        str(os.environ.get("TTAUTO_IMAGE_API_KEY") or "").strip()
        or str(os.environ.get("TTAUTO_IMAGE_BASE_URL") or "").strip()
        or str(os.environ.get("TTAUTO_IMAGE_MODEL") or "").strip()
    )


def _authorized_route(base: str, model: str) -> Tuple[bool, str]:
    return remote_image_allowed(os.environ, base=base, model=model,
                                expected_base=DEFAULT_BASE_URL, expected_model=DEFAULT_MODEL)


def build_illustrator() -> Optional[IllustrationService]:
    base = str(os.environ.get("TTAUTO_IMAGE_BASE_URL") or "").strip() or DEFAULT_BASE_URL
    model = str(os.environ.get("TTAUTO_IMAGE_MODEL") or "").strip() or DEFAULT_MODEL
    if not image_backend_configured() or not _authorized_route(base, model)[0]:
        return None
    return IllustrationService(ArkImageGenerator())


def _endpoint(base: str) -> str:
    raw = str(base or "").strip() or DEFAULT_BASE_URL
    raw = raw.rstrip("/")
    if raw.endswith("/" + GENERATIONS_PATH) or raw.endswith(GENERATIONS_PATH):
        return raw
    return urljoin(raw + "/", GENERATIONS_PATH)


# ---- D-052 第 6 项：错误码精确映射 ---------------------------------------------
# 旧实现 ``_model_not_enabled`` 不看 HTTP 状态码，把 code 与 message 拼成一串后做
# 宽松子串匹配（"invalidendpoint"、"does not exist"、"model not found"、"not open" 等），
# 因此 400 InvalidEndpoint.ClosedEndpoint（接入点暂时不可用）、404
# InvalidEndpointOrModel.NotFound / .ModelIDAccessDisabled，以及任何 message 中恰好带
# 这些词的错误都会被归成 MODEL_NOT_ENABLED；反过来 403 OperationDenied.ServiceNotOpen
# 却匹配不上。现在只认官方错误码表中的「状态码 + code」组合，其余一律 UNKNOWN_ERROR。
#: 模型未开通：官方 404 ModelNotOpen、403 OperationDenied.ServiceNotOpen
_MODEL_NOT_OPEN = {(404, "ModelNotOpen"), (403, "OperationDenied.ServiceNotOpen")}
#: 内容审核拦截（官方均为 400 BadRequest）：SensitiveContentDetected[.*]、
#: {Input,Output}{Text,Image}SensitiveContentDetected[.*]、{Input,Output}{Text,Image}RiskDetection
_CONTENT_BLOCK_RE = re.compile(
    r"^(?:SensitiveContentDetected"
    r"|(?:Input|Output)(?:Text|Image)SensitiveContentDetected"
    r")(?:\.[A-Za-z]+)?$"
    r"|^(?:Input|Output)(?:Text|Image)RiskDetection$"
)
_MAX_MESSAGE_CHARS = 300
_KEY_ENV_NAMES = ("TTAUTO_IMAGE_API_KEY", "TTAUTO_LLM_API_KEY")
_SECRET_PATTERNS = (
    re.compile(r"(?i)bearer\s+[^\s,;\"']+"),
    re.compile(r"(?i)(api[_-]?key|authorization|access[_-]?key|secret[_-]?key|token)"
               r"(\s*[:=]\s*)[^\s,;\"']+"),
)
_REQUEST_ID_RE = re.compile(r"(?i)\b(?:ark)?request\s*id\s*[:=]\s*([0-9A-Za-z_\-]{6,128})")


def classify_ark_error(status: int, code: str) -> Tuple[str, bool]:
    """按 Ark 原始 HTTP 状态码与 ``error.code`` 精确归类，返回 (内部错误码, 是否可换中性提示词重试)。

    - 模型未开通：404 ModelNotOpen / 403 OperationDenied.ServiceNotOpen；
    - 内容审核拦截：400 + 敏感内容/风险识别类 code（唯一可重试 1 次的类别）；
    - 限流/配额：429（任意 code）；
    - 鉴权失败：401（AuthenticationError 等）；
    - 超时或服务端错误：408、5xx；
    - 其余（含 200 带 error、其他 4xx、code 与状态码对不上）一律 UNKNOWN_ERROR，不兜底成未开通。
    """
    code = str(code or "").strip()
    if (status, code) in _MODEL_NOT_OPEN:
        return AI_ILLUST_MODEL_NOT_ENABLED, False
    if status == 400 and _CONTENT_BLOCK_RE.match(code):
        return AI_ILLUST_CONTENT_BLOCKED, True
    if status == 429:
        return AI_ILLUST_RATE_LIMITED, False
    if status == 401:
        return AI_ILLUST_AUTH_FAILED, False
    if status == 408 or 500 <= status <= 599:
        return AI_ILLUST_TIMEOUT_OR_SERVER_ERROR, False
    return AI_ILLUST_UNKNOWN_ERROR, False


def redact_text(text: Any) -> str:
    """脱敏并截断。D-053 第 4 项起统一走 :func:`ttauto.media.secret_redact.redact_secrets`：
    环境密钥原文、Bearer、key=… / 带引号 JSON 键值、形似方舟 Key（ark-… / UUID）的串。"""
    from ttauto.media.secret_redact import redact_secrets
    out = redact_secrets(str(text or ""))
    if len(out) > _MAX_MESSAGE_CHARS:
        out = out[:_MAX_MESSAGE_CHARS] + "…"
    return out


def _request_id_of(resp: Any, message: str) -> str:
    headers = getattr(resp, "headers", None) or {}
    try:
        for name in ("X-Request-Id", "x-request-id", "X-Tt-Logid", "x-tt-logid"):
            val = headers.get(name) if hasattr(headers, "get") else None
            if val:
                return redact_text(val)[:128]
    except Exception:  # noqa: BLE001
        pass
    m = _REQUEST_ID_RE.search(message or "")
    return m.group(1) if m else ""


def api_error_summary(status: int, code: str, message: str, request_id: str,
                      mapped: str) -> Dict[str, Any]:
    """素材/结果记录用的脱敏原始错误：http_status、code、message、request_id、mapped_code。"""
    safe_code = re.sub(r"[^0-9A-Za-z._\-]", "", str(code or ""))[:128]
    return {
        "http_status": int(status or 0),
        "code": safe_code,
        "message": redact_text(message),
        "request_id": redact_text(request_id)[:128],
        "mapped_code": mapped,
    }


def _implicit_watermark_of(payload: Any) -> str:
    """只如实记录接口返回是否带水印；字段缺失则记 unknown，不因请求写了 true 而伪造。"""
    if not isinstance(payload, dict):
        return "unknown"
    candidates = [payload]
    data = payload.get("data")
    if isinstance(data, list) and data and isinstance(data[0], dict):
        candidates.append(data[0])
    if isinstance(data, dict):
        candidates.append(data)
    for src in candidates:
        for key in ("watermark", "watermarked", "has_watermark"):
            if key in src:
                val = src[key]
                if val is True or val == "true" or val == 1:
                    return "true"
                if val is False or val == "false" or val == 0:
                    return "false"
                return "unknown"
    return "unknown"


class ArkImageGenerator:
    """火山方舟 ``images/generations`` 后端。测试必须注入 mock session，禁止真实调用。"""

    def __init__(
        self,
        *,
        session: Optional[Any] = None,
        budget: Optional[ImageCallBudget] = None,
        timeout_seconds: float = 60.0,
    ) -> None:
        self.session = session
        self.budget = budget if budget is not None else _DEFAULT_BUDGET
        self.timeout_seconds = timeout_seconds

    def generate(self, prompt: str, *, context: Dict[str, Any]) -> GenerationRaw:
        ctx = context or {}
        article_id = str(
            ctx.get("bind_id") or ctx.get("article_id") or ctx.get("task_id") or ""
        ).strip()
        if not article_id and isinstance(ctx.get("topic"), dict):
            article_id = str(
                ctx["topic"].get("task_id") or ctx["topic"].get("trend_id") or ""
            ).strip()

        if not (
            str(os.environ.get("TTAUTO_IMAGE_API_KEY") or "").strip()
            or str(os.environ.get("TTAUTO_LLM_API_KEY") or "").strip()
        ):
            return GenerationRaw(
                ok=False,
                code=AI_ILLUST_NO_API_KEY,
                reason="未配置图像接口密钥（TTAUTO_IMAGE_API_KEY，可回退 TTAUTO_LLM_API_KEY），失败关闭",
                prompt_used=prompt,
            )

        base = str(os.environ.get("TTAUTO_IMAGE_BASE_URL") or "").strip() or DEFAULT_BASE_URL
        model = str(os.environ.get("TTAUTO_IMAGE_MODEL") or "").strip() or DEFAULT_MODEL
        allowed, why = _authorized_route(base, model)
        if not allowed:
            return GenerationRaw(
                ok=False, code=AI_ILLUST_BUDGET_EXCEEDED,
                reason=why, prompt_used=prompt,
            )
        url = _endpoint(base)
        payload = {
            "model": model,
            "prompt": prompt,
            "size": DEFAULT_SIZE,
            "watermark": True,
            "response_format": "b64_json",
            "output_format": "png",
        }
        # 密钥只在构造 Authorization 时从环境读取，不赋成独立变量保存。
        headers = {
            "Authorization": "Bearer " + str(
                os.environ.get("TTAUTO_IMAGE_API_KEY")
                or os.environ.get("TTAUTO_LLM_API_KEY")
                or ""
            ).strip(),
            "Content-Type": "application/json",
        }

        import requests as _requests

        session = self.session
        if session is None:
            session = _requests.Session()

        allowed, why = self.budget.reserve(article_id)
        if not allowed:
            return GenerationRaw(
                ok=False, code=AI_ILLUST_BUDGET_EXCEEDED,
                reason=why, prompt_used=prompt,
            )
        try:
            resp = session.post(url, headers=headers, json=payload,
                                timeout=self.timeout_seconds, allow_redirects=False)
        except Exception as exc:  # noqa: BLE001
            # 不把请求头或环境值写入原因；超时归「超时或 5xx」，其余异常归未知错误
            is_timeout = isinstance(exc, _requests.exceptions.Timeout) or "timeout" in type(exc).__name__.lower()
            mapped = AI_ILLUST_TIMEOUT_OR_SERVER_ERROR if is_timeout else AI_ILLUST_UNKNOWN_ERROR
            return GenerationRaw(
                ok=False,
                code=mapped,
                reason=f"图像接口调用失败，失败关闭（不重试）：{type(exc).__name__}",
                prompt_used=prompt,
                model=model,
                api_error=api_error_summary(0, type(exc).__name__, "", "", mapped),
            )

        status = int(getattr(resp, "status_code", 0) or 0)
        try:
            data = resp.json() if hasattr(resp, "json") else {}
        except Exception:
            data = {}
        if not isinstance(data, dict):
            data = {}

        if status >= 400 or (isinstance(data.get("error"), dict)):
            err = data.get("error") if isinstance(data.get("error"), dict) else {}
            # 只取官方 error.code 做映射（不再拿 type / message 兜底匹配）
            err_code = str(err.get("code") or "")
            err_msg = str(err.get("message") or "")
            mapped, retryable = classify_ark_error(status, err_code)
            summary = api_error_summary(status, err_code, err_msg,
                                        _request_id_of(resp, err_msg), mapped)
            reasons = {
                AI_ILLUST_MODEL_NOT_ENABLED: "图像模型未开通，失败关闭（不重试）",
                AI_ILLUST_CONTENT_BLOCKED: "图像接口内容审核拦截，失败关闭（仅允许换中性提示词重试 1 次）",
                AI_ILLUST_RATE_LIMITED: "图像接口限流/配额超限（429），失败关闭（不重试）",
                AI_ILLUST_AUTH_FAILED: "图像接口鉴权失败（401），失败关闭（不重试）",
                AI_ILLUST_TIMEOUT_OR_SERVER_ERROR: "图像接口超时或服务端错误，失败关闭（不重试）",
            }
            return GenerationRaw(
                ok=False,
                code=mapped,
                reason=(reasons.get(mapped) or "图像接口返回未知错误，失败关闭（不重试）")
                + f"；HTTP {status} {summary['code'] or '-'}",
                prompt_used=prompt,
                model=model,
                implicit_watermark="unknown",
                api_error=summary,
            )

        items = data.get("data")
        item = items[0] if isinstance(items, list) and items and isinstance(items[0], dict) else {}
        b64 = str(item.get("b64_json") or item.get("b64") or data.get("b64_json") or "")
        if not b64:
            return GenerationRaw(
                ok=False,
                code=AI_ILLUST_GENERATE_FAILED,
                reason="图像接口未返回 b64_json 图像数据，失败关闭（不跟随后续 URL）",
                prompt_used=prompt,
                model=str(data.get("model") or model),
                implicit_watermark=_implicit_watermark_of(data),
            )
        try:
            raw = base64.b64decode(b64)
        except Exception:
            return GenerationRaw(
                ok=False,
                code=AI_ILLUST_GENERATE_FAILED,
                reason="图像接口返回的 b64_json 无法解码，失败关闭",
                prompt_used=prompt,
                model=str(data.get("model") or model),
                implicit_watermark=_implicit_watermark_of(data),
            )
        if not raw:
            return GenerationRaw(
                ok=False,
                code=AI_ILLUST_GENERATE_FAILED,
                reason="图像接口返回空图像，失败关闭",
                prompt_used=prompt,
                model=str(data.get("model") or model),
                implicit_watermark=_implicit_watermark_of(data),
            )

        width, height = 0, 0
        try:
            from PIL import Image
            img = Image.open(io.BytesIO(raw))
            width, height = img.size
        except Exception:
            return GenerationRaw(
                ok=False,
                code=AI_ILLUST_GENERATE_FAILED,
                reason="图像接口返回的数据无法作为图片打开，失败关闭",
                prompt_used=prompt,
                model=str(data.get("model") or model),
                implicit_watermark=_implicit_watermark_of(data),
            )
        if width < MIN_WIDTH or height < MIN_HEIGHT:
            return GenerationRaw(
                ok=False,
                code=AI_ILLUST_OUTPUT_TOO_SMALL,
                reason=f"图像输出尺寸 {width}x{height} 小于 {MIN_WIDTH}x{MIN_HEIGHT}，失败关闭",
                prompt_used=prompt,
                model=str(data.get("model") or model),
                implicit_watermark=_implicit_watermark_of(data),
                width=width,
                height=height,
            )
        return GenerationRaw(
            ok=True,
            data=raw,
            model=str(data.get("model") or item.get("model") or model),
            mime="image/png",
            prompt_used=prompt,
            implicit_watermark=_implicit_watermark_of(data),
            width=width,
            height=height,
        )


__all__ = [
    "DEFAULT_BASE_URL",
    "DEFAULT_MODEL",
    "DEFAULT_SIZE",
    "ImageCallBudget",
    "ArkImageGenerator",
    "api_error_summary",
    "classify_ark_error",
    "redact_text",
    "MIN_HEIGHT",
    "MIN_WIDTH",
    "UNIT_COST_YUAN",
    "build_illustrator",
    "default_budget",
    "image_backend_configured",
    "reset_default_budget",
]
