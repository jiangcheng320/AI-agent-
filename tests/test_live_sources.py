"""真实数据源连通性检查（可选）。

默认**不运行**：需要显式设置环境变量 ``TTAUTO_LIVE=1``，
或通过 ``python main.py test --live``。这样单元测试从不依赖外网。
"""
from __future__ import annotations

import os

import pytest

from ttauto.collector import CollectorService, CollectorError
from ttauto.config import load_config

LIVE = os.environ.get("TTAUTO_LIVE") == "1"

pytestmark = [
    pytest.mark.live,
    pytest.mark.skipif(not LIVE, reason="真实网络测试，需设置 TTAUTO_LIVE=1"),
]


def test_live_sources_return_real_items():
    config = load_config()
    service = CollectorService(config)
    result = service.collect()

    assert result.total_sources >= 1
    for outcome in result.outcomes:
        assert outcome.error_type != "UnknownAdapter"

    if not result.any_success:
        pytest.fail(result.failure_report())

    for item in result.items:
        assert item.title
        assert item.source_url.startswith("http")
        assert item.collected_at
        assert item.hot_value is None or isinstance(item.hot_value, int)


def test_live_at_least_one_source_ok():
    config = load_config()
    service = CollectorService(config)
    result = service.collect()
    ok = [o for o in result.outcomes if o.ok]
    assert ok, result.failure_report()
