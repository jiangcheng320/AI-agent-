"""数据源适配器测试：字段校验、统一结构转换、坏数据不误判为成功。

对应要求 E、F。
"""
from __future__ import annotations

import json

import pytest

from ttauto.collector import (
    DouyinBillboardAdapter,
    DouyinWebHotAdapter,
    HttpClient,
    HttpResult,
    SourceParseError,
    SourceUnavailableError,
    SourceValidationError,
    ToutiaoHotBoardAdapter,
)
from ttauto.config import SourceConfig


def _result(payload, url="https://example.test/api", status=200) -> HttpResult:
    body = payload if isinstance(payload, bytes) else json.dumps(payload, ensure_ascii=False).encode()
    return HttpResult(url=url, status=status, content_type="application/json", body=body)


def _adapter(cls, url="https://example.test/api"):
    src = SourceConfig(name=cls.adapter_key, adapter=cls.adapter_key, url=url)
    return cls(src, http=None, max_items=100, timezone="Asia/Shanghai")


# ------------------------------------------------------------------ F
def test_douyin_billboard_normalizes_real_sample(douyin_billboard_sample):
    adapter = _adapter(DouyinBillboardAdapter)
    items = adapter.parse(_result(douyin_billboard_sample))
    assert len(items) == len(douyin_billboard_sample["word_list"])

    top = items[0]
    assert top.source == "douyin_billboard"
    assert top.source_url == "https://example.test/api"
    assert top.title == "王曼昱横扫佐藤瞳夺冠"
    assert top.hot_value == 12104292
    assert top.rank == 1
    assert top.collected_at            # 采集时间存在
    assert top.extra["label"] == 1
    assert top.dedup_key.startswith("t:")

    # 统一结构 payload 可序列化
    payload = top.to_payload()
    assert payload["hot_value"] == 12104292
    assert payload["source_url"] == "https://example.test/api"


def test_douyin_web_hot_normalizes():
    sample = {
        "status_code": 0,
        "data": {
            "active_time": "2026-10-11 18:51:32",
            "word_list": [
                {
                    "word": "当北方人第一次闻桂花香",
                    "hot_value": 11845698,
                    "sentence_id": "2690338",
                    "video_count": 12,
                    "discuss_video_count": 1,
                    "event_time": 1791709777,
                    "word_cover": {"url_list": ["https://p5-ex-gddgtc-sign.douyinpic.com/a.jpeg"]},
                    "label": 3,
                }
            ],
        },
    }
    adapter = _adapter(DouyinWebHotAdapter)
    items = adapter.parse(_result(sample))
    assert len(items) == 1
    item = items[0]
    assert item.title == "当北方人第一次闻桂花香"
    assert item.trend_id == "2690338"
    assert item.hot_value == 11845698
    assert item.extra["word_cover"].endswith("a.jpeg")
    assert item.extra["video_count"] == 12


def test_toutiao_normalizes_and_converts_string_hot_value(toutiao_sample):
    adapter = _adapter(ToutiaoHotBoardAdapter)
    items = adapter.parse(_result(toutiao_sample))
    assert len(items) == 2
    assert items[0].trend_id == "7695000467810746422"
    assert items[0].hot_value == 18543530
    assert items[0].extra["detail_url"].startswith("https://www.toutiao.com/")
    # 字符串热度必须被转成 int，不能原样保留
    assert items[1].hot_value == 11387670
    assert isinstance(items[1].hot_value, int)


def test_collect_sorts_by_hot_value():
    sample = {
        "status_code": 0,
        "word_list": [
            {"word": "低热度", "hot_value": 10},
            {"word": "高热度", "hot_value": 999},
            {"word": "无热度"},
        ],
    }
    adapter = _adapter(DouyinBillboardAdapter)
    parsed = adapter.parse(_result(sample))
    sorted_items = adapter._sort(parsed)
    assert [i.title for i in sorted_items] == ["高热度", "低热度", "无热度"]


