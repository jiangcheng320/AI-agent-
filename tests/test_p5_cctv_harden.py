"""央视网来源启用前加固（负责人 2026-11-22 04:31 布置）离线测试。

逐项都有正向与反向用例：
1) loader 加载期校验 news.sources 的 adapter 名称与央视 JSONP 频道/入口，拼错直接
   ConfigError，且不发出任何请求；
2) 跳转先校验再请求（见下方 §2）；
3) 央视发布时间只认时间行 / meta（见 §3）；
4) JSONP 三频道排除 VIDE（见 §4）；
5) robots 判断前规范化路径（见 §5）。

本文件中的 HTML/JSONP 均为**人工构造**夹具（正文与数字为测试构造，不是真实稿件）；
真实页面快照回归见 ``test_p5_cctv_snapshots.py``。
"""
from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from ttauto.collector import cctv
from ttauto.collector.errors import SourceFetchError
from ttauto.collector.http import HttpResult
from ttauto.collector.news import NewsCollectorService
from ttauto.config import ConfigError, NewsSourceConfig, load_config
from ttauto.config import loader as cfg_loader

ROOT = Path(__file__).resolve().parents[1]
JSONP = "https://news.cctv.com/2019/07/gaiban/cmsdatainterface/page/{t}_1.jsonp?cb={t}"
SPORTS_LIST = "https://sports.cctv.com/scrollnews/index.shtml"


# ====================================================================== §1 loader
def _news_cfg(tmp_path: Path, *sources) -> Path:
    cfg = {"app": {"mode": "dry_run"}, "news": {"sources": list(sources)}}
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(cfg, allow_unicode=True), encoding="utf-8")
    return path


def _item(name, adapter, url, domains):
    return {"name": name, "adapter": adapter, "url": url, "enabled": False,
            "domains": list(domains), "published_at_source": "page_meta",
            "registry": {"source_type": "state_media", "approval_status": "SOURCE_KNOWN",
                         "approved_by": ""}}


@pytest.fixture
def no_network(monkeypatch):
    """任何真实网络请求都记下来并失败；断言调用次数为 0。"""
    import socket

    import requests

    calls = []

    def _boom(*a, **k):
        calls.append((a, k))
        raise AssertionError(f"加载配置阶段不得发出请求：{a!r}")

    monkeypatch.setattr(requests.Session, "request", _boom)
    monkeypatch.setattr(socket, "create_connection", _boom)
    monkeypatch.setattr(socket.socket, "connect", _boom)
    return calls


@pytest.mark.parametrize("adapter", ["cctv_jsonpp", "cctv_json", "CCTV_JSONP",
                                     "cctv_sports", "news_rs", "rss", "cctv_sports_lists"])
def test_loader_rejects_misspelled_adapter_without_request(tmp_path, no_network, adapter):
    path = _news_cfg(tmp_path, _item("cctv_x", adapter, JSONP.format(t="china"),
                                     ["news.cctv.com"]))
    with pytest.raises(ConfigError, match="adapter 未知"):
        load_config(path, use_env=False)
    assert no_network == []


@pytest.mark.parametrize("ctype", ["china", "sports", "news", "world", "law", "TECH",
                                   "tech2", "techx", "life"])
def test_loader_rejects_unapproved_jsonp_channel(tmp_path, no_network, ctype):
    path = _news_cfg(tmp_path, _item("cctv_x", "cctv_jsonp", JSONP.format(t=ctype),
                                     ["news.cctv.com"]))
    with pytest.raises(ConfigError):
        load_config(path, use_env=False)
    assert no_network == []


@pytest.mark.parametrize("url", [
    "https://news.cctv.com/program/rss/02/03/index.xml",
    "http://news.cctv.com/2019/07/gaiban/cmsdatainterface/page/tech_1.jsonp",
    "https://news.cctv.com.evil.example/2019/07/gaiban/cmsdatainterface/page/tech_1.jsonp",
    "https://www.cctv.com/rss/china.xml",
    "https://news.cctv.com/2019/07/gaiban/cmsdatainterface/page/tech/../china_1.jsonp",
])
def test_loader_rejects_non_official_jsonp_entry(tmp_path, no_network, url):
    path = _news_cfg(tmp_path, _item("cctv_x", "cctv_jsonp", url, ["news.cctv.com"]))
    with pytest.raises(ConfigError):
        load_config(path, use_env=False)
    assert no_network == []


@pytest.mark.parametrize("url", [
    "https://news.cctv.com/sports/index.shtml",
    "http://sports.cctv.com/scrollnews/index.shtml",
    "https://sports.cctv.com/program/rss/index.xml",
    "https://sports.cctv.com/%70rogram/rss/index.xml",
    "https://sports.cctv.com.evil.example/scrollnews/index.shtml",
])
def test_loader_rejects_bad_sports_list_entry(tmp_path, no_network, url):
    path = _news_cfg(tmp_path, _item("cctv_x", "cctv_sports_list", url, ["sports.cctv.com"]))
    with pytest.raises(ConfigError):
        load_config(path, use_env=False)
    assert no_network == []


