"""采集层异常。

设计原则：**失败必须显式抛出**，绝不返回“看起来成功”的空结果。
"""
from __future__ import annotations


class CollectorError(Exception):
    """采集相关错误的基类。"""


class SourceFetchError(CollectorError):
    """网络层失败：连接错误、超时、HTTP 非 2xx（重试耗尽后）。"""


class SourceParseError(CollectorError):
    """响应不是合法 JSON。"""


class SourceValidationError(CollectorError):
    """JSON 合法但字段缺失 / 类型不对。"""


class SourceUnavailableError(CollectorError):
    """接口可达但内容不可用（空榜单、错误页、status_code 异常）。"""


__all__ = [
    "CollectorError",
    "SourceFetchError",
    "SourceParseError",
    "SourceValidationError",
    "SourceUnavailableError",
]
