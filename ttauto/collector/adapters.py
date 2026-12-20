"""具体数据源适配器。

字段全部依据阶段 1 的**实测样本**（`.workbuddy/_samples/*.json`）确定，
不做任何凭空假设。若上游改字段，这里会抛 :class:`SourceValidationError`
而不是静默产出空数据。

可替换性：每个适配器只依赖自身 URL 与字段映射，服务层通过注册表按名字
选取，新增/替换数据源无需改动业务逻辑。
"""
from __future__ import annotations

from typing import Any, Dict, List

from .base import BaseAdapter, HotItem, require, to_int_safe
from .errors import SourceParseError, SourceUnavailableError, SourceValidationError
from .http import HttpResult

# ---------------------------------------------------------------- 抖音热搜榜
# 实测样本: {"active_time": "...", "extra": {...}, "status_code": 0,
#            "word_list": [{"word": "...", "hot_value": 12104292, "label": 1}, ...]}


class DouyinBillboardAdapter(BaseAdapter):
    adapter_key = "douyin_billboard"
    expect = "JSON 对象，含 word_list 数组"

    def parse(self, result: HttpResult) -> List[HotItem]:
        data = result.json()
        require(isinstance(data, dict), f"[{self.name}] 顶层不是 JSON 对象")

        status_code = data.get("status_code")
        if status_code is not None and to_int_safe(status_code) not in (0, None):
            raise SourceUnavailableError(
                f"[{self.name}] status_code={status_code}，接口返回业务错误"
            )

        word_list = data.get("word_list")
        if not isinstance(word_list, list):
            raise SourceValidationError(f"[{self.name}] 缺少 word_list 数组")
        if not word_list:
            raise SourceUnavailableError(f"[{self.name}] word_list 为空")

        stamp = self._stamp()
        items: List[HotItem] = []
        invalid = 0
        for idx, row in enumerate(word_list):
            if not isinstance(row, dict):
                invalid += 1
                continue
            word = row.get("word")
            if not isinstance(word, str) or not word.strip():
                invalid += 1
                continue
            items.append(
                HotItem(
                    source=self.name,
                    adapter_key=self.adapter_key,
                    source_url=self.url,
                    title=word.strip(),
                    trend_id=None,
                    hot_value=to_int_safe(row.get("hot_value")),
                    rank=idx + 1,
                    collected_at=stamp,
                    extra={"label": row.get("label"), "active_time": data.get("active_time")},
                )
            )

        if not items:
            raise SourceValidationError(
                f"[{self.name}] word_list 中 {invalid} 条记录全部缺少有效 word 字段"
            )
        return items


# ------------------------------------------------------------ 抖音 web 热榜
# 实测样本: {"data": {"word_list": [{"word": "...", "hot_value": 12104292,
#   "sentence_id": "2690338", "video_count": 12, "discuss_video_count": 1,
#   "word_cover": {"url_list": [...]}, "event_time": 1791709777}, ...]}}


class DouyinWebHotAdapter(BaseAdapter):
    adapter_key = "douyin_web_hot"
    expect = "JSON 对象，含 data.word_list 数组"

    def parse(self, result: HttpResult) -> List[HotItem]:
        data = result.json()
        require(isinstance(data, dict), f"[{self.name}] 顶层不是 JSON 对象")

        status_code = data.get("status_code")
        if status_code is not None and to_int_safe(status_code) not in (0, None):
            raise SourceUnavailableError(
                f"[{self.name}] status_code={status_code}，接口返回业务错误"
            )

        payload = data.get("data")
        if not isinstance(payload, dict):
            raise SourceValidationError(f"[{self.name}] 缺少 data 对象")
        word_list = payload.get("word_list")
        if not isinstance(word_list, list):
            raise SourceValidationError(f"[{self.name}] 缺少 data.word_list 数组")
        if not word_list:
            raise SourceUnavailableError(f"[{self.name}] data.word_list 为空")

        stamp = self._stamp()
        items: List[HotItem] = []
        for idx, row in enumerate(word_list):
            if not isinstance(row, dict):
                continue
            word = row.get("word")
            if not isinstance(word, str) or not word.strip():
                continue
            cover = ""
            word_cover = row.get("word_cover")
            if isinstance(word_cover, dict):
                urls = word_cover.get("url_list")
                if isinstance(urls, list) and urls:
                    cover = str(urls[0])
            items.append(
                HotItem(
                    source=self.name,
                    adapter_key=self.adapter_key,
                    source_url=self.url,
                    title=word.strip(),
                    trend_id=str(row.get("sentence_id")) if row.get("sentence_id") else None,
                    hot_value=to_int_safe(row.get("hot_value")),
                    rank=idx + 1,
                    collected_at=stamp,
                    extra={
                        "video_count": to_int_safe(row.get("video_count")),
                        "discuss_video_count": to_int_safe(row.get("discuss_video_count")),
                        "event_time": row.get("event_time"),
                        "word_cover": cover,
                        "label": row.get("label"),
                    },
                )
            )

        if not items:
            raise SourceValidationError(f"[{self.name}] word_list 中无有效记录")
        return items


