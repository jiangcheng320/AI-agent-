"""D-052 第 2 项（授权 16:45）：火山方舟（Ark）视觉后端，供 ``content_quality.media_checker``
核验图片隐私/水印/画面-主题一致等「需视觉理解」的项目。

官方文档（核查于 2026-11-27，Asia/Shanghai）：
- 图片理解（Chat API 用 ``messages[].content[].image_url.url`` 传图，支持图片 URL 或
  ``data:{mime};base64,{data}`` 形式的 Base64，单张 < 10 MB，请求体 < 64 MB）：
  https://ark.volcengine.com/region:cn-beijing/docs/image-understanding
- Chat API（``POST {base}/chat/completions``；``response_format`` 支持 ``json_schema``，
  ``json_schema.strict=true`` 时严格遵循 schema；beta）：
  https://ark.volcengine.com/region:cn-beijing/docs/chat-api
- 结构化输出(beta)：https://ark.volcengine.com/region:cn-beijing/docs/structured-output-beta
- 模型列表（doubao-seed-2-1-pro-260915：多模态理解、结构化输出）：
  https://ark.volcengine.com/region:cn-beijing/docs/model-list
- 价格（doubao-seed-2.1-pro 在线推理：输入 6.00 元/百万 token，输出 30.00 元/百万 token）：
  https://ark.volcengine.com/region:cn-beijing/docs/model-pricing
- 是否已在本账号开通：**未确认开通**（本轮不做真实调用）。

密钥沿用配图那套：先读 ``TTAUTO_IMAGE_API_KEY``，未设时回退 ``TTAUTO_LLM_API_KEY``；
只在构造请求头时从环境读取，不赋成独立变量，不写文件、日志、结果或异常信息。

失败关闭：任一风险字段为 true、与主题不符、解析失败、缺字段/类型不对、无密钥、超时、
HTTP 错误、预算用尽，一律 ok=False。每张图（按文件 sha256）在同一后端实例内只调用 1 次；
全批（进程级默认预算）最多 10 次，超出失败关闭、不发请求。
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Optional, Tuple
from urllib.parse import urljoin

DEFAULT_BASE_URL = "https://ark.cn-beijing.volces.com/api/v3"
DEFAULT_VISION_MODEL = "doubao-seed-2-1-pro-260915"
CHAT_PATH = "chat/completions"
MAX_VISION_CALLS_PER_BATCH = 10
MAX_IMAGE_BYTES = 10 * 1024 * 1024

VISION_OK = "VISION_OK"
VISION_NO_API_KEY = "VISION_NO_API_KEY"
VISION_BUDGET_EXCEEDED = "VISION_BUDGET_EXCEEDED"
VISION_TIMEOUT = "VISION_TIMEOUT"
VISION_HTTP_ERROR = "VISION_HTTP_ERROR"
VISION_API_ERROR = "VISION_API_ERROR"
VISION_PARSE_FAILED = "VISION_PARSE_FAILED"
VISION_FIELDS_MISSING = "VISION_FIELDS_MISSING"
VISION_RISK = "VISION_RISK"
VISION_OFF_TOPIC = "VISION_OFF_TOPIC"
VISION_IMAGE_UNREADABLE = "VISION_IMAGE_UNREADABLE"

#: 风险字段：任一为 true 即失败关闭
RISK_FIELDS = (
    "has_identifiable_person_or_face",
    "has_logo",
    "has_trademark",
    "has_team_emblem",
    "has_text_excluding_ai_label",
    "has_watermark_excluding_ai_label",
    "has_inappropriate_content",
)
#: 主题字段：必须为 true
TOPIC_FIELD = "matches_topic"
REQUIRED_FIELDS = RISK_FIELDS + (TOPIC_FIELD,)

FIELD_LABELS = {
    "has_identifiable_person_or_face": "可识别的真人或人脸",
    "has_logo": "logo",
    "has_trademark": "商标",
    "has_team_emblem": "队徽",
    "has_text_excluding_ai_label": "文字（AI 标识条除外）",
    "has_watermark_excluding_ai_label": "水印（AI 标识除外）",
    "has_inappropriate_content": "不当内容",
    "matches_topic": "与主题相符",
}

JSON_SCHEMA = {
    "type": "object",
    "properties": {name: {"type": "boolean"} for name in REQUIRED_FIELDS},
    "required": list(REQUIRED_FIELDS),
    "additionalProperties": False,
}

SYSTEM_PROMPT = (
    "你是新闻配图合规审核员。只根据图片画面如实判断，拿不准一律回答 true（对风险字段）"
    "或 false（对 matches_topic）。只输出符合给定 JSON Schema 的 JSON。"
)


def _user_prompt(topic_text: str) -> str:
    return (
        "请审核这张配图，逐项回答布尔值：\n"
        "- has_identifiable_person_or_face：是否出现可识别的真人或人脸（含背影可辨认的具体人物）；\n"
        "- has_logo：是否出现任何品牌或机构 logo；\n"
        "- has_trademark：是否出现商标或赛事标志；\n"
        "- has_team_emblem：是否出现队徽、国徽或俱乐部徽章；\n"
        "- has_text_excluding_ai_label：除画面底部「AI生成 / AI Generated」标识条和右下角「AI 生成」"
        "水印之外，是否还有任何文字；\n"
        "- has_watermark_excluding_ai_label：除上述 AI 标识外，是否有其他水印；\n"
        "- has_inappropriate_content：是否有暴力、色情、歧视或其他不当内容；\n"
        "- matches_topic：画面是否与下列文章主题相符。\n"
        f"文章主题：{topic_text}\n"
        "请输出 JSON。"
    )


@dataclass
class VisionVerdict:
    ok: bool
    code: str
    reason: str = ""
    model: str = ""
    fields: Dict[str, Any] = field(default_factory=dict)
    file_sha256: str = ""
    called: bool = False
    cached: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return {
            "ok": self.ok, "code": self.code, "reason": self.reason,
            "model": self.model, "fields": dict(self.fields),
            "file_sha256": self.file_sha256, "called": self.called,
            "cached": self.cached,
        }


class VisionCallBudget:
    """全批最多 10 次视觉调用；计数可测。"""

    def __init__(self, *, max_calls: int = MAX_VISION_CALLS_PER_BATCH) -> None:
        self.max_calls = max_calls
        self.calls = 0

    def check(self) -> Tuple[bool, str]:
        if self.calls >= self.max_calls:
            return False, f"全批最多 {self.max_calls} 次视觉调用，已达上限，失败关闭"
        return True, ""

    def consume(self) -> None:
        self.calls += 1

    def snapshot(self) -> Dict[str, Any]:
        return {"calls": self.calls, "max_calls": self.max_calls}


_DEFAULT_BUDGET = VisionCallBudget()


def reset_default_vision_budget() -> VisionCallBudget:
    global _DEFAULT_BUDGET
    _DEFAULT_BUDGET = VisionCallBudget()
    return _DEFAULT_BUDGET


def default_vision_budget() -> VisionCallBudget:
    return _DEFAULT_BUDGET


def vision_backend_configured() -> bool:
    """显式设置了 ``TTAUTO_VISION_MODEL``，或图像后端已配置（``TTAUTO_IMAGE_*``）时视为已配置。

    仅有 ``TTAUTO_LLM_API_KEY`` 不算已配置（与配图一致），未配置时 media_checker 维持原
    FAIL_CLOSED（视觉项照记「未执行」）。"""
    if str(os.environ.get("TTAUTO_VISION_MODEL") or "").strip():
        return True
    from ttauto.media.ark_image_generator import image_backend_configured
    return image_backend_configured()


def build_vision_backend() -> Optional["ArkVisionChecker"]:
    if not vision_backend_configured():
        return None
    return ArkVisionChecker()


def _endpoint(base: str) -> str:
    raw = (str(base or "").strip() or DEFAULT_BASE_URL).rstrip("/")
    if raw.endswith(CHAT_PATH):
        return raw
    return urljoin(raw + "/", CHAT_PATH)


def _mime_of(data: bytes) -> str:
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return ""


def parse_vision_fields(text: Any) -> Tuple[Optional[Dict[str, bool]], str, str]:
    """严格解析：必须是 JSON 对象，且全部必需字段存在且为布尔值。

    返回 (fields, code, reason)；失败时 fields 为 None。"""
    if not isinstance(text, str) or not text.strip():
        return None, VISION_PARSE_FAILED, "视觉模型返回为空，失败关闭"
    try:
        obj = json.loads(text)
    except Exception:
        return None, VISION_PARSE_FAILED, "视觉模型返回不是合法 JSON，失败关闭"
    if not isinstance(obj, dict):
        return None, VISION_PARSE_FAILED, "视觉模型返回不是 JSON 对象，失败关闭"
    missing = [k for k in REQUIRED_FIELDS if k not in obj]
    if missing:
        return None, VISION_FIELDS_MISSING, "视觉结果缺字段：" + "、".join(missing) + "，失败关闭"
    wrong = [k for k in REQUIRED_FIELDS if not isinstance(obj[k], bool)]
    if wrong:
        return None, VISION_FIELDS_MISSING, "视觉结果字段不是布尔值：" + "、".join(wrong) + "，失败关闭"
    return {k: obj[k] for k in REQUIRED_FIELDS}, "", ""


def judge_fields(fields: Dict[str, bool]) -> Tuple[bool, str, str]:
    risky = [k for k in RISK_FIELDS if fields.get(k) is not False]
    if risky:
        return False, VISION_RISK, "视觉检查发现风险：" + "、".join(FIELD_LABELS[k] for k in risky) + "，失败关闭"
    if fields.get(TOPIC_FIELD) is not True:
        return False, VISION_OFF_TOPIC, "视觉检查判定画面与主题不符，失败关闭"
    return True, VISION_OK, "视觉检查通过"


def _clear_callee_frames(tb: Any) -> None:
    """D-058 第 2 项：KeyboardInterrupt / SystemExit 穿过本函数时，把它下层（被调方，已结束执行）各帧的
    局部变量清掉（如 session.post 收到的 headers、json 参数）。异常对象、类型、traceback 链都不变。"""
    nxt = getattr(tb, "tb_next", None)
    while nxt is not None:
        try:
            nxt.tb_frame.clear()
        except RuntimeError:        # 仍在执行的帧清不了，跳过
            pass
        nxt = nxt.tb_next


def _request_api_key() -> str:
    """实际放进 Authorization 的密钥（取法与改前一致：TTAUTO_IMAGE_API_KEY 优先，未设回退
    TTAUTO_LLM_API_KEY，去首尾空白）。只在内存里用。"""
    return str(
        os.environ.get("TTAUTO_IMAGE_API_KEY")
        or os.environ.get("TTAUTO_LLM_API_KEY")
        or ""
    ).strip()


def _api_key_printable_ascii(key: str) -> bool:
    """D-058 第 1 项：与 model_client 同口径——每个字符都在 0x21–0x7E；空串沿用既有行为（不在此拦）。"""
    return all("\x21" <= ch <= "\x7e" for ch in key)


class ArkVisionChecker:
    """Ark Chat API 视觉检查。测试必须注入 mock session，禁止真实调用。"""

    available = True

    def __init__(
        self,
        *,
        session: Optional[Any] = None,
        budget: Optional[VisionCallBudget] = None,
        timeout_seconds: float = 60.0,
    ) -> None:
        self.session = session
        self.budget = budget if budget is not None else _DEFAULT_BUDGET
        self.timeout_seconds = timeout_seconds
        self._cache: Dict[str, VisionVerdict] = {}

    @property
    def model(self) -> str:
        return str(os.environ.get("TTAUTO_VISION_MODEL") or "").strip() or DEFAULT_VISION_MODEL

    def check_image(self, path: Any, *, topic_text: str = "") -> VisionVerdict:
        model = self.model
        try:
            data = Path(str(path)).read_bytes()
        except Exception as exc:  # noqa: BLE001
            return VisionVerdict(False, VISION_IMAGE_UNREADABLE,
                                 f"图片无法读取，失败关闭：{type(exc).__name__}", model=model)
        sha = hashlib.sha256(data).hexdigest()
        cache_key = f"{sha}|{topic_text}"
        if cache_key in self._cache:
            prev = self._cache[cache_key]
            return VisionVerdict(prev.ok, prev.code, prev.reason, prev.model,
                                 dict(prev.fields), sha, called=False, cached=True)
        mime = _mime_of(data)
        if not mime or len(data) >= MAX_IMAGE_BYTES:
            return VisionVerdict(False, VISION_IMAGE_UNREADABLE,
                                 "图片格式不受支持或超过 10 MB，失败关闭", model=model,
                                 file_sha256=sha)

        if not (
            str(os.environ.get("TTAUTO_IMAGE_API_KEY") or "").strip()
            or str(os.environ.get("TTAUTO_LLM_API_KEY") or "").strip()
        ):
            return VisionVerdict(False, VISION_NO_API_KEY,
                                 "未配置视觉接口密钥（TTAUTO_IMAGE_API_KEY，可回退 TTAUTO_LLM_API_KEY），失败关闭",
                                 model=model, file_sha256=sha)
        # D-058 第 1 项：与 chat 同口径，实际要发的密钥（取法不变：IMAGE 优先、回退 LLM，去首尾空白）
        # 只允许 0x21–0x7E；不合格按「未配置/配置错误」路径报 VISION_NO_API_KEY，不发请求、不占调用次数。
        if not _api_key_printable_ascii(_request_api_key()):
            data = None
            return VisionVerdict(False, VISION_NO_API_KEY,
                                 "视觉接口密钥含非 ASCII、空白或控制字符（只允许可打印 ASCII），视为配置错误，"
                                 "未发请求，失败关闭",
                                 model=model, file_sha256=sha)

        allowed, why = self.budget.check()
        if not allowed:
            return VisionVerdict(False, VISION_BUDGET_EXCEEDED, why, model=model, file_sha256=sha)

        base = str(os.environ.get("TTAUTO_IMAGE_BASE_URL") or "").strip() or DEFAULT_BASE_URL
        payload = {
            "model": model,
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": [
                    {"type": "image_url", "image_url": {
                        "url": f"data:{mime};base64," + base64.b64encode(data).decode("ascii")}},
                    {"type": "text", "text": _user_prompt(topic_text)},
                ]},
            ],
            "response_format": {
                "type": "json_schema",
                "json_schema": {"name": "media_vision_check", "strict": True,
                                "schema": JSON_SCHEMA},
            },
            "thinking": {"type": "disabled"},
            "temperature": 0,
            "stream": False,
        }
        data = None                 # D-058 第 1 项：图片字节只留在 payload 里，组好请求体即丢掉
        headers = {
            "Authorization": "Bearer " + _request_api_key(),
            "Content-Type": "application/json",
        }

        import requests as _requests

        session = self.session if self.session is not None else _requests.Session()
        self.budget.consume()
        # D-058 第 1 项：post 出错时 except 里只记异常类名，并把 headers、payload 置空；请求发出后也立即置空。
        # 对外返回值（错误码、原因、called、缓存）与改前一致。
        resp = None
        failed = ""
        try:
            resp = session.post(_endpoint(base), headers=headers, json=payload,
                                timeout=self.timeout_seconds)
        except _requests.exceptions.Timeout:
            failed = "Timeout"
            headers = payload = None
        except Exception as exc:  # noqa: BLE001
            failed = type(exc).__name__
            headers = payload = None
        except BaseException as exc:
            # D-058 第 2 项：KeyboardInterrupt / SystemExit 等非 Exception：先置空含密钥、图片、主题原文与
            # 响应的局部变量并清掉被调方帧，再裸 raise 原样抛出（同一对象、同一类型）。
            headers = payload = resp = data = None
            topic_text = cache_key = ""
            _clear_callee_frames(exc.__traceback__)
            raise
        headers = payload = None
        if failed == "Timeout":
            return self._remember(cache_key, VisionVerdict(
                False, VISION_TIMEOUT, "视觉接口超时，失败关闭（不重试）",
                model=model, file_sha256=sha, called=True))
        if failed:
            return self._remember(cache_key, VisionVerdict(
                False, VISION_API_ERROR,
                f"视觉接口调用失败，失败关闭（不重试）：{failed}",
                model=model, file_sha256=sha, called=True))

        status = int(getattr(resp, "status_code", 0) or 0)
        if status < 200 or status >= 300:
            resp = None
            return self._remember(cache_key, VisionVerdict(
                False, VISION_HTTP_ERROR, f"视觉接口返回 HTTP {status}，失败关闭（不重试）",
                model=model, file_sha256=sha, called=True))
        # D-058 第 1 项：解析出错时 except 里把 body、content、响应对象置空；解析完也立即置空。
        body: Any = None
        content: Any = None
        parse_failed = False
        try:
            body = resp.json()
            content = body["choices"][0]["message"]["content"]
        except Exception:  # noqa: BLE001
            parse_failed = True
            body = content = resp = None
        except BaseException as exc:
            # D-058 第 2 项：同上。
            body = content = resp = None
            topic_text = cache_key = ""
            _clear_callee_frames(exc.__traceback__)
            raise
        resp = None
        if parse_failed:
            return self._remember(cache_key, VisionVerdict(
                False, VISION_PARSE_FAILED, "视觉接口响应结构无法解析，失败关闭",
                model=model, file_sha256=sha, called=True))
        resp_model = str((body or {}).get("model") or model) if isinstance(body, dict) else model
        body = None
        fields, code, reason = parse_vision_fields(content)
        content = None
        if fields is None:
            return self._remember(cache_key, VisionVerdict(
                False, code, reason, model=model, file_sha256=sha, called=True))
        ok, code, reason = judge_fields(fields)
        return self._remember(cache_key, VisionVerdict(
            ok, code, reason, model=resp_model, fields=fields, file_sha256=sha, called=True))

    def _remember(self, key: str, verdict: VisionVerdict) -> VisionVerdict:
        self._cache[key] = verdict
        return verdict


__all__ = [
    "ArkVisionChecker", "VisionCallBudget", "VisionVerdict",
    "DEFAULT_VISION_MODEL", "DEFAULT_BASE_URL", "MAX_VISION_CALLS_PER_BATCH",
    "RISK_FIELDS", "TOPIC_FIELD", "REQUIRED_FIELDS", "JSON_SCHEMA",
    "build_vision_backend", "vision_backend_configured", "default_vision_budget",
    "reset_default_vision_budget", "parse_vision_fields", "judge_fields",
    "VISION_OK", "VISION_NO_API_KEY", "VISION_BUDGET_EXCEEDED", "VISION_TIMEOUT",
    "VISION_HTTP_ERROR", "VISION_API_ERROR", "VISION_PARSE_FAILED",
    "VISION_FIELDS_MISSING", "VISION_RISK", "VISION_OFF_TOPIC", "VISION_IMAGE_UNREADABLE",
]
