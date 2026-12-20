"""央视网列表适配器（草案）离线夹具测试。

依据 ``qa-cloud-migrate/cctv-douyin-sources.md`` D.4 / D.5。全部离线，不联网；
下面的 HTML/JSONP 是按报告描述的页面结构**人工构造**的夹具，正文与数字仅为测试
构造，不是真实稿件。

覆盖：JSONP 合法包裹 / 缺 list / 频道白名单；contentdate 正文抽取不含导航与脚本、
视频占位剔除后 TOO_SHORT；体育 ARTI 取正文、VIDE 排除；发布时间取不到记 MISSING
（不得用采集时间或列表 focus_date 填充）；域名白名单（列表与跳转后）；限流复用
``min_interval_seconds``；KNOWN 来源正文数字不进入事实白名单（含 APPROVED 正对照）。
"""
from __future__ import annotations

import pytest

from content_quality import fact_checker, source_registry as sr
from ttauto.collector import cctv
from ttauto.collector.errors import SourceFetchError, SourceParseError
from ttauto.collector.http import HttpResult
from ttauto.collector.news import (
    CONTENT_OK,
    CONTENT_TOO_SHORT,
    CONTENT_UNAVAILABLE,
    PUB_MISSING,
    PUB_OK,
    NewsCollectorService,
    NewsFeedError,
    extract_article,
)
from ttauto.config import NewsSourceConfig

JSONP_TECH = "https://news.cctv.com/2019/07/gaiban/cmsdatainterface/page/tech_1.jsonp?cb=tech"
SPORTS_LIST = "https://sports.cctv.com/scrollnews/index.shtml"
NEWS_ART = "https://news.cctv.com/2026/11/22/ARTIabc123TestTech261122.shtml"
NEWS_ART2 = "https://news.cctv.com/2026/11/22/ARTIdef456TestTech261122.shtml"
SPORTS_ART = "https://sports.cctv.com/2026/11/21/ARTIqwe789TestSport261121.shtml"
SPORTS_VIDE = "https://sports.cctv.com/2026/11/21/VIDEzxc000TestSport261121.shtml"

BODY_P1 = "测试构造段落一：本次活动共有 3721 名志愿者参与现场服务，组织方表示运行平稳有序。"
BODY_P2 = "测试构造段落二：主办方介绍，活动累计接待观众 58 万人次，覆盖多个城市的社区站点。"
BODY_P3 = "测试构造段落三：相关负责人表示，后续将继续完善服务流程，提升群众参与体验与满意度。"


def _src(name="cctv_tech", adapter=cctv.ADAPTER_CCTV_JSONP, url=JSONP_TECH,
         domains=("news.cctv.com",), xpath=(), approval="SOURCE_KNOWN",
         approved_by="", basis="", checked_at=""):
    return NewsSourceConfig(
        name=name, adapter=adapter, url=url, enabled=False,
        source_name="央视网·科技", domains=domains, content_xpath=xpath,
        published_at_source="page_meta",
        approval_status=approval, approved_by=approved_by,
        approval_basis=basis, checked_at=checked_at, source_type="state_media",
    )


def _sports_src(**kw):
    kw.setdefault("name", "cctv_sports")
    kw.setdefault("url", SPORTS_LIST)
    return _src(adapter=cctv.ADAPTER_CCTV_SPORTS,
                domains=("sports.cctv.com",),
                xpath=("//div[@id='content_area']",), **kw)


def _jsonp(rows, cb="tech"):
    import json
    return f"{cb}({json.dumps({'data': {'total': 248, 'list': rows}}, ensure_ascii=False)});".encode()


def _row(title, url, focus="2026-11-22 02:20:44"):
    return {"id": "x", "title": title, "url": url, "focus_date": focus, "brief": "摘要"}


def _news_page(paras=(BODY_P1, BODY_P2, BODY_P3), *, time_line=True, video=False):
    body = "".join(f"<p>{p}</p>" for p in paras)
    if video:
        body = ("[!--begin:htmlVideoCode--]<div>视频播放器 2026 版本 9999</div>"
                "[!--end:htmlVideoCode--]" + body)
    body_js = body.replace("'", "\\'")
    info = ('<div class="info1">来源：央视新闻客户端 | 2026年11月22日 03:06:25</div>'
            if time_line else '<div class="brief">编辑：测试</div>')
    return f"""<html><head><title>测试稿件_央视网(cctv.com)</title></head><body>
<div class="content_nav">首页 导航 栏目 热点 第 12 期 联系电话 400-800-0000</div>
<div class="content_box"><h1>测试稿件</h1>{info}
<div id="content_area"></div>
<script>var subtitle = ''; var contentdate = '{body_js}'; var pv = 777888;</script>
</div></body></html>"""