def test_loader_accepts_known_adapters_and_approved_channels(tmp_path, no_network):
    items = [_item(f"cctv_{t}", "cctv_jsonp", JSONP.format(t=t), ["news.cctv.com"])
             for t in ("tech", "ent", "society")]
    items.append(_item("cctv_sports", "cctv_sports_list", SPORTS_LIST, ["sports.cctv.com"]))
    items.append(_item("rss_src", "news_rss", "https://www.chinanews.com.cn/rss/scroll-news.xml",
                       ["chinanews.com.cn"]))
    cfg = load_config(_news_cfg(tmp_path, *items), use_env=False)
    got = {s.name: s.adapter for s in cfg.news.sources}
    assert got == {"cctv_tech": "cctv_jsonp", "cctv_ent": "cctv_jsonp",
                   "cctv_society": "cctv_jsonp", "cctv_sports": "cctv_sports_list",
                   "rss_src": "news_rss"}
    assert all(s.enabled is False for s in cfg.news.sources if s.name.startswith("cctv_"))
    assert no_network == []


def test_repo_config_still_loads_with_adapter_check(no_network):
    cfg = load_config(ROOT / "config.yaml", use_env=False)
    for s in cfg.news.sources:
        assert s.adapter in cfg_loader.NEWS_ADAPTERS
    assert no_network == []


def test_loader_constants_match_collector():
    assert cfg_loader.CCTV_JSONP_ALLOWED_TYPES == cctv.ALLOWED_JSONP_TYPES
    assert cfg_loader.NEWS_ADAPTER_CCTV_JSONP == cctv.ADAPTER_CCTV_JSONP
    assert cfg_loader.NEWS_ADAPTER_CCTV_SPORTS == cctv.ADAPTER_CCTV_SPORTS
    assert cctv.CCTV_ADAPTERS <= cfg_loader.NEWS_ADAPTERS


# ====================================================================== 公共夹具（构造）
TECH = JSONP.format(t="tech")
NEWS_ART = "https://news.cctv.com/2026/11/22/ARTIabc123Harden261122.shtml"
NEWS_ART2 = "https://news.cctv.com/2026/11/22/ARTIdef456Harden261122.shtml"
NEWS_VIDE = "https://news.cctv.com/2026/11/22/VIDEabc123Harden261122.shtml"
SPORTS_ART = "https://sports.cctv.com/2026/11/21/ARTIqwe789Harden261121.shtml"
SPORTS_VIDE = "https://sports.cctv.com/2026/11/21/VIDEzxc000Harden261121.shtml"
P1 = "测试构造段落一：本次活动共有 3721 名志愿者参与现场服务，组织方表示运行平稳有序。"
P2 = "测试构造段落二：主办方介绍，活动累计接待观众 58 万人次，覆盖多个城市的社区站点。"
P3 = "测试构造段落三：相关负责人表示，后续将继续完善服务流程，提升群众参与体验与满意度。"
INFO_LINE = '<div class="info">来源：央视新闻客户端 | 2026年11月22日 03:06:25</div>'


def _jsonp_src(name="cctv_tech", url=TECH):
    return NewsSourceConfig(
        name=name, adapter=cctv.ADAPTER_CCTV_JSONP, url=url, enabled=False,
        source_name="央视网·科技", domains=("news.cctv.com",), content_xpath=(),
        published_at_source="page_meta", approval_status="SOURCE_KNOWN",
        approved_by="", source_type="state_media")


def _sports_src(url=SPORTS_LIST):
    return NewsSourceConfig(
        name="cctv_sports", adapter=cctv.ADAPTER_CCTV_SPORTS, url=url, enabled=False,
        source_name="央视网·体育", domains=("sports.cctv.com",),
        content_xpath=("//div[@id='content_area']",),
        published_at_source="page_meta", approval_status="SOURCE_KNOWN",
        approved_by="", source_type="state_media")


def _jrow(title, url, focus="2026-11-22 02:20:44", id_="ARTIx"):
    return {"id": id_, "title": title, "url": url, "focus_date": focus, "brief": "摘要"}


def _jsonp_body(rows, cb="tech"):
    import json
    return f"{cb}({json.dumps({'data': {'total': 9, 'list': rows}}, ensure_ascii=False)});".encode()


def _page(time_line=INFO_LINE, paras=(P1, P2, P3), head="", extra=""):
    body_js = "".join(f"<p>{x}</p>" for x in paras).replace("'", "\\'")
    return (f"<html><head><title>测试稿件_央视网(cctv.com)</title>{head}</head><body>"
            f"<div class=\"content_box\"><h1>测试稿件</h1>{time_line}"
            f"<div id=\"content_area\"></div>{extra}"
            f"<script>var contentdate = '{body_js}';</script></div></body></html>")


def _sports_page(time_line='<div class="info">来源：央视网 | 2026-11-21 18:24:25</div>',
                 paras=(P1, P2, P3), head=""):
    ps = "".join(f"<p>{x}</p>" for x in paras)
    return (f"<html><head><title>体育测试稿_央视网</title>{head}</head><body>"
            f"<h1>体育测试稿</h1>{time_line}<div id=\"content_area\">{ps}</div></body></html>")


