"""央视网**真实页面快照**回归（离线）。

夹具来自 2026-11-22 04:33–04:35（Asia/Shanghai）云电脑直连抓取的真实页面，已剥离
图片/视频（清单与哈希见 ``fixtures/cctv_snapshots/MANIFEST.json``）。本文件里凡对快照
做了改动的用例，都在用例名或注释里标明「对真实快照的构造变形」。

注意：这里断言的是 2026-11-22 当时的页面结构；站方改版后快照需按同样流程重抓。
"""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

import pytest

from content_quality import fact_checker, source_registry as sr
from ttauto.collector import cctv
from ttauto.collector.errors import SourceFetchError, SourceParseError
from ttauto.collector.http import HttpResult
from ttauto.collector.news import NewsCollectorService
from ttauto.config import load_config

ROOT = Path(__file__).resolve().parents[1]
SNAP = ROOT / "tests" / "fixtures" / "cctv_snapshots"
MANIFEST = json.loads((SNAP / "MANIFEST.json").read_text(encoding="utf-8"))
BY_FILE = {f["fixture"]: f for f in MANIFEST["files"]}

SPORTS_A1 = "https://sports.cctv.com/2026/11/21/ARTILXbUQiDNkJj87cXh7QWA261121.shtml"
SPORTS_A2 = "https://sports.cctv.com/2026/11/21/ARTIywA8i9tIPdSCIhL8Z1sF261121.shtml"

#: 详情快照 → (来源, 抽取器, 发布时间(含秒), 标题, 正文长度, 正文状态)
#: 科技稿剔除「新华社记者 吴鲁 摄」图片说明后只剩 93 字，低于 120 阈值，记 TOO_SHORT。
DETAILS = {
    "sports_ARTILXbUQiDNkJj87cXh7QWA261121.html": (
        "cctv_sports", "xpath://div[@id='content_area']", "2026-11-21T18:24:25+08:00",
        "2026中国皮划艇马拉松公开赛总决赛在遂宁开赛", 627, "OK"),
    "sports_ARTIywA8i9tIPdSCIhL8Z1sF261121.html": (
        "cctv_sports", "xpath://div[@id='content_area']", "2026-11-21T16:55:29+08:00",
        "2026“凤凰杯”国际飞碟射击邀请赛在成都启幕", 504, "OK"),
    "tech_ARTIC62jMxV3wWW2bqjYImzn261121.html": (
        "cctv_tech", "script:contentdate", "2026-11-22T04:15:39+08:00",
        "国产120kV冷冻透射电子显微镜发布", 93, "TOO_SHORT"),
    "ent_ARTIDxoDYqgoPrVjEcNucTdc261121.html": (
        "cctv_ent", "script:contentdate", "2026-11-21T15:32:20+08:00",
        "2026中国电影节在菲律宾举办", 198, "OK"),
    "society_ARTIMBeMCGO4NundF6QVRbAM261122.html": (
        "cctv_society", "script:contentdate", "2026-11-22T03:06:25+08:00",
        "14日面试13日出结果？长安大学回应", 428, "OK"),
}
TECH_DETAIL = "tech_ARTIC62jMxV3wWW2bqjYImzn261121.html"
SOCIETY_DETAIL = "society_ARTIMBeMCGO4NundF6QVRbAM261122.html"
TECH_BODY_AFTER_STRIP = (
    "11月21日，国产120kV冷冻透射电子显微镜TH-F120C在广州发布，"
    "这是我国推进高端科学仪器自主可控的一项突破，将为科研人员提供解析生物大分子结构、"
    "研究先进材料微观特性的重要工具。"
)
LEAK_MARKERS = ("contentdate", "function", "var ", "<", "{", "}", "责任编辑", "javascript")


def _cfg_sources():
    return {s.name: s for s in load_config(ROOT / "config.yaml", use_env=False).news.sources}


def _snap(name) -> bytes:
    return (SNAP / name).read_bytes()


def _url_of(name):
    return BY_FILE[name]["url"]


