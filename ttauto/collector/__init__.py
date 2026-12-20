"""热点采集模块。"""
from .adapters import (
    ADAPTER_REGISTRY,
    DouyinBillboardAdapter,
    DouyinWebHotAdapter,
    ToutiaoHotBoardAdapter,
    build_adapter,
)
from .base import BaseAdapter, HotItem, to_int_safe
from .dedup import make_dedup_key, make_media_dedup_key, normalize_title
from .errors import (
    CollectorError,
    SourceFetchError,
    SourceParseError,
    SourceUnavailableError,
    SourceValidationError,
)
from .http import HttpClient, HttpResult
from .service import CollectResult, CollectorService, SourceOutcome

__all__ = [
    "ADAPTER_REGISTRY",
    "DouyinBillboardAdapter",
    "DouyinWebHotAdapter",
    "ToutiaoHotBoardAdapter",
    "build_adapter",
    "BaseAdapter",
    "HotItem",
    "to_int_safe",
    "make_dedup_key",
    "make_media_dedup_key",
    "normalize_title",
    "CollectorError",
    "SourceFetchError",
    "SourceParseError",
    "SourceUnavailableError",
    "SourceValidationError",
    "HttpClient",
    "HttpResult",
    "CollectResult",
    "CollectorService",
    "SourceOutcome",
]
