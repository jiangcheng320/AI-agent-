"""AI 模型适配器。

设计要点（对应阶段 3 的安全与"不得伪造"要求）：

1. **密钥永不落盘**。配置里只存环境变量名；密钥在运行时从
   ① 环境变量 或 ② 本机模型配置文件（默认为 WorkBuddy 自己的
   ``~/.workbuddy/models.json``）读取，仅存在于内存。
2. **日志脱敏**。任何异常信息在写入日志/报告前都先过 :func:`redact`，
   屏蔽 ``sk-`` 开头的密钥、``Bearer xxx`` 与 Cookie。
3. **失败显式**。超时 / 连接失败 / 非 2xx / 结构非法 一律抛异常，
   绝不返回空字符串冒充成功。
4. **可替换**。统一走 :class:`BaseModelClient`，测试注入
   :class:`MockModelClient`，不依赖外网。
"""
from __future__ import annotations

import json
import logging
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

import requests

logger = logging.getLogger("ttauto.writer.model")

# ----------------------------------------------------------------- 脱敏
_SECRET_PATTERNS = (
    re.compile(r"(sk-[A-Za-z0-9_\-]{6,})"),
    re.compile(r"(?i)(bearer\s+)([A-Za-z0-9._\-]{6,})"),
    re.compile(r"(?i)((?:api[_-]?key|token|secret|cookie)\s*[=:]\s*)([^\s,;\"']{6,})"),
)


def redact(text: Any) -> str:
    """把文本里的密钥 / Token / Cookie 替换为 ``<redacted>``。"""
    out = str(text)
    for pat in _SECRET_PATTERNS:
        if pat.groups >= 2:
            out = pat.sub(lambda m: m.group(1) + "<redacted>", out)
        else:
            out = pat.sub("<redacted>", out)
    # D-053 第 4 项：再补带引号 JSON 键值、Bearer 引号形式、形似方舟 Key（ark-… / UUID）与环境密钥原文
    from ttauto.media.secret_redact import redact_secrets
    return redact_secrets(out)


def mask_for_log(value: str, *, keep: int = 0) -> str:
    """给日志用的摘要：只暴露长度，不暴露内容。"""
    if not value:
        return "<empty>"
    return f"<redacted len={len(value)}>"


# ----------------------------------------------------------------- 异常
class ModelError(Exception):
    """模型层错误基类。"""


class ModelNotConfigured(ModelError):
    """未配置可用的模型端点或密钥。"""


class ModelBudgetBlocked(ModelError):
    """Durable budget admission was denied; not a retryable network failure."""


class ModelTimeout(ModelError):
    """模型调用超时。"""


class ModelConnectionError(ModelError):
    """网络层失败。"""


class ModelHTTPError(ModelError):
    """非 2xx 响应。"""


class ModelEmptyResponse(ModelError):
    """响应 2xx 但内容为空。"""


class ModelInvalidResponse(ModelError):
    """响应不是预期的 JSON 结构。"""


# ----------------------------------------------------------------- 配置
DEFAULT_ENDPOINT_SUFFIX = "/chat/completions"


def normalize_endpoint(url: str) -> str:
    """把 base_url / 完整 endpoint 统一成 chat completions 端点。"""
    u = (url or "").strip().rstrip("/")
    if not u:
        return ""
    if u.endswith("/chat/completions"):
        return u
    return u + DEFAULT_ENDPOINT_SUFFIX


@dataclass
class ModelSpec:
    """模型调用配置。``api_key`` 只存在于内存，禁止序列化/记录。"""

    base_url: str
    model: str
    api_key: str
    provider: str = "openai_compatible"
    timeout_seconds: float = 300
    max_tokens: int = 4096
    temperature: float = 0.7
    #: 火山方舟思考模式（请求体 ``thinking.type``）。空串表示不传该字段。
    thinking_type: str = ""
    source: str = ""          # 配置来源说明（env / local-config），不含密钥
    extra: Dict[str, Any] = field(default_factory=dict)

    @property
    def endpoint(self) -> str:
        return normalize_endpoint(self.base_url)

    @property
    def safe(self) -> Dict[str, Any]:
        """可安全记录到日志/报告的字段。"""
        return {
            "provider": self.provider,
            "endpoint": self.endpoint,
            "model": self.model,
            "api_key": mask_for_log(self.api_key),
            "timeout_seconds": self.timeout_seconds,
            "max_tokens": self.max_tokens,
            "thinking_type": self.thinking_type or "(omitted)",
            "source": self.source,
        }

    def __repr__(self) -> str:  # 防止密钥被 repr/日志意外带出
        return f"ModelSpec(model={self.model!r}, endpoint={self.endpoint!r}, api_key=<redacted>)"


