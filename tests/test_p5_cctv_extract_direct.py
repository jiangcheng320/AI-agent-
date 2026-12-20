"""D-045 / 第 3 项：``cctv.extract_cctv_news_article`` 直接调用，与服务层同一套结果。

此前发布时间只认 meta / 时间行、图片说明与署名剔除、``origin_source_raw`` 这三件事只在
``cctv.extract_detail`` 里做；直接调用导出函数会得到旧的时间逻辑（通用抽取器从正文/脚本里
「猜」唯一日期）。现在收尾逻辑在 ``extract_cctv_news_article`` 内部完成，``extract_detail``
的央视 JSONP 分支不再重复处理。
"""
from __future__ import annotations

from pathlib import Path

import pytest

from ttauto.collector import cctv

from test_p5_cctv_harden import (BODY_DATE, EDITOR_NUM, INFO_LINE, P1, P2, P3, _jsonp_src,
                                 _page)

SNAP = Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "cctv_snapshots"
#: 真实详情快照（JSONP 三个频道）→ 期望发布时间（与 test_p5_cctv_snapshots.DETAILS 一致）
REAL = {
    "tech_ARTIC62jMxV3wWW2bqjYImzn261121.html": "2026-11-22T04:15:39+08:00",
    "ent_ARTIDxoDYqgoPrVjEcNucTdc261121.html": "2026-11-21T15:32:20+08:00",
    "society_ARTIMBeMCGO4NundF6QVRbAM261122.html": "2026-11-22T03:06:25+08:00",
}
FIELDS = ("published_at", "published_at_status", "published_at_source", "content",
          "content_status", "content_sha256", "content_length", "extractor",
          "origin_source_raw", "ok", "error_type", "title")


def _snapshot(fname: str) -> str:
    return (SNAP / fname).read_text(encoding="utf-8")


def _view(res):
    return {k: getattr(res, k) for k in FIELDS}


@pytest.mark.parametrize("fname", sorted(REAL))
def test_direct_call_equals_service_layer_on_real_snapshots(fname):
    html = _snapshot(fname)
    direct = cctv.extract_cctv_news_article(html, source=_jsonp_src(), min_length=120)
    served = cctv.extract_detail(html, source=_jsonp_src(), min_length=120)
    assert _view(direct) == _view(served)
    # 正对照：时间取自 meta / 时间行，含秒，状态 OK
    assert direct.published_at == REAL[fname]
    assert direct.published_at_status == "OK"
    assert direct.published_at_source in ("page_meta", "page_regex")   # meta 或时间行


def test_direct_call_strips_credit_and_records_origin_source():
    html = _snapshot("tech_ARTIC62jMxV3wWW2bqjYImzn261121.html")
    direct = cctv.extract_cctv_news_article(html, source=_jsonp_src(), min_length=120)
    assert direct.origin_source_raw == "新华网"
    assert "新华社记者" not in direct.content and "摄" not in direct.content.split("\n")[-1]
    # 剔除图片说明后只剩 93 字，低于 120 阈值：直接调用也必须降为 TOO_SHORT（旧行为是 OK）
    assert direct.content_status == "TOO_SHORT" and direct.ok is False


@pytest.mark.parametrize("credit", [
    "新华社记者 测某 摄",
    "（责任编辑：测某）",
    f"（责任编辑：测某 {EDITOR_NUM}）",
])
def test_direct_call_drops_credit_lines_constructed(credit):
    f = cctv.extract_cctv_news_article(_page(paras=(credit, P1, P2, P3)),
                                       source=_jsonp_src(), min_length=120)
    assert f.content_status == "OK"
    assert credit not in f.content and EDITOR_NUM not in f.content
    assert P1 in f.content


def test_direct_call_time_line_positive():
    f = cctv.extract_cctv_news_article(_page(time_line=INFO_LINE), source=_jsonp_src(),
                                       min_length=120)
    assert f.published_at == "2026-11-22T03:06:25+08:00"
    assert f.published_at_status == "OK" and f.published_at_source == "page_regex"


def test_direct_call_meta_pubdate_positive():
    head = '<meta name="pubdate" content="2026-11-22 01:02:03">'
    f = cctv.extract_cctv_news_article(_page(time_line="", head=head), source=_jsonp_src(),
                                       min_length=120)
    assert f.published_at == "2026-11-22T01:02:03+08:00" and f.published_at_status == "OK"


def test_direct_call_body_date_not_taken_as_published_at():
    """负对照：正文里的日期不是发布时间。旧的直接调用会让通用抽取器猜出这个日期。"""
    f = cctv.extract_cctv_news_article(_page(time_line="", paras=(BODY_DATE, P2, P3)),
                                       source=_jsonp_src(), min_length=120)
    assert BODY_DATE[:10] in f.content                      # 正文确实含该日期
    assert f.published_at == "" and f.published_at_status == "MISSING"


@pytest.mark.parametrize("time_line, extra", [
    ("", "<script>var pubtime = '2026-11-20 09:00:00';</script>"),         # 脚本变量里的日期
    ('<div class="info">来源：央视新闻 | 2026年11月22日</div>', ""),         # 只有日期，无时刻
    ('<div class="info">2026-11-22 03:06:25</div>'
     '<div class="info1">2026-11-21 08:00:00</div>', ""),                 # 时间行互相矛盾
])
def test_direct_call_non_time_line_dates_give_missing(time_line, extra):
    f = cctv.extract_cctv_news_article(_page(time_line=time_line, extra=extra),
                                       source=_jsonp_src(), min_length=120)
    assert f.published_at == "" and f.published_at_status == "MISSING"


def test_extract_detail_jsonp_branch_not_processed_twice():
    """服务层入口的 JSONP 分支直接返回导出函数的结果，不重复收尾（结果逐字段一致）。"""
    html = _page(paras=(f"（责任编辑：测某 {EDITOR_NUM}）", P1, P2, P3))
    a = cctv.extract_cctv_news_article(html, source=_jsonp_src(), min_length=120)
    b = cctv.extract_detail(html, source=_jsonp_src(), min_length=120)
    assert _view(a) == _view(b)