# ------------------------------------------------------------------ E
def test_business_error_status_code_detected():
    adapter = _adapter(DouyinBillboardAdapter)
    with pytest.raises(SourceUnavailableError):
        adapter.parse(_result({"status_code": 8, "word_list": [{"word": "x", "hot_value": 1}]}))


def test_empty_word_list_is_unavailable():
    adapter = _adapter(DouyinBillboardAdapter)
    with pytest.raises(SourceUnavailableError):
        adapter.parse(_result({"status_code": 0, "word_list": []}))


def test_missing_word_list_is_validation_error():
    adapter = _adapter(DouyinBillboardAdapter)
    with pytest.raises(SourceValidationError):
        adapter.parse(_result({"status_code": 0, "data": {}}))


def test_all_rows_missing_word_is_validation_error():
    adapter = _adapter(DouyinBillboardAdapter)
    with pytest.raises(SourceValidationError):
        adapter.parse(_result({"status_code": 0, "word_list": [{"hot_value": 1}, {"hot_value": 2}]}))


def test_invalid_json_raises_parse_error():
    adapter = _adapter(DouyinBillboardAdapter)
    with pytest.raises(SourceParseError):
        adapter.parse(_result(b"<html>403 Forbidden</html>"))


def test_toutiao_data_not_list_is_validation_error():
    adapter = _adapter(ToutiaoHotBoardAdapter)
    with pytest.raises(SourceValidationError):
        adapter.parse(_result({"data": {"oops": 1}}))


def test_toutiao_empty_data_is_unavailable():
    adapter = _adapter(ToutiaoHotBoardAdapter)
    with pytest.raises(SourceUnavailableError):
        adapter.parse(_result({"data": []}))


def test_collect_raises_when_parse_yields_no_items():
    """接口 200 但内容不可用 → 必须报错，不能算采集成功。"""
    adapter = _adapter(DouyinBillboardAdapter)
    with pytest.raises((SourceValidationError, SourceUnavailableError)):
        adapter.parse(_result({"status_code": 0, "word_list": [{"hot_value": 1}]}))


def test_collect_wraps_empty_result_as_unavailable(fake_session_cls, fake_response_cls):
    """collect() 层面：解析出 0 条必须抛 SourceUnavailableError。"""
    body = json.dumps({"status_code": 0, "word_list": []}).encode()
    session = fake_session_cls([fake_response_cls(status_code=200, content=body)])
    http = HttpClient(timeout_seconds=1, max_retries=0, backoff_base_seconds=0, session=session)
    src = SourceConfig(name="s", adapter="douyin_billboard", url="https://example.test/api")
    adapter = DouyinBillboardAdapter(src, http)
    with pytest.raises(SourceUnavailableError):
        adapter.collect()


def test_adapter_collect_uses_http_client(fake_session_cls, fake_response_cls, douyin_billboard_sample):
    body = json.dumps(douyin_billboard_sample, ensure_ascii=False).encode()
    session = fake_session_cls([fake_response_cls(status_code=200, content=body)])
    http = HttpClient(timeout_seconds=1, max_retries=0, backoff_base_seconds=0, session=session)
    src = SourceConfig(name="douyin_billboard_word", adapter="douyin_billboard",
                       url="https://example.test/api")
    adapter = DouyinBillboardAdapter(src, http, max_items=2, timezone="Asia/Shanghai")
    items = adapter.collect()
    assert len(items) == 2                      # max_items 生效
    assert session.urls == ["https://example.test/api"]


def test_adapter_respects_max_items():
    sample = {"status_code": 0, "word_list": [{"word": f"热点{i}", "hot_value": 100 - i} for i in range(10)]}
    src = SourceConfig(name="s", adapter="douyin_billboard", url="https://example.test/api")
    adapter = DouyinBillboardAdapter(src, http=None, max_items=3)
    items = adapter.parse(_result(sample))
    assert len(items) == 10
    limited = adapter._sort(items)[: adapter.max_items]
    assert len(limited) == 3