def _expand(path: str) -> Path:
    return Path(os.path.expanduser(path))


def load_local_model_config(path: str, *, prefer_model: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """只读地解析本机模型配置文件（WorkBuddy models.json 格式）。

    返回 ``{"base_url","model","api_key","vendor"}`` 或 ``None``。
    本函数不缓存、不复制文件、不写日志。
    """
    p = _expand(path)
    if not p.is_file():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        logger.warning("本机模型配置解析失败（忽略）：%s", redact(exc))
        return None

    entries: List[Dict[str, Any]] = []
    if isinstance(data, list):
        entries = [e for e in data if isinstance(e, dict)]
    elif isinstance(data, dict):
        for key in ("models", "list", "data"):
            if isinstance(data.get(key), list):
                entries = [e for e in data[key] if isinstance(e, dict)]
                break
        if not entries and {"url", "apiKey"} <= set(data):
            entries = [data]

    usable = [
        e for e in entries
        if str(e.get("url") or "").strip() and str(e.get("apiKey") or "").strip()
    ]
    if not usable:
        return None

    if prefer_model:
        for e in usable:
            if str(e.get("id") or e.get("model") or "") == prefer_model:
                chosen = e
                break
        else:
            chosen = usable[0]
    else:
        chosen = usable[0]

    return {
        "base_url": str(chosen.get("url")).strip(),
        "model": str(chosen.get("id") or chosen.get("model") or "").strip(),
        "api_key": str(chosen.get("apiKey")).strip(),
        "vendor": str(chosen.get("vendor") or "").strip(),
    }


def resolve_model_spec(config: Any) -> ModelSpec:
    """按优先级解析模型配置。

    1. 环境变量（``TTAUTO_LLM_BASE_URL`` / ``TTAUTO_LLM_MODEL`` / ``TTAUTO_LLM_API_KEY``）
    2. 本机模型配置（``llm.local_model_config``，只读）
    3. 抛 :class:`ModelNotConfigured`

    注意：任何情况下都不会把密钥写入项目文件或日志。
    """
    sec = config.llm
    if not getattr(sec, "enabled", True):
        raise ModelNotConfigured("llm.enabled=false，模型调用已禁用")

    env_url = os.environ.get(sec.base_url_env or "", "").strip()
    env_model = os.environ.get(sec.model_env or "", "").strip()
    env_key = os.environ.get(sec.api_key_env or "", "").strip()

    base_url = env_url or sec.base_url
    model = env_model or sec.model
    api_key = env_key
    source = "env" if env_key else ""

    if not (base_url and api_key):
        if getattr(sec, "allow_local_model_config", False):
            local = load_local_model_config(
                sec.local_model_config, prefer_model=model or None
            )
            if local:
                base_url = base_url or local["base_url"]
                model = model or local["model"]
                api_key = api_key or local["api_key"]
                if not source:
                    source = "local-model-config"
        # 再次尝试：环境变量只给了 key，端点用本地配置补全
        if api_key and not base_url and getattr(sec, "allow_local_model_config", False):
            local = load_local_model_config(sec.local_model_config, prefer_model=model or None)
            if local:
                base_url = local["base_url"]
                model = model or local["model"]
                source = source or "env-key+local-config"

    if not api_key:
        raise ModelNotConfigured(
            f"未找到模型密钥。请设置环境变量 {sec.api_key_env}，"
            f"或确保本机模型配置 {sec.local_model_config} 可读。"
        )
    if not base_url:
        raise ModelNotConfigured("未找到模型端点（base_url 为空且本机模型配置不可用）")
    if not model:
        raise ModelNotConfigured("未指定模型名称（model 为空）")

    return ModelSpec(
        base_url=base_url,
        model=model,
        api_key=api_key,
        provider=getattr(sec, "provider", "openai_compatible"),
        timeout_seconds=getattr(sec, "timeout_seconds", 300),
        max_tokens=getattr(sec, "max_tokens", 4096),
        temperature=getattr(sec, "temperature", 0.7),
        thinking_type=str(getattr(sec, "thinking_type", "") or ""),
        source=source,
    )


# ----------------------------------------------------------------- 客户端
@dataclass
class ChatResult:
    ok: bool
    text: str
    model: str
    latency_ms: int
    usage: Dict[str, Any] = field(default_factory=dict)
    finish_reason: str = ""
    error: str = ""
    error_type: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "ok": self.ok,
            "model": self.model,
            "latency_ms": self.latency_ms,
            "usage": dict(self.usage),
            "finish_reason": self.finish_reason,
            "error_type": self.error_type,
            "error": self.error,
            "text_len": len(self.text or ""),
        }