class _SnapHttp:
    def __init__(self, routes):
        self.routes = routes
        self.urls = []
        self.redirect_flags = []

    def get(self, url, *, headers=None, referer=None, allow_error_status=False,  # noqa: ARG002
            allow_redirects=True):
        self.urls.append(url)
        self.redirect_flags.append(allow_redirects)
        if url not in self.routes:
            raise SourceFetchError(f"未配置路由：{url}")
        status, body, location = self.routes[url]
        res = HttpResult(url=url, status=status, content_type="text/html", body=body,
                         elapsed_seconds=0.01, final_url="")
        if location:
            res.location = location
        return res


def _svc(http, sleeps):
    return NewsCollectorService(http=http, min_content_length=120,
                                min_interval_seconds=2.0, sleeper=sleeps.append)


# ====================================================================== 快照本身
def test_manifest_hashes_match_and_media_stripped():
    assert len(MANIFEST["files"]) == 9
    for f in MANIFEST["files"]:
        b = _snap(f["fixture"])
        assert hashlib.sha256(b).hexdigest() == f["fixture_sha256"]
        assert len(b) == f["fixture_bytes"] and f["http_status"] == 200
        text = b.decode("utf-8")
        assert not re.search(r"<(img|video|audio|source|embed|object|picture)\b", text, re.I)
        assert not re.search(r"\.(jpe?g|png|gif|webp|mp4|m3u8|flv)\b", text, re.I)
        assert "base64," not in text


# ====================================================================== 列表
def test_real_sports_list_yields_arti_only_from_script_array():
    src = _cfg_sources()["cctv_sports"]
    entries = cctv.parse_list(_snap("sports_scrollnews.html"), source=src, feed_url=src.url)
    links = [e.link for e in entries]
    assert len(entries) == 52
    assert SPORTS_A1 in links and SPORTS_A2 in links
    assert all(cctv.url_kind(x) == "ARTI" for x in links)
    assert all(x.startswith("https://sports.cctv.com/") for x in links)
    assert len(set(links)) == len(links)
    first = entries[0]
    assert first.link == SPORTS_A1 and first.title == "2026中国皮划艇马拉松公开赛总决赛在遂宁开赛"
    assert first.list_time_raw == "2026-11-21" and first.pub_date_raw == ""


def test_real_sports_list_without_script_array_fails_closed():
    """对真实快照的构造变形：删掉 objcon01 脚本数组，只剩静态 VIDE 链接 → 失败关闭。"""
    text = _snap("sports_scrollnews.html").decode("utf-8")
    cut = re.sub(r"var objcon01 =\s*\[.*?\n\]", "var objcon01 = []", text, flags=re.S)
    assert cut != text and "ARTI" not in cut.split("var objcon01")[1][:50]
    src = _cfg_sources()["cctv_sports"]
    with pytest.raises(SourceParseError):
        cctv.parse_list(cut.encode("utf-8"), source=src, feed_url=src.url)


@pytest.mark.parametrize("ctype, n_rows, n_kept", [
    ("tech", 80, 78), ("ent", 80, 80), ("society", 80, 77)])
def test_real_jsonp_lists_whitelist_and_focus_date_trace(ctype, n_rows, n_kept):
    src = _cfg_sources()[f"cctv_{ctype}"]
    body = _snap(f"{ctype}_1.jsonp")
    raw = json.loads(re.match(r"^\s*\w+\((.*)\)\s*;?\s*$", body.decode(), re.S).group(1))
    rows = raw["data"]["list"]
    assert len(rows) == n_rows
    entries = cctv.parse_list(body, source=src, feed_url=src.url)
    assert len(entries) == n_kept                           # jingji/people 等外主机被白名单剔除
    assert all(e.link.startswith("https://news.cctv.com/") for e in entries)
    assert all(cctv.url_kind(e.link) == "ARTI" for e in entries)
    assert all(e.pub_date_raw == "" and re.match(r"^20\d\d-\d\d-\d\d \d\d:\d\d:\d\d$", e.list_time_raw)
               for e in entries)


