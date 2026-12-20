"""采集器基类与统一数据结构。

统一结构 :class:`HotItem` 是所有适配器的输出契约，也是写入任务队列的 payload。
字段与阶段 1 实测结果一一对应，不做臆测。
"""
from __future__ import annotations

import abc
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple

from ..config import SourceConfig
from ..timeutil import now_iso
from .dedup import make_dedup_key
from .errors import SourceUnavailableError, SourceValidationError
from .http import HttpClient, HttpResult


@dataclass(frozen=True)
class HotItem:
    """统一热点条目。"""

    source: str                 # 数据源实例名（config 里的 name，展示/溯源用）
    source_url: str             # 实际请求的接口 URL
    title: str                  # 热点标题
    trend_id: Optional[str] = None      # 平台侧 ID（无则为 None）
    hot_value: Optional[int] = None     # 真实可获取的热度值
    rank: Optional[int] = None          # 榜单排名（1 起）
    collected_at: str = ""              # 采集时间（ISO 8601 带时区）
    extra: Dict[str, Any] = field(default_factory=dict)
    #: 稳定适配器类型标识（对应 config.collector.sources[].adapter）。
    #: 与 ``source``（实例名）分离：可信来源白名单必须按**类型**匹配，
    #: 实例名可被任意改名（如 ``douyin_billboard_word``），不能作为安全判据。
    adapter_key: str = ""
    #: 跨源去重时被合并掉的**其他来源主机名**（host），例如 ``("toutiao.com",)``。
    #:
    #: V4.2-B1 之前该字段只由测试写入（``test_v400_hot_selector`` / ``test_v412_topic_gate``），
    #: 生产路径零处写入，导致 ``content_quality`` 的"多源互证"永远判定为 ``SINGLE``。
    #: 现在由 :meth:`CollectorService._merge_dedup` 真实填充。
    #:
    #: 口径与 :mod:`ttauto.collector.news` 的 ``independent_source`` 保持一致：
    #: **主机不同才算另一个来源**；同一站点不同入口（同 host）不重复计数，
    #: 也不把同一家媒体的不同栏目伪装成两个独立来源。
    merged_sources: Tuple[str, ...] = ()

    @property
    def dedup_key(self) -> str:
        return make_dedup_key(self.title)

    def to_payload(self) -> Dict[str, Any]:
        """写入任务队列 payload_json 的内容。"""
        return {
            "title": self.title,
            "source": self.source,
            "adapter_key": self.adapter_key,
            "source_url": self.source_url,
            "trend_id": self.trend_id,
            "hot_value": self.hot_value,
            "rank": self.rank,
            "collected_at": self.collected_at,
            "extra": dict(self.extra),
            "merged_sources": list(self.merged_sources),
        }


def require(condition: bool, message: str) -> None:
    """字段校验断言，失败抛 :class:`SourceValidationError`。"""
    if not condition:
        raise SourceValidationError(message)


def to_int_safe(value: Any) -> Optional[int]:
    """把热度值安全转成 int；无法转换返回 None。"""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    text = str(value).strip().replace(",", "")
    if not text:
        return None
    try:
        return int(float(text))
    except (TypeError, ValueError):
        return None


class BaseAdapter(abc.ABC):
    """数据源适配器基类。

    子类只需实现 :meth:`parse`；:meth:`collect` 负责取数、解析、校验、截断。
    """

    #: 适配器标识（对应 config.collector.sources[].adapter）
    adapter_key: str = ""
    #: 该源期望的响应形态描述（用于报错信息）
    expect: str = "JSON"

    def __init__(
        self,
        source: SourceConfig,
        http: HttpClient,
        *,
        max_items: int = 100,
        timezone: str = "Asia/Shanghai",
    ) -> None:
        self.source = source
        self.name = source.name
        self.url = source.url
        self.http = http
        self.max_items = int(max_items)
        self.timezone = timezone

    # ------------------------------------------------------------------
    def fetch(self) -> HttpResult:
        """请求接口。"""
        return self.http.get(self.url, referer=self._referer())

    def _referer(self) -> Optional[str]:
        """部分接口需要同站 Referer 才返回正常内容。"""
        from urllib.parse import urlparse

        parsed = urlparse(self.url)
        if not parsed.scheme:
            return None
        return f"{parsed.scheme}://{parsed.netloc}/"

    @abc.abstractmethod
    def parse(self, result: HttpResult) -> List[HotItem]:
        """把原始响应解析为统一结构列表。必须显式抛错，禁止返回空列表冒充成功。"""

    # ------------------------------------------------------------------
    def collect(self) -> List[HotItem]:
        """完整采集流程：请求 → 解析 → 基础校验 → 截断。"""
        result = self.fetch()
        items = self.parse(result)
        if not items:
            raise SourceUnavailableError(
                f"[{self.name}] 接口返回 200 但解析结果为空，判定为不可用"
            )
        cleaned = [it for it in items if it.title and it.title.strip()]
        if not cleaned:
            raise SourceUnavailableError(
                f"[{self.name}] 所有条目标题为空，判定为不可用"
            )
        cleaned = self._sort(cleaned)
        return cleaned[: self.max_items]

    def _sort(self, items: List[HotItem]) -> List[HotItem]:
        """按热度排序；无热度值的排在最后，保持原有相对顺序。"""
        indexed = list(enumerate(items))
        indexed.sort(
            key=lambda pair: (
                pair[1].hot_value is None,
                -(pair[1].hot_value or 0),
                pair[0],
            )
        )
        out = [it for _, it in indexed]
        return out

    def _stamp(self) -> str:
        return now_iso(self.timezone)


__all__ = ["HotItem", "BaseAdapter", "require", "to_int_safe"]