class BaseModelClient:
    """模型客户端接口。"""

    name: str = "base"

    @property
    def spec(self) -> ModelSpec:  # pragma: no cover - 接口
        raise NotImplementedError

    def chat(self, system: str, user: str, *, json_mode: bool = False) -> ChatResult:
        raise NotImplementedError

    def health(self) -> Dict[str, Any]:
        """轻量可用性探测（不产生内容）。

        注意：OpenAI 兼容的 ``response_format={"type":"json_object"}`` 要求提示词里
        **必须出现 "json" 字样**（DeepSeek 会直接返回 HTTP 400），因此探测提示词
        显式包含 JSON 一词，避免把「提示词不合规」误报成「模型不可用」。
        """
        try:
            res = self.chat(
                "You are a health checker. Always answer with JSON.",
                'Return exactly the JSON object {"ok": true} and nothing else.',
                json_mode=True,
            )
            return {"available": res.ok, "model": res.model, "detail": res.error}
        except ModelError as exc:
            return {"available": False, "model": getattr(self.spec, "model", ""),
                    "detail": redact(exc)}


def _response_structure_problem(data: Any, choices: Any) -> str:
    """D-057 第 2 项：响应顶层与 choices 的结构问题说明（不含响应内容）；无问题返回空串。"""
    if not isinstance(data, dict):
        return "模型响应结构非法（JSON 顶层不是对象）"
    if choices is None or choices == []:
        return "模型响应缺少 choices"
    if not isinstance(choices, list) or not choices:
        return "模型响应结构非法（choices 不是非空列表）"
    if not isinstance(choices[0], dict):
        return "模型响应结构非法（choices[0] 不是对象）"
    return ""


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


def _api_key_printable_ascii(key: Any) -> bool:
    """D-057 第 1 项：密钥每个字符都在 0x21–0x7E（可打印 ASCII，不含空格、Tab、换行等空白与控制字符）。
    空串沿用既有行为（不在此拦）。"""
    s = key if isinstance(key, str) else str(key or "")
    return all("\x21" <= ch <= "\x7e" for ch in s)