def test_real_jsonp_row_turned_vide_is_excluded():
    """对真实快照的构造变形：把第一行改成 VIDE 视频页 → 该行被排除，其余不变。"""
    src = _cfg_sources()["cctv_tech"]
    text = _snap("tech_1.jsonp").decode("utf-8")
    first = "https://news.cctv.com/2026/11/22/ARTIC62jMxV3wWW2bqjYImzn261121.shtml"
    vide = first.replace("/ARTI", "/VIDE")
    mutated = text.replace(first, vide, 1).encode("utf-8")
    entries = cctv.parse_list(mutated, source=src, feed_url=src.url)
    assert len(entries) == 77
    assert vide not in [e.link for e in entries] and first not in [e.link for e in entries]


# ====================================================================== 详情
@pytest.mark.parametrize("name", sorted(DETAILS))
def test_real_detail_body_time_and_title(name):
    src_name, extractor, pub, title, length, status = DETAILS[name]
    src = _cfg_sources()[src_name]
    f = cctv.extract_detail(_snap(name).decode("utf-8"), source=src, min_length=120)
    assert f.content_status == status
    assert f.ok is (status == "OK")
    assert f.extractor == extractor
    assert f.content_length == length
    assert f.published_at == pub and f.published_at_status == "OK"
    assert f.title == title
    for bad in LEAK_MARKERS:
        assert bad not in f.content
    if name == TECH_DETAIL:
        assert f.content == TECH_BODY_AFTER_STRIP
        assert "新华社记者" not in f.content and not f.content.endswith("摄")
        assert f.origin_source_raw == "新华网"


@pytest.mark.parametrize("name", sorted(DETAILS))
def test_real_detail_without_time_line_is_missing(name):
    """对真实快照的构造变形：删掉 div.info / div.info1 时间行 → MISSING，不从正文/脚本猜。"""
    src = _cfg_sources()[DETAILS[name][0]]
    text = _snap(name).decode("utf-8")
    cut = re.sub(r'<div class="info1?">.*?</div>', "", text)
    assert cut != text
    f = cctv.extract_detail(cut, source=src, min_length=120)
    assert f.content_status == DETAILS[name][5]          # 正文状态不随时间行有无变化
    assert f.content
    assert f.published_at == "" and f.published_at_status == "MISSING"


# ====================================================================== 服务层端到端
def test_real_snapshots_end_to_end_sports_and_jsonp():
    srcs = _cfg_sources()
    tech_detail = "tech_ARTIC62jMxV3wWW2bqjYImzn261121.html"
    routes = {
        srcs["cctv_sports"].url: (200, _snap("sports_scrollnews.html"), ""),
        SPORTS_A1: (200, _snap("sports_ARTILXbUQiDNkJj87cXh7QWA261121.html"), ""),
        SPORTS_A2: (200, _snap("sports_ARTIywA8i9tIPdSCIhL8Z1sF261121.html"), ""),
        srcs["cctv_tech"].url: (200, _snap("tech_1.jsonp"), ""),
        _url_of(tech_detail): (200, _snap(tech_detail), ""),
    }
    http = _SnapHttp(routes)
    sleeps = []
    res = _svc(http, sleeps).collect([srcs["cctv_sports"]], limit=2)
    res2 = _svc(http, sleeps).collect([srcs["cctv_tech"]], limit=1)
    assert http.urls == [srcs["cctv_sports"].url, SPORTS_A1, SPORTS_A2,
                         srcs["cctv_tech"].url, _url_of(tech_detail)]
    assert set(http.redirect_flags) == {False}
    assert sleeps == [2.0, 2.0, 2.0]
    items = res.items + res2.items
    assert [i.fetch.content_status for i in items] == ["OK", "OK", "TOO_SHORT"]
    assert [i.fetch.published_at for i in items] == [
        "2026-11-21T18:24:25+08:00", "2026-11-21T16:55:29+08:00", "2026-11-22T04:15:39+08:00"]
    assert items[0].news_block()["list_time_raw"] == "2026-11-21"
    assert items[2].news_block()["origin_source_raw"] == "新华网"
    assert "新华社记者" not in items[2].fetch.content