def _sports_page(time_line=True):
    info = ('<div class="info">来源：央视网 | 2026年11月21日 18:24:25</div>'
            if time_line else "")
    paras = "".join(f"<p>{p}</p>" for p in (BODY_P1, BODY_P2, BODY_P3))
    return f"""<html><head><title>皮划艇测试稿_体育_央视网</title></head><body>
<div class="nav">体育 首页</div><h1>皮划艇测试稿</h1>{info}
<div id="content_area">{paras}</div></body></html>"""


def _sports_list_html():
    return f"""<html><body><ul>
<li><a href="{SPORTS_ART}">2026中国皮划艇马拉松测试稿</a></li>
<li><a href="{SPORTS_VIDE}">[视频]德甲集锦测试</a></li>
<li><a href="/2026/11/21/VIDEaaa111TestSport261121.shtml">[视频]相对路径集锦</a></li>
<li><a href="https://news.cctv.com/2026/11/21/ARTIoffhost1Test261121.shtml">非体育主机</a></li>
<li><a href="https://sports.cctv.com/program/rss/02/03/index.xml">旧 RSS</a></li>
</ul></body></html>""".encode()


def _resp(url, body, status=200, final=""):
    if isinstance(body, str):
        body = body.encode("utf-8")
    return HttpResult(url=url, status=status, content_type="text/html; charset=utf-8",
                      body=body, elapsed_seconds=0.01, final_url=final)


class _RouteHttp:
    def __init__(self, routes):
        self.routes = dict(routes)
        self.urls = []

    # 夹具适配（启用前加固）：央视路径要求客户端支持 allow_redirects=False，
    # 不支持即失败关闭；这里只补参数，路由与断言不变
    def get(self, url, *, headers=None, referer=None, allow_error_status=False,  # noqa: ARG002
            allow_redirects=True):  # noqa: ARG002
        self.urls.append(url)
        val = self.routes.get(url)
        if val is None:
            raise SourceFetchError(f"未配置路由：{url}")
        return val


def _service(http, sleeps=None, interval=1.5):
    sleeps = [] if sleeps is None else sleeps
    return NewsCollectorService(http=http, min_content_length=120,
                                min_interval_seconds=interval, sleeper=sleeps.append)


# ====================================================================== JSONP 列表
def test_jsonp_parse_keeps_whitelisted_and_focus_date_only_as_trace():
    rows = [_row("科技测试稿一", NEWS_ART),
            _row("教育交叉稿", "https://people.cctv.com/2026/11/22/ARTIppl.shtml"),
            _row("旧 RSS", "https://news.cctv.com/program/rss/02/06/index.xml"),
            _row("", NEWS_ART2)]
    entries = cctv.parse_cctv_jsonp(_jsonp(rows), source=_src(), feed_url=JSONP_TECH)
    assert [e.link for e in entries] == [NEWS_ART]
    assert entries[0].list_time_raw == "2026-11-22 02:20:44"
    assert entries[0].pub_date_raw == ""          # focus_date 不得冒充原文时间
    assert entries[0].published_at == ""


@pytest.mark.parametrize("body", [
    b'tech({"data": {"total": 248}});',              # 缺 list
    b'tech({"data": {"total": 248, "list": []}});',  # 空 list
    b'<html>error page</html>',                       # 不是 JSONP
    b'tech({not json});',
])
def test_jsonp_invalid_shapes_fail_closed(body):
    with pytest.raises(SourceParseError):
        cctv.parse_cctv_jsonp(body, source=_src(), feed_url=JSONP_TECH)


def test_jsonp_all_rows_off_whitelist_fail_closed():
    rows = [_row("外站", "https://people.cctv.com/2026/11/22/ARTIppl.shtml")]
    with pytest.raises(SourceParseError):
        cctv.parse_cctv_jsonp(_jsonp(rows), source=_src(), feed_url=JSONP_TECH)


@pytest.mark.parametrize("ctype", ["tech", "ent", "society"])
def test_jsonp_allowed_channels(ctype):
    url = f"https://news.cctv.com/2019/07/gaiban/cmsdatainterface/page/{ctype}_1.jsonp?cb={ctype}"
    cctv.check_list_url(_src(url=url))