class OpenAIChatClient(BaseModelClient):
    """OpenAI 兼容 chat completions 客户端（DeepSeek / 通义 / Moonshot 等均适用）。"""

    name = "openai_compatible"

    def __init__(self, spec: ModelSpec, *, session: Optional[Any] = None) -> None:
        self._spec = spec
        self.session = session if session is not None else requests.Session()

    @property
    def spec(self) -> ModelSpec:
        return self._spec

    def chat(self, system: str, user: str, *, json_mode: bool = False) -> ChatResult:
        # D-057 第 1 项：发请求前校验密钥只含可打印 ASCII（0x21–0x7E，不含空白与控制字符）；
        # 不合格按配置错误报（消息不含密钥内容），不发请求。
        if not _api_key_printable_ascii(self._spec.api_key):
            system = user = None
            raise ModelNotConfigured(
                "模型密钥含非 ASCII、空白或控制字符（只允许可打印 ASCII），视为配置错误，未发请求") from None
        payload: Dict[str, Any] = {
            "model": self._spec.model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "max_tokens": self._spec.max_tokens,
            "temperature": self._spec.temperature,
            "stream": False,
        }
        if json_mode:
            payload["response_format"] = {"type": "json_object"}
        # D-048：思考模式仅在显式配置为 enabled / disabled / auto 时写入；
        # 缺省不传，保持改前请求体形状。
        thinking = str(getattr(self._spec, "thinking_type", "") or "").strip().lower()
        if thinking in ("enabled", "disabled", "auto"):
            payload["thinking"] = {"type": thinking}
        system = user = None        # D-056 第 4 项：提示词原文只留在 payload 里，发送后一并丢掉

        headers = {
            "Authorization": f"Bearer {self._spec.api_key}",
            "Content-Type": "application/json",
        }
        started = time.monotonic()

        # D-054 第 4 项：底层异常的原文（如 requests 的 InvalidHeader 会带上 Authorization 头值）
        # 可能含密钥，先脱敏。D-055 第 3 项：except 块里只取脱敏后的说明串，异常在 except 块外
        # 构造和抛出，``__context__`` 与 ``__cause__`` 都是 None（异常对象上不再挂着原异常）。
        resp = None
        failure: Optional[ModelError] = None
        err_msg = ""
        timed_out = False
        budget_blocked = False
        try:
            resp = self.session.post(
                self._spec.endpoint, headers=headers, json=payload,
                timeout=self._spec.timeout_seconds,
            )
        except ModelBudgetBlocked:
            budget_blocked = True
            headers = payload = None
        except requests.exceptions.Timeout:
            timed_out = True
        except requests.exceptions.RequestException as exc:
            err_msg = f"模型连接失败：{type(exc).__name__}: {redact(exc)}"
            headers = payload = None
        except Exception as exc:  # noqa: BLE001
            # D-057 第 1 项：非 requests 家族异常（如 UnicodeEncodeError 原文带 Authorization 头值）
            # 只记异常类名；except 里先清空含密钥/提示词的局部变量，离开 except 后按网络错误报。
            # KeyboardInterrupt / SystemExit 不是 Exception，不拦。
            err_msg = f"模型连接失败：{type(exc).__name__}"
            headers = payload = None
        except BaseException as exc:
            # D-058 第 2 项：KeyboardInterrupt / SystemExit 等非 Exception：先置空含密钥/提示词的局部变量
            # 并清掉被调方帧，再裸 raise 原样抛出（同一对象、同一类型）。Exception 子类仍走上面原有分支。
            headers = payload = resp = None
            _clear_callee_frames(exc.__traceback__)
            raise
        # D-056 第 4 项：请求发出（或失败）后立即覆盖含密钥/原文的局部变量，之后任何抛出点的帧里
        # 都不再有 Authorization 头值与请求体（TracebackException(capture_locals=True) 看不到）。
        headers = payload = None
        if budget_blocked:
            failure = ModelBudgetBlocked("预算准入未通过，未发送模型请求")
        elif timed_out:
            failure = ModelTimeout(f"模型调用超时（{self._spec.timeout_seconds}s）")
        elif err_msg:
            failure = ModelConnectionError(err_msg)
        if failure is not None:
            raise failure from None

        latency_ms = int((time.monotonic() - started) * 1000)
        status = int(getattr(resp, "status_code", 0))
        if not (200 <= status < 300):
            err_msg = f"模型返回 HTTP {status}：{redact(getattr(resp, 'text', ''))[:200]}"
            resp = None             # D-056 第 4 项：响应原文不留在帧里
            raise ModelHTTPError(err_msg)

        data = None
        bad_json = False
        try:
            data = resp.json()
        except Exception:
            # D-054 第 4 项：原因异常（JSONDecodeError.doc）持有未脱敏的响应原文。
            # D-055 第 3 项：在 except 块外构造和抛出，异常链为空。
            bad_json = True
        except BaseException as exc:
            # D-058 第 2 项：同上，置空响应对象与数据后裸 raise。
            resp = data = None
            _clear_callee_frames(exc.__traceback__)
            raise
        if bad_json:
            err_msg = f"模型响应不是合法 JSON：{redact(getattr(resp, 'text', ''))[:200]}"
            resp = None             # D-056 第 4 项：响应原文不留在帧里
            raise ModelInvalidResponse(err_msg) from None
        resp = None

        # D-057 第 2 项：结构校验——JSON 须是 dict；choices 须是非空列表；choices[0] 与 message 须是 dict；
        # content 须是 str。不满足一律 ModelInvalidResponse（与非法 JSON 同一类、同样 raise … from None），
        # 抛出前把 data、choices、message、content 置空，不再出现 AttributeError / KeyError。
        # 脱敏：结构非法的消息只写固定说明、不带响应摘录（比非法 JSON 的「脱敏后 ≤200 字摘录」更严；
        # 带摘录会让既有 0 泄露断言放宽，故不带）。
        content: Any = None
        choices: Any = data.get("choices") if isinstance(data, dict) else None
        message: Any = None
        problem = _response_structure_problem(data, choices)
        if not problem:
            message = choices[0].get("message")
            if message is None:
                problem = "模型响应缺少 message.content"
            elif not isinstance(message, dict):
                problem = "模型响应结构非法（message 不是对象）"
            else:
                content = message.get("content")
                if content is None:
                    problem = "模型响应缺少 message.content"
                elif not isinstance(content, str):
                    problem = "模型响应结构非法（message.content 不是字符串）"
        if problem:
            data = choices = message = content = None
            raise ModelInvalidResponse(problem) from None

        return ChatResult(
            ok=True,
            text=str(content),
            model=str(data.get("model") or self._spec.model),
            latency_ms=latency_ms,
            usage=data.get("usage") or {},
            finish_reason=str(choices[0].get("finish_reason") or ""),
        )