def test_real_snapshot_redirect_off_whitelist_never_requested():
    srcs = _cfg_sources()
    evil = "https://evil.example.com/x.shtml"
    routes = {srcs["cctv_sports"].url: (200, _snap("sports_scrollnews.html"), ""),
              SPORTS_A1: (302, b"", evil),
              evil: (200, _snap("sports_ARTILXbUQiDNkJj87cXh7QWA261121.html"), "")}
    http = _SnapHttp(routes)
    res = _svc(http, []).collect([srcs["cctv_sports"]], limit=1)
    assert http.urls == [srcs["cctv_sports"].url, SPORTS_A1]
    assert res.items[0].fetch.error_type == "DomainNotAllowed"


# ====================================================================== 事实白名单
def _topic(item):
    p = item.to_payload()
    return {"title": p["title"], "source": p["source"], "adapter_key": p["adapter_key"],
            "source_url": p["source_url"], "hot_value": None, "rank": None,
            "collected_at": p["collected_at"], "extra": p["extra"], "merged_sources": [],
            "news": p["news"]}


#: 冻结的采集时间：allowed_numbers 会扫描 collected_at 的时/分/秒，不冻结则
#: 用例随运行时刻成败（实测约 26% 的时刻失败）。冻结值的数字与社会快照正文独有数字不相交。
FROZEN_COLLECTED_AT = "2026-11-22T03:06:25+08:00"


def _real_society_item(monkeypatch):
    """社会快照正文完整（科技稿剔除图片说明后过短，不能用来做白名单正对照）。"""
    monkeypatch.setattr("ttauto.collector.news.now_iso", lambda tz=None: FROZEN_COLLECTED_AT)
    srcs = _cfg_sources()
    name = SOCIETY_DETAIL
    http = _SnapHttp({srcs["cctv_society"].url: (200, _snap("society_1.jsonp"), ""),
                      _url_of(name): (200, _snap(name), "")})
    item = _svc(http, []).collect([srcs["cctv_society"]], limit=1).items[0]
    assert item.fetch.content_status == "OK"
    return item, srcs


def _body_only_numbers(item):
    """只出现在真实正文里的数字（扣掉标题/URL 等非正文证据里也有的）。"""
    f = item.fetch
    other = " ".join([item.title, item.entry.link, item.entry.feed_url, item.entry.list_time_raw])
    got = fact_checker.allowed_numbers(f.content) - fact_checker.allowed_numbers(other)
    assert got, "真实正文应含至少一个正文独有数字"
    return got


def test_real_known_source_numbers_not_in_fact_whitelist(monkeypatch):
    from dataclasses import replace

    item, srcs = _real_society_item(monkeypatch)
    assert item.collected_at == FROZEN_COLLECTED_AT
    body_only = _body_only_numbers(item)
    topic = _topic(item)
    # 夹具注册表：固定为 KNOWN，不随真实配置的批准状态变化
    known = replace(srcs["cctv_society"], approval_status="SOURCE_KNOWN", approved_by="",
                    approval_basis="测试夹具：仅身份确认、未批准的 KNOWN 状态。")
    reg = sr.build_registry([known])
    assert reg["cctv_society"]["approval_status"] == "SOURCE_KNOWN"
    with sr.override_registry(reg):
        ok, _ = sr.body_usable_as_evidence(topic)
        nums = fact_checker.allowed_numbers(fact_checker.build_evidence_text(topic))
    assert ok is False
    assert body_only.isdisjoint(nums)


def test_real_approved_positive_control_numbers_enter(monkeypatch):
    """正对照（测试构造的批准，仅此用例内存中）：同一真实正文若已批准，数字进入。"""
    from dataclasses import replace

    item, srcs = _real_society_item(monkeypatch)
    assert item.collected_at == FROZEN_COLLECTED_AT
    approved = replace(srcs["cctv_society"], approval_status="SOURCE_APPROVED",
                       approved_by="测试构造", approval_basis="测试构造的批准依据，仅用于正对照。",
                       checked_at="2026-11-01")
    topic = _topic(item)
    with sr.override_registry(sr.build_registry([approved])):
        ok, _ = sr.body_usable_as_evidence(topic)
        nums = fact_checker.allowed_numbers(fact_checker.build_evidence_text(topic))
    assert ok is True
    assert _body_only_numbers(item) <= nums