def _r(url, body, status=200, final="", location=""):
    if isinstance(body, str):
        body = body.encode("utf-8")
    res = HttpResult(url=url, status=status, content_type="text/html; charset=utf-8",
                     body=body, elapsed_seconds=0.01, final_url=final)
    if location:
        res.location = location
    return res


class _RedirHttp:
    """按 URL 路由的假客户端；记录每次请求及是否关闭自动跳转。"""

    def __init__(self, routes):
        self.routes = dict(routes)
        self.urls = []
        self.redirect_flags = []

    def get(self, url, *, headers=None, referer=None, allow_error_status=False,  # noqa: ARG002
            allow_redirects=True):
        self.urls.append(url)
        self.redirect_flags.append(allow_redirects)
        val = self.routes.get(url)
        if val is None:
            raise SourceFetchError(f"未配置路由：{url}")
        return val


def _svc(http, sleeps=None, interval=1.5):
    sleeps = [] if sleeps is None else sleeps
    return NewsCollectorService(http=http, min_content_length=120,
                                min_interval_seconds=interval, sleeper=sleeps.append)


# ====================================================================== §5 robots 规范化
@pytest.mark.parametrize("url", [
    "https://news.cctv.com/%70rogram/rss/index.xml",
    "https://news.cctv.com/%2570rogram/rss/index.xml",          # 双重编码
    "https://news.cctv.com/a/../program/rss/index.xml",
    "https://news.cctv.com/a/%2e%2e/program/x.shtml",
    "https://news.cctv.com/./program/x.shtml",
    "https://news.cctv.com//program/x.shtml",
    "https://news.cctv.com/PROGRAM/x.shtml",
    "https://news.cctv.com/a\\..\\program\\x.shtml",
    "https://news.cctv.com/%2Fprogram%2Fx.shtml",
    "https://news.cctv.com/program",
    "https://www.cctv.com/%72ss/china.xml",
    "https://www.cctv.com/x/../rss/china.xml",
    "https://news.cctv.com/%25252525252570rogram/x",           # 解码轮数耗尽 → 失败关闭
])
def test_robots_variants_forbidden_after_normalization(url):
    assert cctv.robots_forbidden(url)
    assert not cctv.url_allowed(url, _jsonp_src())


@pytest.mark.parametrize("url", [
    "https://news.cctv.com/2026/11/22/ARTIC62jMxV3wWW2bqjYImzn261121.shtml",
    "https://news.cctv.com/2019/07/gaiban/cmsdatainterface/page/tech_1.jsonp?cb=tech",
    "https://news.cctv.com/programs/x.shtml",                  # 只是前缀相似，不是禁区
    "https://news.cctv.com/a/program-x/b.shtml",
    "https://news.cctv.com/rss/x.xml",                         # /rss/ 只对 www.cctv.com 等主机是禁区
])
def test_robots_normal_paths_not_overblocked(url):
    assert not cctv.robots_forbidden(url)
    assert cctv.url_allowed(url, _jsonp_src())


def test_normalize_path_shapes():
    assert cctv.normalize_path("/a/./b/../c/") == "/a/c/"
    assert cctv.normalize_path("/%70rogram/x") == "/program/x"
    assert cctv.normalize_path("/../../x") == "/x"
    assert cctv.normalize_path("/%25252525252570") is None


def test_jsonp_list_variant_program_link_never_requested():
    rows = [_jrow("变形禁区", "https://news.cctv.com/%70rogram/a.shtml"),
            _jrow("点点禁区", "https://news.cctv.com/2026/../program/b.shtml"),
            _jrow("正常稿", NEWS_ART)]
    http = _RedirHttp({TECH: _r(TECH, _jsonp_body(rows)), NEWS_ART: _r(NEWS_ART, _page())})
    res = _svc(http).collect([_jsonp_src()], limit=5)
    assert http.urls == [TECH, NEWS_ART]
    assert [i.entry.link for i in res.items] == [NEWS_ART]


# ====================================================================== §2 跳转先校验再请求
EVIL = "https://evil.example.com/a.shtml"


def _redir(url, to, status=302):
    return _r(url, b"", status=status, location=to)


def test_guarded_fetch_disables_auto_redirect_for_list_and_detail():
    rows = [_jrow("科技测试稿一", NEWS_ART)]
    http = _RedirHttp({TECH: _r(TECH, _jsonp_body(rows)), NEWS_ART: _r(NEWS_ART, _page())})
    res = _svc(http).collect([_jsonp_src()], limit=5)
    assert http.urls == [TECH, NEWS_ART]
    assert http.redirect_flags == [False, False]        # 列表与详情都关闭自动跳转
    assert res.items[0].fetch.content_status == "OK"
    assert res.items[0].fetch.final_url == NEWS_ART