@pytest.mark.parametrize("url", [
    "https://news.cctv.com/2019/07/gaiban/cmsdatainterface/page/china_1.jsonp?cb=china",
    "https://news.cctv.com/2019/07/gaiban/cmsdatainterface/page/news_1.jsonp?cb=news",
    "https://news.cctv.com/2019/07/gaiban/cmsdatainterface/page/world_1.jsonp",
    "https://news.cctv.com/2019/07/gaiban/cmsdatainterface/page/life_1.jsonp",
    "https://www.cctv.com/program/rss/02/03/index.xml",
    "https://www.cctv.com/rss/01/index.xml",
    "https://news.cctv.com/tech/index.shtml",
])
def test_jsonp_unapproved_or_robots_entry_never_requested(url):
    http = _RouteHttp({})
    res = _service(http).collect([_src(url=url)], limit=5)
    assert http.urls == []                          # 一次请求都不发
    assert res.items == []
    assert res.outcomes[0].ok is False
    assert res.outcomes[0].error_type == "NewsFeedError"


# ====================================================================== contentdate 正文
def test_contentdate_body_without_nav_or_script():
    fetch = cctv.extract_cctv_news_article(_news_page(), source=_src(), min_length=120)
    assert fetch.content_status == CONTENT_OK and fetch.ok
    assert fetch.extractor == cctv.CONTENTDATE_EXTRACTOR
    assert fetch.content.split("\n") == [BODY_P1, BODY_P2, BODY_P3]
    for bad in ("var ", "subtitle", "contentdate", "导航", "400-800", "777888", "<p>"):
        assert bad not in fetch.content
    assert len(fetch.content_sha256) == 64


def test_broad_content_xpath_is_false_success_counterexample():
    """反例：宽泛 XPath 表面成功，却吞进导航/脚本——所以央视新闻频道禁止用它。"""
    broad = extract_article(_news_page(),
                            source=_src(xpath=("//div[contains(@class,'content')]",)),
                            min_length=10)
    assert broad.content_status == CONTENT_OK
    assert "导航" in broad.content or "var " in broad.content
    # 适配器即使被配置了宽泛 XPath 也不用它
    fetch = cctv.extract_cctv_news_article(
        _news_page(), source=_src(xpath=("//div[contains(@class,'content')]",)),
        min_length=120)
    assert "导航" not in fetch.content and "var " not in fetch.content


def test_static_content_area_empty_and_no_contentdate_is_unavailable():
    html = _news_page().replace("var contentdate", "var other")
    fetch = cctv.extract_cctv_news_article(html, source=_src(), min_length=120)
    assert fetch.content_status == CONTENT_UNAVAILABLE and not fetch.ok
    assert fetch.content == "" and fetch.content_sha256 == ""


def test_video_placeholder_stripped_then_too_short():
    fetch = cctv.extract_cctv_news_article(
        _news_page(paras=("测试构造短讯：今天下午举行了一场视频连线活动，现场气氛热烈。",),
                   video=True),
        source=_src(), min_length=120)
    assert "视频播放器" not in fetch.content and "9999" not in fetch.content
    assert fetch.content_status == CONTENT_TOO_SHORT and not fetch.ok


# ====================================================================== 体育列表
def test_sports_list_only_arti_vide_excluded():
    entries = cctv.parse_cctv_sports_list(_sports_list_html(), source=_sports_src(),
                                          feed_url=SPORTS_LIST)
    links = [e.link for e in entries]
    assert links == [SPORTS_ART]
    assert not any("VIDE" in l for l in links)


def test_sports_list_with_only_vide_fails_closed():
    html = f'<html><body><a href="{SPORTS_VIDE}">[视频]集锦</a></body></html>'.encode()
    with pytest.raises(SourceParseError):
        cctv.parse_cctv_sports_list(html, source=_sports_src(), feed_url=SPORTS_LIST)


def test_sports_list_entry_other_host_rejected():
    with pytest.raises(NewsFeedError):
        cctv.check_list_url(_sports_src(url="https://news.cctv.com/sports/index.shtml"))


def test_sports_detail_content_area_and_page_time_with_tz():
    fetch = cctv.extract_detail(_sports_page(), source=_sports_src(), min_length=120)
    assert fetch.content_status == CONTENT_OK
    assert fetch.extractor == "xpath://div[@id='content_area']"
    assert fetch.published_at_status == PUB_OK
    assert fetch.published_at.startswith("2026-11-21T18:24")
    assert fetch.published_at.endswith("+08:00")