# ---------------------------------------------------------------- 头条热榜
# 实测样本: {"data": [{"ClusterId":..., "ClusterIdStr": "...", "Title": "...",
#   "HotValue": 18543530, "Url": "...", "Image": {"url": "..."},
#   "LabelDesc": "...", "InterestCategory": [...]}, ...]}


class ToutiaoHotBoardAdapter(BaseAdapter):
    adapter_key = "toutiao_hot_board"
    expect = "JSON 对象，含 data 数组"

    def parse(self, result: HttpResult) -> List[HotItem]:
        data = result.json()
        require(isinstance(data, dict), f"[{self.name}] 顶层不是 JSON 对象")

        rows = data.get("data")
        if not isinstance(rows, list):
            raise SourceValidationError(f"[{self.name}] 缺少 data 数组")
        if not rows:
            raise SourceUnavailableError(f"[{self.name}] data 为空")

        stamp = self._stamp()
        items: List[HotItem] = []
        for idx, row in enumerate(rows):
            if not isinstance(row, dict):
                continue
            title = row.get("Title")
            if not isinstance(title, str) or not title.strip():
                continue
            image = ""
            img_field = row.get("Image")
            if isinstance(img_field, dict):
                image = str(img_field.get("url") or "")
            elif isinstance(img_field, str):
                image = img_field
            items.append(
                HotItem(
                    source=self.name,
                    adapter_key=self.adapter_key,
                    source_url=self.url,
                    title=title.strip(),
                    trend_id=str(row.get("ClusterIdStr")) if row.get("ClusterIdStr") else None,
                    hot_value=to_int_safe(row.get("HotValue")),
                    rank=idx + 1,
                    collected_at=stamp,
                    extra={
                        "cluster_id": row.get("ClusterIdStr"),
                        "detail_url": row.get("Url"),
                        "image": image,
                        "label_desc": row.get("LabelDesc"),
                    },
                )
            )

        if not items:
            raise SourceValidationError(f"[{self.name}] data 中无有效 Title 字段")
        return items


#: 适配器注册表 —— 服务层按 config 中的 adapter 名选取
ADAPTER_REGISTRY: Dict[str, type[BaseAdapter]] = {
    DouyinBillboardAdapter.adapter_key: DouyinBillboardAdapter,
    DouyinWebHotAdapter.adapter_key: DouyinWebHotAdapter,
    ToutiaoHotBoardAdapter.adapter_key: ToutiaoHotBoardAdapter,
}


def build_adapter(source, http, *, max_items: int = 100, timezone: str = "Asia/Shanghai"):
    """按名字构建适配器；未知名字返回 None（由服务层记为失败，不伪造成成功）。"""
    cls = ADAPTER_REGISTRY.get(source.adapter)
    if cls is None:
        return None
    return cls(source, http, max_items=max_items, timezone=timezone)


__all__ = [
    "DouyinBillboardAdapter",
    "DouyinWebHotAdapter",
    "ToutiaoHotBoardAdapter",
    "ADAPTER_REGISTRY",
    "build_adapter",
    "SourceParseError",
]