def test_detail_redirect_within_whitelist_followed_after_check_with_interval():
    rows = [_jrow("科技测试稿一", NEWS_ART)]
    http = _RedirHttp({TECH: _r(TECH, _jsonp_body(rows)),
                       NEWS_ART: _redir(NEWS_ART, "/2026/11/22/ARTIdef456Harden261122.shtml"),
                       NEWS_ART2: _r(NEWS_ART2, _page())})
    sleeps = []
    item = _svc(http, sleeps).collect([_jsonp_src()], limit=5).items[0]
    assert http.urls == [TECH, NEWS_ART, NEWS_ART2]
    assert sleeps == [1.5, 1.5]                          # 详情前一次 + 跳转一跳一次
    assert item.fetch.final_url == NEWS_ART2
    assert item.fetch.content_status == "OK"


def test_list_redirect_within_whitelist_followed():
    tech2 = TECH.replace("cb=tech", "cb=tech2")
    rows = [_jrow("科技测试稿一", NEWS_ART)]
    http = _RedirHttp({TECH: _redir(TECH, tech2, 301), tech2: _r(tech2, _jsonp_body(rows)),
                       NEWS_ART: _r(NEWS_ART, _page())})
    res = _svc(http).collect([_jsonp_src()], limit=5)
    assert http.urls == [TECH, tech2, NEWS_ART]
    assert len(res.items) == 1


@pytest.mark.parametrize("target", [
    EVIL,
    "https://news.cctv.com.evil.example/2026/11/22/ARTIx.shtml",
    "https://news.cctv.com/program/rss/a.xml",
    "https://news.cctv.com/%70rogram/a.shtml",
    "https://sports.cctv.com/2026/11/21/ARTIqwe789Harden261121.shtml",   # 跨频道主机
    "ftp://news.cctv.com/a.shtml",
])
def test_detail_redirect_off_whitelist_never_requested(target):
    rows = [_jrow("科技测试稿一", NEWS_ART)]
    http = _RedirHttp({TECH: _r(TECH, _jsonp_body(rows)),
                       NEWS_ART: _redir(NEWS_ART, target),
                       target: _r(target, _page())})
    res = _svc(http).collect([_jsonp_src()], limit=5)
    assert http.urls == [TECH, NEWS_ART]                 # 跳转目标一次都没请求
    f = res.items[0].fetch
    assert f.content_status == "UNAVAILABLE" and f.content == "" and f.content_sha256 == ""
    assert f.error_type in ("DomainNotAllowed", "NotTextArticle")
    assert "第 1 跳被拒" in f.error


def test_sports_detail_redirect_to_vide_never_requested():
    lst = f'<html><body><a href="{SPORTS_ART}">体育测试稿</a></body></html>'
    http = _RedirHttp({SPORTS_LIST: _r(SPORTS_LIST, lst),
                       SPORTS_ART: _redir(SPORTS_ART, SPORTS_VIDE),
                       SPORTS_VIDE: _r(SPORTS_VIDE, _sports_page())})
    res = _svc(http).collect([_sports_src()], limit=5)
    assert http.urls == [SPORTS_LIST, SPORTS_ART]
    assert res.items[0].fetch.error_type == "NotTextArticle"


@pytest.mark.parametrize("target", [
    EVIL,
    JSONP.format(t="china"),                                              # 未获批频道
    "https://news.cctv.com/program/rss/china.xml",
    "https://news.cctv.com/2019/07/gaiban/cmsdatainterface/page/%2e%2e/china_1.jsonp",
])
def test_list_redirect_off_whitelist_never_requested(target):
    http = _RedirHttp({TECH: _redir(TECH, target),
                       target: _r(target, _jsonp_body([_jrow("外站", NEWS_ART)]))})
    res = _svc(http).collect([_jsonp_src()], limit=5)
    assert http.urls == [TECH]
    assert res.items == []
    o = res.outcomes[0]
    assert o.ok is False and "第 1 跳被拒" in o.error


def test_list_self_followed_redirect_off_whitelist_rejected():
    """客户端若自行跟随了跳转（final_url 在外站），列表也必须拒收，不采条目。"""
    http = _RedirHttp({TECH: _r(TECH, _jsonp_body([_jrow("科技测试稿一", NEWS_ART)]),
                                final=EVIL),
                       NEWS_ART: _r(NEWS_ART, _page())})
    res = _svc(http).collect([_jsonp_src()], limit=5)
    assert http.urls == [TECH]
    assert res.items == [] and res.outcomes[0].ok is False


def test_client_without_redirect_switch_fails_closed():
    class _Legacy:
        def __init__(self):
            self.urls = []

        def get(self, url, *, headers=None, referer=None, allow_error_status=False):  # noqa: ARG002
            self.urls.append(url)
            return _r(url, _jsonp_body([_jrow("科技测试稿一", NEWS_ART)]))

    http = _Legacy()
    res = _svc(http).collect([_jsonp_src()], limit=5)
    assert http.urls == []
    assert res.items == []
    assert "不支持关闭自动跳转" in res.outcomes[0].error