# ====================================================================== 服务层
def test_service_jsonp_end_to_end_rate_limit_and_missing_time():
    rows = [_row("科技测试稿一", NEWS_ART), _row("科技测试稿二", NEWS_ART2)]
    http = _RouteHttp({
        JSONP_TECH: _resp(JSONP_TECH, _jsonp(rows)),
        NEWS_ART: _resp(NEWS_ART, _news_page()),
        NEWS_ART2: _resp(NEWS_ART2, _news_page(time_line=False)),
    })
    sleeps = []
    res = _service(http, sleeps).collect([_src()], limit=5)
    assert http.urls == [JSONP_TECH, NEWS_ART, NEWS_ART2]
    assert sleeps == [1.5, 1.5]                     # 每条详情前都等 min_interval_seconds
    a, b = res.items
    assert a.fetch.content_status == CONTENT_OK
    assert a.fetch.published_at_status == PUB_OK
    assert a.news_block()["list_time_raw"] == "2026-11-22 02:20:44"
    # 取不到页面时间：MISSING，不用采集时间，也不用列表 focus_date
    assert b.fetch.published_at_status == PUB_MISSING
    assert b.published_at is None
    nb = b.news_block()
    assert nb["published_at"] is None and nb["published_at_status"] == PUB_MISSING
    assert nb["collected_at"] and nb["published_at"] != nb["collected_at"]


def test_service_redirect_off_whitelist_is_unavailable():
    rows = [_row("科技测试稿一", NEWS_ART)]
    http = _RouteHttp({
        JSONP_TECH: _resp(JSONP_TECH, _jsonp(rows)),
        NEWS_ART: _resp(NEWS_ART, _news_page(), final="https://evil.example.com/a.shtml"),
    })
    item = _service(http).collect([_src()], limit=5).items[0]
    assert item.fetch.content_status == CONTENT_UNAVAILABLE
    assert item.fetch.error_type == "DomainNotAllowed"
    assert item.fetch.content == "" and item.fetch.content_sha256 == ""


def test_service_sports_redirect_to_vide_not_counted_as_body():
    http = _RouteHttp({
        SPORTS_LIST: _resp(SPORTS_LIST, _sports_list_html()),
        SPORTS_ART: _resp(SPORTS_ART, _sports_page(), final=SPORTS_VIDE),
    })
    res = _service(http).collect([_sports_src()], limit=5)
    assert http.urls == [SPORTS_LIST, SPORTS_ART]
    item = res.items[0]
    assert item.fetch.content_status == CONTENT_UNAVAILABLE
    assert item.fetch.error_type == "NotTextArticle"


def test_empty_domains_rejects_everything():
    rows = [_row("科技测试稿一", NEWS_ART)]
    with pytest.raises(SourceParseError):
        cctv.parse_cctv_jsonp(_jsonp(rows), source=_src(domains=()), feed_url=JSONP_TECH)


# ====================================================================== 事实白名单
def _topic_from_item(item):
    payload = item.to_payload()
    return {
        "title": payload["title"], "source": payload["source"],
        "adapter_key": payload["adapter_key"], "source_url": payload["source_url"],
        "hot_value": None, "rank": None, "collected_at": payload["collected_at"],
        "extra": payload["extra"], "merged_sources": [], "news": payload["news"],
    }


def _collected_item():
    rows = [_row("科技测试稿一", NEWS_ART, focus="2026-11-22 02:20:44")]
    http = _RouteHttp({JSONP_TECH: _resp(JSONP_TECH, _jsonp(rows)),
                       NEWS_ART: _resp(NEWS_ART, _news_page())})
    item = _service(http).collect([_src()], limit=5).items[0]
    assert item.fetch.content_status == CONTENT_OK
    assert item.fetch.published_at_status == PUB_OK
    return item


def test_known_source_body_numbers_not_in_fact_whitelist(monkeypatch):
    # 冻结采集时间：allowed_numbers 会扫描 collected_at，「58」可能与正文数字撞车
    monkeypatch.setattr("ttauto.collector.news.now_iso",
                        lambda tz=None: "2026-11-22T03:06:25+08:00")
    topic = _topic_from_item(_collected_item())
    reg = sr.build_registry([_src()])
    assert reg["cctv_tech"]["approval_status"] == "SOURCE_KNOWN"
    with sr.override_registry(reg):
        ok, _reason = sr.body_usable_as_evidence(topic)
        evidence = fact_checker.build_evidence_text(topic)
        nums = fact_checker.allowed_numbers(evidence)
    assert ok is False
    for n in ("3721", "58"):
        assert n not in nums
    # 列表 focus_date 只在 news 块留痕，不得经载荷 extra 进入证据文本
    assert "02:20:44" not in evidence


def test_approved_registry_positive_control_numbers_enter():
    """正对照：同一条若已批准，数字会进入——证明上一条不是空断言。"""
    topic = _topic_from_item(_collected_item())
    reg = sr.build_registry([_src(approval="SOURCE_APPROVED", approved_by="测试构造",
                                  basis="测试构造的批准依据，仅用于正对照。",
                                  checked_at="2026-11-01")])
    with sr.override_registry(reg):
        ok, _reason = sr.body_usable_as_evidence(topic)
        nums = fact_checker.allowed_numbers(fact_checker.build_evidence_text(topic))
    assert ok is True
    assert "3721" in nums
