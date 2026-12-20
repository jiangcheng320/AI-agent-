"""采集服务：多源调度 → 统一结构 → 跨源去重 → 写入任务队列。"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field, replace
from typing import Any, Dict, List, Optional, Sequence
from urllib.parse import urlsplit

from ..config import AppConfig, SourceConfig
from ..queue import COLLECTED, TaskQueue
from ..timeutil import now_iso
from .adapters import build_adapter
from .base import BaseAdapter, HotItem
from .errors import CollectorError
from .http import HttpClient

logger = logging.getLogger("ttauto.collector.service")


def _host_of(url: str) -> str:
    """取 URL 的主机名（归一化：小写、去前导 ``www.``）。解析失败返回空串。

    仅用于"是不是另一个来源"的粗判，不参与任何安全判定。
    """
    try:
        host = (urlsplit(str(url or "")).hostname or "").strip().lower()
    except ValueError:
        return ""
    if host.startswith("www."):
        host = host[4:]
    return host


@dataclass
class SourceOutcome:
    """单个数据源的采集结果。"""

    name: str
    adapter: str
    ok: bool
    item_count: int = 0
    error: str = ""
    error_type: str = ""
    elapsed_seconds: float = 0.0

    @property
    def status(self) -> str:
        return "OK" if self.ok else "FAILED"

    def to_dict(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "adapter": self.adapter,
            "status": self.status,
            "item_count": self.item_count,
            "error_type": self.error_type,
            "error": self.error,
            "elapsed_seconds": round(self.elapsed_seconds, 3),
        }


@dataclass
class CollectResult:
    """一次采集的完整结果。"""

    items: List[HotItem] = field(default_factory=list)
    outcomes: List[SourceOutcome] = field(default_factory=list)
    merged_duplicates: int = 0
    started_at: str = ""
    finished_at: str = ""
    raw_item_count: int = 0

    @property
    def total_sources(self) -> int:
        return len(self.outcomes)

    @property
    def ok_sources(self) -> int:
        return sum(1 for o in self.outcomes if o.ok)

    @property
    def failed_outcomes(self) -> List[SourceOutcome]:
        return [o for o in self.outcomes if not o.ok]

    @property
    def any_success(self) -> bool:
        return any(o.ok for o in self.outcomes)

    @property
    def all_failed(self) -> bool:
        return self.total_sources > 0 and not self.any_success

    def stats(self) -> Dict[str, Any]:
        return {
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "total_sources": self.total_sources,
            "ok_sources": self.ok_sources,
            "failed_sources": len(self.failed_outcomes),
            "raw_items": self.raw_item_count,
            "unique_items": len(self.items),
            "merged_duplicates": self.merged_duplicates,
            "sources": [o.to_dict() for o in self.outcomes],
        }

    def failure_report(self) -> str:
        """全源失败时的明确报告。"""
        lines = [
            "采集失败报告：没有可用数据源返回有效数据。",
            f"数据源总数：{self.total_sources}，成功：{self.ok_sources}，失败：{len(self.failed_outcomes)}",
        ]
        for o in self.outcomes:
            lines.append(f"  - [{o.name}] {o.status}：{o.error_type} {o.error}")
        return "\n".join(lines)


class CollectorService:
    """采集服务。

    :param config: 应用配置
    :param http: 注入的 HTTP 客户端（测试时替换为 mock）
    :param adapters: 注入的适配器序列（测试时直接喂假适配器）
    """

    def __init__(
        self,
        config: AppConfig,
        *,
        http: Optional[HttpClient] = None,
        adapters: Optional[Sequence[BaseAdapter]] = None,
    ) -> None:
        self.config = config
        self.timezone = config.app.timezone
        self.http = http or HttpClient(
            timeout_seconds=config.collector.timeout_seconds,
            max_retries=config.collector.max_retries,
            backoff_base_seconds=config.collector.backoff_base_seconds,
        )
        self._adapters = list(adapters) if adapters is not None else None

    # ------------------------------------------------------------------
    def build_adapters(self) -> List[BaseAdapter]:
        if self._adapters is not None:
            return self._adapters
        built: List[BaseAdapter] = []
        for src in self.config.enabled_sources:
            adapter = build_adapter(
                src,
                self.http,
                max_items=self.config.collector.max_items_per_source,
                timezone=self.timezone,
            )
            if adapter is None:
                logger.error("未知适配器 %r（源 %s），跳过", src.adapter, src.name)
                continue
            built.append(adapter)
        return built

    def unknown_adapter_sources(self) -> List[SourceConfig]:
        return [
            s for s in self.config.enabled_sources
            if build_adapter(s, self.http) is None
        ]

    # ------------------------------------------------------------------
    def collect(self) -> CollectResult:
        """跑一遍所有启用的数据源，返回合并去重后的结果。"""
        result = CollectResult(started_at=now_iso(self.timezone))
        adapters = self.build_adapters()

        # 未知适配器也要计入失败，不能“装作没这个源”
        known_names = {a.name for a in adapters}
        for src in self.unknown_adapter_sources():
            if src.name not in known_names:
                result.outcomes.append(
                    SourceOutcome(
                        name=src.name, adapter=src.adapter, ok=False,
                        error=f"未知适配器 {src.adapter!r}，未注册",
                        error_type="UnknownAdapter",
                    )
                )

        raw_items: List[HotItem] = []
        for adapter in adapters:
            started = time.monotonic()
            try:
                items = adapter.collect()
            except CollectorError as exc:
                elapsed = time.monotonic() - started
                logger.warning("数据源 %s 采集失败：%s: %s", adapter.name, type(exc).__name__, exc)
                result.outcomes.append(
                    SourceOutcome(
                        name=adapter.name, adapter=adapter.adapter_key, ok=False,
                        error=str(exc), error_type=type(exc).__name__, elapsed_seconds=elapsed,
                    )
                )
                continue
            except Exception as exc:  # 兜底：任何非预期异常同样记为失败
                elapsed = time.monotonic() - started
                logger.exception("数据源 %s 出现未预期异常", adapter.name)
                result.outcomes.append(
                    SourceOutcome(
                        name=adapter.name, adapter=adapter.adapter_key, ok=False,
                        error=str(exc), error_type=type(exc).__name__, elapsed_seconds=elapsed,
                    )
                )
                continue

            elapsed = time.monotonic() - started
            raw_items.extend(items)
            result.outcomes.append(
                SourceOutcome(
                    name=adapter.name, adapter=adapter.adapter_key, ok=True,
                    item_count=len(items), elapsed_seconds=elapsed,
                )
            )
            logger.info("数据源 %s 采集成功：%d 条（%.2fs）", adapter.name, len(items), elapsed)

        result.raw_item_count = len(raw_items)
        merged, dup_count = self._merge_dedup(raw_items)
        result.items = merged
        result.merged_duplicates = dup_count
        result.finished_at = now_iso(self.timezone)

        if result.all_failed:
            logger.error(result.failure_report())
        return result

    # ------------------------------------------------------------------
    @staticmethod
    def _merge_dedup(items: List[HotItem]) -> tuple[List[HotItem], int]:
        """按 dedup_key 合并跨源重复热点，保留热度更高的那条。

        V4.2-B1：合并的同时必须**留下被合并来源的痕迹**（``merged_sources``）。
        旧实现只丢弃重复项、不记录来源，导致下游 ``content_quality`` 的
        "多源互证"检查永远拿到空列表 → 恒判 ``SINGLE``（审计 B-03 成因之一）。

        口径（与 ``collector.news`` 的 ``independent_source`` 一致）：
        按主机名（host）去重计数，**同 host 不算第二个独立来源**。
        例如同一站点两个栏目入口被合并，只记 1 个 host，避免"同一家媒体
        的不同入口被伪装成两个独立来源"。
        注意：热榜条目的 ``source_url`` 是**榜单接口地址**而非文章地址，
        所以这里数的是"榜单接口所属站点"，不是文章站点；新闻正文场景由
        ``collector.news`` 用 ``content_sha256`` + 文章 host 另行判定。
        """
        best: Dict[str, HotItem] = {}
        order: List[str] = []
        hosts_by_key: Dict[str, List[str]] = {}
        duplicates = 0
        for item in items:
            key = item.dedup_key
            host = _host_of(item.source_url)
            if host:
                bucket = hosts_by_key.setdefault(key, [])
                if host not in bucket:
                    bucket.append(host)
            if key not in best:
                best[key] = item
                order.append(key)
                continue
            duplicates += 1
            current = best[key]
            if (item.hot_value or -1) > (current.hot_value or -1):
                best[key] = item
        merged: List[HotItem] = []
        for key in order:
            item = best[key]
            winner_host = _host_of(item.source_url)
            others = tuple(h for h in hosts_by_key.get(key, []) if h and h != winner_host)
            if others != item.merged_sources:
                item = replace(item, merged_sources=others)
                best[key] = item
            merged.append(item)
        merged.sort(
            key=lambda it: (it.hot_value is None, -(it.hot_value or 0), it.title)
        )
        return merged, duplicates

    # ------------------------------------------------------------------
    def enqueue(self, queue: TaskQueue, result: Optional[CollectResult] = None) -> Dict[str, Any]:
        """把采集结果写入任务队列（任务类型 hotspot，初始状态 COLLECTED）。"""
        result = result or self.collect()
        created = 0
        skipped = 0
        task_ids: List[str] = []
        for item in result.items:
            task, is_new = queue.create_task(
                task_type="hotspot",
                dedup_key=item.dedup_key,
                title=item.title,
                source=item.source,
                source_url=item.source_url,
                trend_id=item.trend_id,
                content_type=None,
                payload=item.to_payload(),
                status=COLLECTED,
            )
            if is_new:
                created += 1
                task_ids.append(task.task_id)
            else:
                skipped += 1
        stats = result.stats()
        stats.update({"enqueued": created, "skipped_existing": skipped, "task_ids": task_ids})
        logger.info("入队完成：新增 %d 条，已存在跳过 %d 条", created, skipped)
        return stats


__all__ = ["CollectorService", "CollectResult", "SourceOutcome"]