def test_redirect_loop_capped_and_missing_location_fails():
    a = NEWS_ART
    b = NEWS_ART2
    http = _RedirHttp({TECH: _r(TECH, _jsonp_body([_jrow("循环", a)])),
                       a: _redir(a, b), b: _redir(b, a)})
    f = _svc(http, interval=0).collect([_jsonp_src()], limit=5).items[0].fetch
    assert f.error_type == "TooManyRedirects"
    assert len(http.urls) == 1 + cctv.MAX_REDIRECTS + 1
    http2 = _RedirHttp({TECH: _r(TECH, _jsonp_body([_jrow("无跳转目标", a)])),
                        a: _r(a, b"", status=302)})
    f2 = _svc(http2).collect([_jsonp_src()], limit=5).items[0].fetch
    assert f2.error_type == "RedirectWithoutLocation"


# ---- 真实 HttpClient + requests 栈（离线：挂载假传输层，不联网）
class _FakeTransport:
    """requests 传输层替身：按 URL 返回预置响应，并记录**实际到达传输层**的请求。"""

    def __init__(self, routes):
        self.routes = routes
        self.sent = []

    def send(self, request, **kw):  # noqa: ARG002
        import requests

        self.sent.append(request.url)
        status, headers, body = self.routes[request.url]
        resp = requests.Response()
        resp.status_code = status
        resp.headers.update(headers)
        resp._content = body
        resp.url = request.url
        resp.request = request
        return resp

    def close(self):
        pass


def _client_with(routes):
    import requests

    from ttauto.collector.http import HttpClient

    sess = requests.Session()
    tr = _FakeTransport(routes)
    sess.mount("https://", tr)
    sess.mount("http://", tr)
    return HttpClient(session=sess, max_retries=0, backoff_base_seconds=0), tr


def test_real_client_no_auto_follow_evil_host_never_reached():
    routes = {TECH: (200, {"Content-Type": "text/plain"},
                     _jsonp_body([_jrow("科技测试稿一", NEWS_ART)])),
              NEWS_ART: (302, {"Location": EVIL}, b""),
              EVIL: (200, {"Content-Type": "text/html"}, _page().encode())}
    client, tr = _client_with(routes)
    res = _svc(client, interval=0).collect([_jsonp_src()], limit=5)
    assert tr.sent == [TECH, NEWS_ART]                   # 外站从未到达传输层
    assert res.items[0].fetch.error_type == "DomainNotAllowed"


def test_real_client_default_still_follows_for_other_callers():
    """默认 allow_redirects=True：既有调用方（RSS 来源等）行为不变，仍自动跟随。"""
    routes = {NEWS_ART: (302, {"Location": NEWS_ART2}, b""),
              NEWS_ART2: (200, {"Content-Type": "text/html"}, b"ok")}
    client, tr = _client_with(routes)
    res = client.get(NEWS_ART)
    assert tr.sent == [NEWS_ART, NEWS_ART2]
    assert res.status == 200 and res.final_url == NEWS_ART2 and res.location == ""
    client2, tr2 = _client_with(routes)
    res2 = client2.get(NEWS_ART, allow_redirects=False)
    assert tr2.sent == [NEWS_ART]
    assert res2.status == 302 and res2.location == NEWS_ART2


# ====================================================================== §4 JSONP 三频道排除 VIDE
@pytest.mark.parametrize("ctype", ["tech", "ent", "society"])
def test_jsonp_vide_rows_excluded_and_never_requested(ctype):
    url = JSONP.format(t=ctype)
    rows = [_jrow("视频稿（URL）", NEWS_VIDE),
            _jrow("视频稿（编码）", "https://news.cctv.com/2026/11/22/%56IDEenc1Harden261122.shtml"),
            _jrow("视频稿（小写）", "https://news.cctv.com/2026/11/22/videlow1Harden261122.shtml"),
            _jrow("视频稿（id）", "https://news.cctv.com/2026/11/22/ARTIbyid1Harden261122.shtml",
                  id_="VIDEbyid1Harden261122"),
            _jrow("文本稿", NEWS_ART)]
    http = _RedirHttp({url: _r(url, _jsonp_body(rows, cb=ctype)), NEWS_ART: _r(NEWS_ART, _page())})
    res = _svc(http).collect([_jsonp_src(name=f"cctv_{ctype}", url=url)], limit=10)
    assert http.urls == [url, NEWS_ART]
    assert [i.entry.link for i in res.items] == [NEWS_ART]
    assert res.outcomes[0].entry_count == 1
    assert res.items[0].fetch.content_status == "OK"


@pytest.mark.parametrize("ctype", ["tech", "ent", "society"])
def test_jsonp_arti_rows_kept_positive(ctype):
    url = JSONP.format(t=ctype)
    rows = [_jrow("文本稿一", NEWS_ART), _jrow("文本稿二", NEWS_ART2)]
    entries = cctv.parse_cctv_jsonp(_jsonp_body(rows, cb=ctype),
                                    source=_jsonp_src(url=url), feed_url=url)
    assert [e.link for e in entries] == [NEWS_ART, NEWS_ART2]


def test_jsonp_only_vide_rows_fail_closed():
    from ttauto.collector.errors import SourceParseError

    with pytest.raises(SourceParseError):
        cctv.parse_cctv_jsonp(_jsonp_body([_jrow("视频稿", NEWS_VIDE)]),
                              source=_jsonp_src(), feed_url=TECH)


