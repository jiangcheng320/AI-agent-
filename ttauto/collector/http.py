"""HTTP 客户端：超时、有限重试、指数退避、错误分类。

重试语义（重要）：``max_retries`` 表示**首次尝试之外**的额外重试次数，
因此总请求次数 = ``max_retries + 1``。

只有“临时性”错误才重试：
    * 连接类异常（ConnectionError / Timeout / 其它 RequestException）
    * HTTP 408 / 429 / 5xx
非临时错误（其它 4xx）立即失败，不浪费时间重试。
重试耗尽后抛 :class:`SourceFetchError`，绝不返回空结果冒充成功。
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass
from typing import Any, Callable, Dict, Optional

import requests

from .errors import SourceFetchError, SourceParseError

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)

RETRYABLE_STATUS = frozenset({408, 429, 500, 502, 503, 504})


@dataclass
class HttpResult:
    url: str
    status: int
    content_type: str
    body: bytes
    elapsed_seconds: float = 0.0
    #: 跟随重定向后的**实际**地址（V4.1.3）。官方来源适配器用它做二次域名校验：
    #: 只校验请求 URL 的话，一个 302 就能把内容换成任意站点。
    final_url: str = ""
    #: 关闭自动跳转（``allow_redirects=False``）时 3xx 响应的 ``Location`` 原值；
    #: 由调用方先校验下一跳再决定是否请求。默认跟随跳转时恒为空。
    location: str = ""

    @property
    def effective_url(self) -> str:
        """实际生效的地址：有 final_url 用它，否则回落到请求地址。"""
        return self.final_url or self.url

    def json(self) -> Any:
        """解析 JSON；失败抛 :class:`SourceParseError`（带响应片段便于排查）。"""
        text = self.body.decode("utf-8", errors="replace")
        try:
            return json.loads(text)
        except (ValueError, TypeError) as exc:
            snippet = text[:200].replace("\n", " ")
            raise SourceParseError(
                f"响应不是合法 JSON（status={self.status}, 前 200 字符：{snippet!r}）"
            ) from exc


class HttpClient:
    """极简 HTTP 客户端，便于注入 mock 进行测试。"""

    def __init__(
        self,
        *,
        timeout_seconds: float = 15,
        max_retries: int = 3,
        backoff_base_seconds: float = 1.0,
        session: Optional[Any] = None,
        sleeper: Callable[[float], None] = time.sleep,
        user_agent: str = DEFAULT_USER_AGENT,
    ) -> None:
        self.timeout_seconds = float(timeout_seconds)
        self.max_retries = max(0, int(max_retries))
        self.backoff_base_seconds = max(0.0, float(backoff_base_seconds))
        self.session = session if session is not None else requests.Session()
        self.sleeper = sleeper
        self.user_agent = user_agent
        self.last_attempts = 0

    # ------------------------------------------------------------------
    def _headers(self, extra: Optional[Dict[str, str]] = None) -> Dict[str, str]:
        headers = {
            "User-Agent": self.user_agent,
            "Accept": "application/json,text/html;q=0.9,*/*;q=0.8",
            "Accept-Language": "zh-CN,zh;q=0.9",
        }
        if extra:
            headers.update(extra)
        return headers

    def get(self, url: str, *, headers: Optional[Dict[str, str]] = None,
            referer: Optional[str] = None,
            allow_error_status: bool = False,
            allow_redirects: bool = True) -> HttpResult:
        """GET 并返回 :class:`HttpResult`；失败抛 :class:`SourceFetchError`。

        ``allow_error_status=True``（V4.2-B1 新增）表示"HTTP 4xx/5xx 也算一次
        有效观测"：不抛异常，而是把状态码原样放进 :class:`HttpResult` 返回。
        新闻采集需要记录真实的 404/500 以便区分"源挂了"和"没有新闻"；
        默认 ``False``，既有调用方语义完全不变。
        网络层异常（超时 / 连接失败）在任何模式下仍然抛错。

        ``allow_redirects=False``（央视来源启用前加固新增）：不让底层库自动跟随
        跳转，3xx 原样返回（``status`` 为 3xx，``location`` 为跳转目标），由调用方
        **先校验下一跳再请求**。默认 ``True``，既有调用方语义完全不变。
        """
        extra = dict(headers or {})
        if referer:
            extra.setdefault("Referer", referer)

        total_attempts = self.max_retries + 1
        last_error: Optional[str] = None
        started = time.monotonic()

        for attempt in range(1, total_attempts + 1):
            self.last_attempts = attempt
            try:
                kwargs: Dict[str, Any] = {}
                if not allow_redirects:
                    kwargs["allow_redirects"] = False
                resp = self.session.get(
                    url, headers=self._headers(extra), timeout=self.timeout_seconds,
                    **kwargs
                )
                status = int(resp.status_code)
                body = resp.content if hasattr(resp, "content") else bytes(resp.text, "utf-8")
                content_type = (resp.headers or {}).get("Content-Type", "") if hasattr(resp, "headers") else ""
                final_url = str(getattr(resp, "url", "") or "")

                if 200 <= status < 300:
                    return HttpResult(
                        url=url, status=status, content_type=content_type, body=body,
                        elapsed_seconds=time.monotonic() - started,
                        final_url=final_url,
                    )

                if not allow_redirects and 300 <= status < 400:
                    headers_obj = getattr(resp, "headers", None) or {}
                    return HttpResult(
                        url=url, status=status, content_type=content_type, body=body,
                        elapsed_seconds=time.monotonic() - started,
                        final_url=final_url or url,
                        location=str(headers_obj.get("Location", "") or ""),
                    )

                msg = f"HTTP {status}（{url}）"
                if status in RETRYABLE_STATUS and attempt < total_attempts:
                    last_error = msg
                    self._sleep_backoff(attempt)
                    continue
                if allow_error_status:
                    return HttpResult(
                        url=url, status=status, content_type=content_type, body=body,
                        elapsed_seconds=time.monotonic() - started,
                        final_url=final_url,
                    )
                raise SourceFetchError(msg)

            except SourceFetchError:
                raise
            except requests.exceptions.Timeout as exc:
                last_error = f"请求超时（{self.timeout_seconds}s）：{url}"
                if attempt < total_attempts:
                    self._sleep_backoff(attempt)
                    continue
                raise SourceFetchError(last_error) from exc
            except requests.exceptions.RequestException as exc:
                last_error = f"网络错误：{type(exc).__name__}: {exc}"
                if attempt < total_attempts:
                    self._sleep_backoff(attempt)
                    continue
                raise SourceFetchError(last_error) from exc

        raise SourceFetchError(last_error or f"请求失败：{url}")

    def _sleep_backoff(self, attempt: int) -> None:
        if self.backoff_base_seconds <= 0:
            return
        delay = self.backoff_base_seconds * (2 ** (attempt - 1))
        try:
            self.sleeper(delay)
        except Exception:  # pragma: no cover - 注入的 sleeper 不应影响主流程
            pass


__all__ = ["HttpClient", "HttpResult", "DEFAULT_USER_AGENT", "RETRYABLE_STATUS"]