class MockModelClient(BaseModelClient):
    """测试用替身：按序返回预设响应或抛预设异常，完全不触网。"""

    name = "mock"

    def __init__(
        self,
        responses: Optional[List[Any]] = None,
        *,
        model: str = "mock-model",
        spec: Optional[ModelSpec] = None,
    ) -> None:
        self._responses = list(responses or [])
        self._model = model
        self._spec = spec or ModelSpec(
            base_url="https://mock.local/chat/completions",
            model=model,
            api_key="mock-key",
            source="mock",
        )
        self.calls: List[Dict[str, str]] = []

    @property
    def spec(self) -> ModelSpec:
        return self._spec

    def chat(self, system: str, user: str, *, json_mode: bool = False) -> ChatResult:
        self.calls.append({"system": system, "user": user, "json_mode": str(json_mode)})
        if not self._responses:
            raise ModelNotConfigured("MockModelClient 未配置任何响应")
        item = self._responses.pop(0)
        if isinstance(item, BaseException):
            raise item
        if callable(item):
            item = item(system, user)
        text = item if isinstance(item, str) else json.dumps(item, ensure_ascii=False)
        if text == "":
            raise ModelEmptyResponse("模型返回空内容")
        return ChatResult(ok=True, text=text, model=self._model, latency_ms=1,
                          usage={"mock": True}, finish_reason="stop")


def build_model_client(config: Any) -> BaseModelClient:
    """按配置构建真实模型客户端；配置缺失时抛 :class:`ModelNotConfigured`。"""
    spec = resolve_model_spec(config)
    return OpenAIChatClient(spec)


__all__ = [
    "redact", "mask_for_log", "normalize_endpoint", "ModelSpec",
    "load_local_model_config", "resolve_model_spec", "build_model_client",
    "ChatResult", "BaseModelClient", "OpenAIChatClient", "MockModelClient",
    "ModelError", "ModelNotConfigured", "ModelBudgetBlocked", "ModelTimeout", "ModelConnectionError",
    "ModelHTTPError", "ModelEmptyResponse", "ModelInvalidResponse",
]