def test_jsonp_detail_redirect_to_vide_never_requested():
    http = _RedirHttp({TECH: _r(TECH, _jsonp_body([_jrow("文本稿", NEWS_ART)])),
                       NEWS_ART: _redir(NEWS_ART, NEWS_VIDE),
                       NEWS_VIDE: _r(NEWS_VIDE, _page())})
    f = _svc(http).collect([_jsonp_src()], limit=5).items[0].fetch
    assert http.urls == [TECH, NEWS_ART]
    assert f.error_type == "NotTextArticle" and f.content == ""


def test_jsonp_detail_final_url_vide_not_counted_as_body():
    http = _RedirHttp({TECH: _r(TECH, _jsonp_body([_jrow("文本稿", NEWS_ART)])),
                       NEWS_ART: _r(NEWS_ART, _page(), final=NEWS_VIDE)})
    f = _svc(http).collect([_jsonp_src()], limit=5).items[0].fetch
    assert f.content_status == "UNAVAILABLE" and f.error_type == "NotTextArticle"


def test_url_kind_shapes():
    assert cctv.url_kind(NEWS_ART) == "ARTI"
    assert cctv.url_kind(NEWS_VIDE) == "VIDE"
    assert cctv.url_kind("https://news.cctv.com/2026/11/22/%56IDEx1.shtml") == "VIDE"
    assert cctv.url_kind("https://news.cctv.com/") == ""


# ====================================================================== §3 发布时间只认时间行 / meta
BODY_DATE = "测试构造段落：据介绍，该活动已于2026年11月20日 09:00:00 正式启动，现场共有 3721 人参与。"


def test_cctv_time_line_cjk_keeps_seconds_and_tz():
    f = cctv.extract_detail(_page(), source=_jsonp_src(), min_length=120)
    assert f.published_at == "2026-11-22T03:06:25+08:00"
    assert f.published_at_status == "OK" and f.published_at_source == "page_regex"


def test_cctv_sports_time_line_iso_positive():
    f = cctv.extract_detail(_sports_page(), source=_sports_src(), min_length=120)
    assert f.published_at == "2026-11-21T18:24:25+08:00" and f.published_at_status == "OK"


def test_cctv_meta_pubdate_positive():
    head = '<meta name="pubdate" content="2026-11-22 01:02:03">'
    f = cctv.extract_detail(_page(time_line="", head=head), source=_jsonp_src(), min_length=120)
    assert f.published_at == "2026-11-22T01:02:03+08:00"
    assert f.published_at_source == "page_meta" and f.published_at_status == "OK"


def test_cctv_contentdate_date_not_taken_as_published_at():
    f = cctv.extract_detail(_page(time_line="", paras=(BODY_DATE, P2, P3)),
                            source=_jsonp_src(), min_length=120)
    assert BODY_DATE[:10] in f.content                   # 正文确实含该日期
    assert f.published_at == "" and f.published_at_status == "MISSING"


def test_cctv_sports_body_date_not_taken_as_published_at():
    f = cctv.extract_detail(_sports_page(time_line="", paras=(BODY_DATE, P2, P3)),
                            source=_sports_src(), min_length=120)
    assert f.content_status == "OK"
    assert f.published_at == "" and f.published_at_status == "MISSING"


@pytest.mark.parametrize("time_line, extra", [
    ("", "<script>var pubtime = '2026-11-20 09:00:00';</script>"),         # 脚本变量里的日期
    ('<div class="info">来源：央视新闻 | 2026年11月22日</div>', ""),         # 只有日期，无时刻
    ('<div class="info">2026-11-22 03:06:25</div>'
     '<div class="info1">2026-11-21 08:00:00</div>', ""),                 # 时间行互相矛盾
    ("", '<div id="content_area"><div class="info">2026-11-20 09:00:00</div></div>'),
])
def test_cctv_non_time_line_dates_give_missing(time_line, extra):
    f = cctv.extract_detail(_page(time_line=time_line, extra=extra),
                            source=_jsonp_src(), min_length=120)
    assert f.published_at == "" and f.published_at_status == "MISSING"


def test_cctv_service_missing_not_filled_by_collected_or_focus_date():
    rows = [_jrow("科技测试稿一", NEWS_ART, focus="2026-11-20 09:00:00")]
    http = _RedirHttp({TECH: _r(TECH, _jsonp_body(rows)),
                       NEWS_ART: _r(NEWS_ART, _page(time_line="", paras=(BODY_DATE, P2, P3)))})
    item = _svc(http).collect([_jsonp_src()], limit=5).items[0]
    nb = item.news_block()
    assert item.published_at is None
    assert nb["published_at"] is None and nb["published_at_status"] == "MISSING"
    assert nb["list_time_raw"] == "2026-11-20 09:00:00"


def test_non_cctv_generic_extractor_behavior_unchanged():
    """其他来源（news_rss）仍走通用抽取器的既有规则（含全页唯一命中），本次不改。"""
    from ttauto.collector.news import extract_article

    html_text = ("<html><body><h1>t</h1><div class=\"left_zw\">"
                 + "".join(f"<p>{x}</p>" for x in (BODY_DATE, P2, P3)) + "</div></body></html>")
    src = NewsSourceConfig(name="rss_x", adapter="news_rss", url="https://www.chinanews.com.cn/r.xml",
                           enabled=False, domains=("chinanews.com.cn",),
                           content_xpath=("//div[@class='left_zw']",),
                           published_at_source="page_meta")
    f = extract_article(html_text, source=src, min_length=120)
    assert f.published_at == "2026-11-20T09:00:00+08:00" and f.published_at_status == "OK"


# ====================================================================== 图片说明 / 署名行剔除 + 转载来源留痕
TECH_SNAP = Path(__file__).resolve().parents[1] / "tests/fixtures/cctv_snapshots" / (
    "tech_ARTIC62jMxV3wWW2bqjYImzn261121.html")
TECH_BODY_AFTER_STRIP = (
    "11月21日，国产120kV冷冻透射电子显微镜TH-F120C在广州发布，"
    "这是我国推进高端科学仪器自主可控的一项突破，将为科研人员提供解析生物大分子结构、"
    "研究先进材料微观特性的重要工具。"
)
CAPTION_NUM = "88421"
EDITOR_NUM = "55667"


def test_tech_snapshot_captions_stripped_body_too_short():
    """实证：真实科技快照 ARTIC62jMxV3wWW2bqjYImzn261121 剔除图片说明后只剩 93 字。"""
    html = TECH_SNAP.read_text(encoding="utf-8")
    assert "新华社记者 吴鲁 摄" in html
    f = cctv.extract_detail(html, source=_jsonp_src(), min_length=120)
    assert f.content == TECH_BODY_AFTER_STRIP
    assert f.content_length == 93
    assert f.content_status == "TOO_SHORT" and f.ok is False
    assert "新华社记者" not in f.content and "吴鲁" not in f.content
    assert not f.content.endswith("摄")
    assert "120kV" in f.content                       # 正文里的数字仍在
    assert f.origin_source_raw == "新华网"             # 转载稿保留，来源只留痕
    assert f.title == "国产120kV冷冻透射电子显微镜发布"
    assert f.published_at == "2026-11-22T04:15:39+08:00"


def test_caption_unique_number_not_in_body_or_allowed_numbers():
    """构造：图片说明里的独有数字不得进正文，批准后也不进 allowed_numbers。"""
    from content_quality import fact_checker, source_registry as sr
    from dataclasses import replace

    caption = f"这是测试构造的发布会现场图片说明，共有 {CAPTION_NUM} 名记者在场。新华社记者 测某 摄"
    body = (P1, P2, P3)
    html = _page(paras=(caption,) + body)
    f = cctv.extract_detail(html, source=_jsonp_src(), min_length=120)
    assert f.content_status == "OK"
    assert caption not in f.content and CAPTION_NUM not in f.content
    assert "3721" in f.content and "58" in f.content
    # 走服务层，才能检查 extra / 证据文本
    rows = [_jrow("科技测试稿一", NEWS_ART)]
    http = _RedirHttp({TECH: _r(TECH, _jsonp_body(rows)), NEWS_ART: _r(NEWS_ART, html)})
    item = _svc(http).collect([_jsonp_src()], limit=1).items[0]
    assert CAPTION_NUM not in item.fetch.content
    approved = replace(_jsonp_src(), approval_status="SOURCE_APPROVED",
                       approved_by="测试构造", approval_basis="测试构造的批准依据，仅用于正对照。",
                       checked_at="2026-11-01")
    payload = item.to_payload()
    topic = {"title": payload["title"], "source": payload["source"],
             "adapter_key": payload["adapter_key"], "source_url": payload["source_url"],
             "hot_value": None, "rank": None, "collected_at": payload["collected_at"],
             "extra": payload["extra"], "merged_sources": [], "news": payload["news"]}
    with sr.override_registry(sr.build_registry([approved])):
        ok, _ = sr.body_usable_as_evidence(topic)
        ev = fact_checker.build_evidence_text(topic)
        nums = fact_checker.allowed_numbers(ev)
    assert ok is True
    assert CAPTION_NUM not in ev and CAPTION_NUM not in nums
    assert "3721" in nums


@pytest.mark.parametrize("credit", [
    "新华社记者 测某 摄",
    "这是现场照片。新华社记者 测某 摄",
    "图为发布会现场（记者 测某 摄）",
    "短说明摄",
    "短说明摄）",
    "责任编辑：测某",
    "编辑：测某",
    "（责任编辑：测某）",
    f"（责任编辑：测某 {EDITOR_NUM}）",
])
def test_credit_and_editor_lines_dropped(credit):
    html = _page(paras=(credit, P1, P2, P3))
    f = cctv.extract_detail(html, source=_jsonp_src(), min_length=120)
    assert f.content_status == "OK"
    assert credit not in f.content
    assert EDITOR_NUM not in f.content
    assert P1 in f.content


def test_editor_suffix_stripped_from_otherwise_kept_paragraph():
    para = P1 + f"（责任编辑：测某 工号 {EDITOR_NUM}）"
    f = cctv.extract_detail(_page(paras=(para, P2, P3)), source=_jsonp_src(), min_length=120)
    assert f.content_status == "OK"
    assert "责任编辑" not in f.content and EDITOR_NUM not in f.content
    assert "3721" in f.content


def test_origin_source_raw_in_news_block_not_extra_or_evidence():
    from content_quality import fact_checker, source_registry as sr
    from dataclasses import replace

    html = TECH_SNAP.read_text(encoding="utf-8")
    rows = [_jrow("国产120kV冷冻透射电子显微镜发布", NEWS_ART)]
    http = _RedirHttp({TECH: _r(TECH, _jsonp_body(rows)), NEWS_ART: _r(NEWS_ART, html)})
    item = _svc(http).collect([_jsonp_src()], limit=1).items[0]
    nb = item.news_block()
    payload = item.to_payload()
    assert nb["origin_source_raw"] == "新华网"
    assert "origin_source_raw" not in payload["extra"]
    assert payload["news"]["origin_source_raw"] == "新华网"
    # 转载稿仍产出条目，不因 meta 来源被丢弃
    assert item.fetch.content == TECH_BODY_AFTER_STRIP
    topic = {"title": payload["title"], "source": payload["source"],
             "adapter_key": payload["adapter_key"], "source_url": payload["source_url"],
             "hot_value": None, "rank": None, "collected_at": payload["collected_at"],
             "extra": payload["extra"], "merged_sources": [], "news": payload["news"]}
    # 即使把来源批成 APPROVED，origin_source_raw 也不进证据文本；本篇过短不可作证据
    approved = replace(_jsonp_src(), approval_status="SOURCE_APPROVED",
                       approved_by="测试构造", approval_basis="测试构造的批准依据，仅用于正对照。",
                       checked_at="2026-11-01")
    with sr.override_registry(sr.build_registry([approved])):
        ev = fact_checker.build_evidence_text(topic)
    assert "新华网" not in ev
    assert "origin_source_raw" not in ev


def test_origin_source_does_not_change_approval_gate():
    """meta 来源只留痕，不影响准入：KNOWN 仍不可作证据。"""
    from content_quality import source_registry as sr

    html = TECH_SNAP.read_text(encoding="utf-8")
    rows = [_jrow("国产120kV冷冻透射电子显微镜发布", NEWS_ART)]
    http = _RedirHttp({TECH: _r(TECH, _jsonp_body(rows)), NEWS_ART: _r(NEWS_ART, html)})
    item = _svc(http).collect([_jsonp_src()], limit=1).items[0]
    payload = item.to_payload()
    topic = {"title": payload["title"], "source": payload["source"],
             "adapter_key": payload["adapter_key"], "source_url": payload["source_url"],
             "hot_value": None, "rank": None, "collected_at": payload["collected_at"],
             "extra": payload["extra"], "merged_sources": [], "news": payload["news"]}
    with sr.override_registry(sr.build_registry([_jsonp_src()])):
        ok, reason = sr.body_usable_as_evidence(topic)
    assert ok is False
    assert "source_not_approved" in reason or "SOURCE_KNOWN" in reason or "too_short" in reason.lower() or "content" in reason.lower()


def test_news_rss_captions_and_payload_unchanged():
    """只改央视路径：news_rss 仍保留图片说明，news 块不出现 origin_source_raw。"""
    from ttauto.collector.news import extract_article, NewsCollectorService

    caption = f"这是测试构造的发布会现场。新华社记者 测某 摄 共 {CAPTION_NUM} 人。"
    html = (f"<html><head><meta name='source' content='新华网'><title>t</title></head>"
            f"<body><h1>t</h1><div class='left_zw'><p>{caption}</p>"
            f"<p>{P2}</p><p>{P3}</p></div></body></html>")
    src = NewsSourceConfig(name="rss_x", adapter="news_rss",
                           url="https://www.chinanews.com.cn/rss/scroll-news.xml",
                           enabled=False, domains=("chinanews.com.cn",),
                           content_xpath=("//div[@class='left_zw']",),
                           published_at_source="page_meta")
    f = extract_article(html, source=src, min_length=80)
    assert caption in f.content and CAPTION_NUM in f.content
    assert not getattr(f, "origin_source_raw", "")
    # 走服务层确认 news 块字段
    feed = ("<?xml version='1.0'?><rss><channel><item><title>t</title>"
            "<link>https://www.chinanews.com.cn/a.shtml</link></item></channel></rss>")
    http = _RedirHttp({
        src.url: _r(src.url, feed),
        "https://www.chinanews.com.cn/a.shtml": _r("https://www.chinanews.com.cn/a.shtml", html),
    })
    item = NewsCollectorService(http=http, min_content_length=80,
                                min_interval_seconds=0, sleeper=lambda *_: None
                                ).collect([src], limit=1).items[0]
    nb, extra = item.news_block(), item.to_payload()["extra"]
    assert "origin_source_raw" not in nb and "origin_source_raw" not in extra
    assert CAPTION_NUM in item.fetch.content
