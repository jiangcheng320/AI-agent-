"""V4.1.3 专项测试：官方通报采集 + 公共事件语义核实 + 证据关联。

## 数据来源声明

* HTML 片段来自对 ``https://www.ccdi.gov.cn/scdcn/`` 的**结构观察**（真实站点结构），
  但测试里用的标题/人名/日期全部替换为**构造的模拟样本**，
  不使用任何真实案件、真实人名、真实通报内容。
* 网络调用一律用假 HTTP 客户端，测试**不联网**。
* 唯一使用真实站点结构的地方是 ``test_adapter_parses_real_list_structure``，
  它只验证"这种 DOM 能被解析出标题/链接/日期"，不验证任何具体内容。
"""
from __future__ import annotations

import pytest

from content_quality import evidence_linkage as el
from content_quality import public_event_checker as pec
from content_quality.hot_selector import screen_topic
from content_quality.models import ReviewContext
from content_quality.topic_gate import host_matches
from ttauto.collector.errors import SourceValidationError
from ttauto.collector.http import HttpResult
from ttauto.collector.official import (
    CcdiNoticeAdapter,
    OFFICIAL_ADAPTER_REGISTRY,
    OFFICIAL_DOMAINS,
    OfficialSourceConfig,
    host_in,
)
from ttauto.queue import TaskQueue  # noqa: F401  (确保包可导入)
from ttauto.queue import evidence as ev
from ttauto.queue import topic_review

from _seed_helpers import (
    CCDI_SAMPLE_URL,
    TRUSTED_ADAPTER,
    TRUSTED_URL,
    seed_official_notice,
    write_topic_pass,
)

# ====================================================================
# 夹具与工具
# ====================================================================
LIST_HTML = """<html><body><ul class="list_news_dl fixed">
<li>
  <a href="./zggb/zjsc/202611/t20261101_000001.html" target="_blank"></a>
  <TRS_VIEWDATA>
  <a href="./zggb/zjsc/202611/t20261101_000001.html" target="_blank">某省属企业原董事长张三接受纪律审查和监察调查</a>
  <span>2026-10-31</span>
</li>
<li>
  <a href="./zggb/zjsc/202610/t20261022_000002.html" target="_blank">某市副市长李四接受纪律审查和监察调查</a>
  <span>2026-10-22</span>
</li>
<li>
  <a href="./bqsmn/202004/t20200426_17825.html" target="_blank">版权声明</a>
  <span>2020-04-26</span>
</li>
</ul></body></html>"""

DETAIL_HTML = """<html><head>
<meta name="ArticleTitle" content='某省属企业原董事长张三接受纪律审查和监察调查' />
<meta name="PubDate" content='2026-10-31 17:30 ' />
<meta name="ContentSource" content='中央纪委国家监委网站' />
</head><body>
<div class="content"><p>中央纪委国家监委网站讯 某省属企业原董事长张三涉嫌严重违纪违法，
目前正接受纪律审查和监察调查。（模拟样本）</p></div>
</body></html>"""


class FakeHttp:
    """假 HTTP 客户端：按 URL 返回预置页面，可指定重定向后的最终地址。"""

    def __init__(self, pages, final_urls=None):
        self.pages = dict(pages)
        self.final_urls = dict(final_urls or {})
        self.calls = []

    def get(self, url, *, headers=None, referer=None):
        self.calls.append(url)
        if url not in self.pages:
            from ttauto.collector.errors import SourceFetchError
            raise SourceFetchError(f"HTTP 404（{url}）")
        return HttpResult(
            url=url, status=200, content_type="text/html; charset=utf-8",
            body=self.pages[url].encode("utf-8"),
            final_url=self.final_urls.get(url, url),
        )


def _src(url="https://www.ccdi.gov.cn/scdcn/", domains=("ccdi.gov.cn",),
         name="ccdi_test"):
    return OfficialSourceConfig(name=name, adapter="ccdi_notice", url=url,
                               domains=tuple(domains))


def _adapter(http, *, url="https://www.ccdi.gov.cn/scdcn/",
             domains=("ccdi.gov.cn",), max_items=10, max_detail=5):
    return CcdiNoticeAdapter(_src(url=url, domains=domains), http,
                             max_items=max_items, max_detail_fetch=max_detail)


def _topic(title, *, url=TRUSTED_URL, extra=None, age_hours=1):
    from datetime import datetime, timedelta, timezone
    tz = timezone(timedelta(hours=8))
    return {
        "task_id": "t-v413", "trend_id": "tr-v413", "title": title,
        "source": "douyin_billboard_word", "adapter_key": TRUSTED_ADAPTER,
        "source_url": url, "hot_value": 100000, "rank": 1,
        "collected_at": (datetime.now(tz) - timedelta(hours=age_hours)).isoformat(),
        "extra": dict(extra or {}),
    }


def _now():
    from datetime import datetime, timezone, timedelta
    return datetime.now(timezone(timedelta(hours=8)))


def _make_task(queue, title, *, adapter=TRUSTED_ADAPTER, url=TRUSTED_URL,
               trend="tr-v413"):
    """造一条**采集时间新鲜**的热点任务（seed_task 的 collected_at 是固定值，会判过期）。"""
    from ttauto.collector import make_dedup_key
    from ttauto.queue import COLLECTED
    from ttauto.timeutil import now_iso

    payload = {
        "title": title, "source": "douyin_billboard_word",
        "adapter_key": adapter, "source_url": url,
        "hot_value": 100000, "rank": 1,
        "collected_at": now_iso("Asia/Shanghai"), "extra": {},
    }
    task, _ = queue.create_task(
        task_type="hotspot", dedup_key=make_dedup_key(title), title=title,
        source="douyin_billboard_word", source_url=url, trend_id=trend,
        payload=payload, status=COLLECTED)
    return task


def _notices_of(queue, entity):
    return queue.list_official_notices(entity=entity, limit=20)


def _draft(title, body):
    from ttauto.writer import MICRO_POST, ContentDraft
    return ContentDraft(content_type=MICRO_POST, title=title, body=body,
                        tags=["测试"], opening=title)


def _ctx(title, body, *, url="", statement=None, notices=None):
    extra = {}
    if statement is not None:
        extra["official_statement"] = statement
    if notices is not None:
        # V4.1.4 / P0-2：注入通道现在要求封签。这些用例测的是"主张/时间/数量
        # 逐项比对"，不是注入伪造，所以按可信通道的行为盖章后再注入；
        # 真正的注入攻击测试见 tests/test_v414_evidence_trust.py。
        from content_quality import official_trust as trust
        extra["official_evidence"] = [trust.seal_record(n) for n in notices]
    return ReviewContext(
        content_id="c-v413", content_type="micro_post", version=1,
        draft=_draft(title, body),
        topic={"source_url": url, "extra": extra},
        extra=dict(extra),
    )


# ====================================================================
# A. 适配器层
# ====================================================================
def test_adapter_parses_real_list_structure():
    """真实站点的 DOM 结构能被解析出标题/详情链接/发布日期。"""
    http = FakeHttp({
        "https://www.ccdi.gov.cn/scdcn/": LIST_HTML,
        "https://www.ccdi.gov.cn/scdcn/zggb/zjsc/202611/t20261101_000001.html":
            DETAIL_HTML,
        "https://www.ccdi.gov.cn/scdcn/zggb/zjsc/202610/t20261022_000002.html":
            DETAIL_HTML,
    })
    items = _adapter(http).collect()

    assert len(items) == 2                     # "版权声明"被标题字数过滤掉
    first = items[0]
    assert first.adapter_key == "ccdi_notice"
    assert "张三" in first.title
    assert first.source_url.endswith("t20261101_000001.html")
    assert first.source_url.startswith("https://www.ccdi.gov.cn/")   # 相对链接已补全


def test_adapter_saves_required_five_fields():
    """指令四：原始 URL、标题、发布时间、采集时间、原文摘要，一个都不能少。"""
    http = FakeHttp({
        "https://www.ccdi.gov.cn/scdcn/": LIST_HTML,
        "https://www.ccdi.gov.cn/scdcn/zggb/zjsc/202611/t20261101_000001.html":
            DETAIL_HTML,
        "https://www.ccdi.gov.cn/scdcn/zggb/zjsc/202610/t20261022_000002.html":
            DETAIL_HTML,
    })
    item = _adapter(http).collect()[0]
    extra = item.extra

    assert extra["official_source_url"].startswith("https://www.ccdi.gov.cn/")
    assert item.title.strip()
    assert extra["published_at"] == "2026-10-31T17:30:00+08:00"
    assert extra["collected_at"] and item.collected_at == extra["collected_at"]
    # 摘要来自详情页正文（不是列表页标题），这是"原文摘要"与"标题"的区别
    assert "张三" in extra["excerpt"]
    assert "纪律审查" in extra["excerpt"] and "监察调查" in extra["excerpt"]
    assert extra["detail_status"] == "OK"

def test_adapter_rejects_non_official_list_url():
    """列表页地址不在官方域名内 → 直接拒绝采集，而不是"抓回来再说"。"""
    http = FakeHttp({"https://news.example.com/hot": LIST_HTML})
    with pytest.raises(SourceValidationError):
        _adapter(http, url="https://news.example.com/hot").collect()


def test_adapter_rejects_redirect_to_non_official_host():
    """请求地址合规但 302 到别处 → 同样拒绝（只校验请求地址是挡不住重定向的）。"""
    http = FakeHttp(
        {"https://www.ccdi.gov.cn/scdcn/": LIST_HTML},
        final_urls={"https://www.ccdi.gov.cn/scdcn/":
                    "https://mirror.example.com/scdcn/"},
    )
    with pytest.raises(SourceValidationError):
        _adapter(http).collect()


def test_adapter_rejects_detail_url_outside_whitelist():
    """列表里混入一条指向转载站的详情链接 → 整批作废。"""
    html = LIST_HTML.replace(
        "./zggb/zjsc/202610/t20261022_000002.html",
        "https://weibo.com/ttarticle/p/show?id=123")
    http = FakeHttp({"https://www.ccdi.gov.cn/scdcn/": html})
    with pytest.raises(SourceValidationError):
        _adapter(http).collect()


def test_adapter_config_cannot_expand_domain_whitelist():
    """指令第 7 条：配置只能收窄白名单，写一个代码里没有的域名必须报错。"""
    http = FakeHttp({})
    with pytest.raises(SourceValidationError) as exc:
        _adapter(http, domains=("weibo.com",))
    assert "扩大" in str(exc.value)


def test_adapter_detail_failure_degrades_but_keeps_item():
    """详情页挂了：条目保留但**没有摘要**，后续核实会因缺摘录而失败关闭。"""
    http = FakeHttp({
        "https://www.ccdi.gov.cn/scdcn/": LIST_HTML,
        # 只给第一条详情页；第二条取不到 —— 单条失败不得连坐整批采集
        "https://www.ccdi.gov.cn/scdcn/zggb/zjsc/202611/t20261101_000001.html":
            DETAIL_HTML,
    })
    items = _adapter(http, max_detail=5).collect()

    assert len(items) == 2                       # 第二条没有被丢掉
    assert items[0].extra["detail_status"] == "OK"
    assert items[1].extra["detail_status"].startswith("FAILED")
    assert items[1].extra["excerpt"] == ""       # 没有摘要 → 后续必判 EXCERPT_MISSING


def test_adapter_detail_fetch_is_capped():
    """``max_detail_fetch`` 生效：超出配额的条目仍保留，但状态是 skipped / 无摘要。"""
    http = FakeHttp({
        "https://www.ccdi.gov.cn/scdcn/": LIST_HTML,
        "https://www.ccdi.gov.cn/scdcn/zggb/zjsc/202611/t20261101_000001.html":
            DETAIL_HTML,
    })
    items = _adapter(http, max_detail=1).collect()

    assert len(items) == 2
    assert items[0].extra["detail_status"] == "OK"
    assert items[1].extra["detail_status"] == "skipped"
    assert items[1].extra["excerpt"] == ""
    # 只请求了列表页 + 1 个详情页
    assert len(http.calls) == 2


def test_ingest_rejects_reprint_disguised_as_official(queue):
    """指令第 6 条：抖音/微博转载不能伪装成官方通报。"""
    from ttauto.collector.base import HotItem

    fake = HotItem(
        source="weibo", adapter_key="ccdi_notice",
        source_url="https://weibo.com/ttarticle/p/show?id=1",
        title="某省属企业原董事长张三接受纪律审查和监察调查",
        collected_at="2026-11-02T00:00:00+08:00",
        extra={"official_source_url": "https://weibo.com/ttarticle/p/show?id=1",
               "excerpt": "转载内容"},
    )
    hot = HotItem(
        source="douyin_billboard_word", adapter_key="douyin_billboard",
        source_url=TRUSTED_URL, title="某董事长被查",
        collected_at="2026-11-02T00:00:00+08:00",
        extra={},
    )
    stats = ev.ingest(queue, [fake, hot])
    assert stats["ingested"] == 0
    assert len(stats["rejected"]) == 2
    reasons = " ".join(r["reason"] for r in stats["rejected"])
    assert "不是已登记的官方来源" in reasons or "官方域名" in reasons


# ====================================================================
# B. 十类核实场景
# ====================================================================
def test_s1_official_notice_and_content_consistent(queue):
    """① 有官方通报且内容一致 → 放行。"""
    seed_official_notice(
        queue, title="某省属企业原董事长张三接受纪律审查和监察调查",
        entity="张三", url=CCDI_SAMPLE_URL,
        excerpt="中央纪委国家监委网站讯 某省属企业原董事长张三涉嫌严重违纪违法，"
                "目前正接受纪律审查和监察调查。（模拟样本）")

    topic = ev.attach_to_topic(queue, _topic("某省属企业原董事长张三被查"))
    ok, res = screen_topic(topic, now=_now())
    assert not any(f.code.startswith("PUBLIC_EVENT_") for f in res.findings), \
        [f.code for f in res.findings]
    assert ok is True


def test_s2_official_notice_but_article_exaggerates(queue):
    """② 有官方通报但文章夸大事实（"接受审查"→"已被双开判刑"）→ 淘汰。"""
    seed_official_notice(
        queue, title="某省属企业原董事长张三接受纪律审查和监察调查",
        entity="张三",
        excerpt="某省属企业原董事长张三涉嫌严重违纪违法，目前正接受纪律审查和监察调查。")

    ctx = _ctx("某省属企业原董事长张三被双开并判刑",
               "张三已被开除党籍和公职，一审被判处有期徒刑十二年。",
               notices=ev.lookup_notices(queue, "张三"))
    res = pec.check(ctx)
    codes = {f.code for f in res.findings}
    assert res.status == "FAIL"
    assert "PUBLIC_EVENT_CLAIM_ESCALATED" in codes, codes


def test_s3_self_media_only(queue):
    """③ 只有自媒体爆料 → 淘汰。"""
    ctx = _ctx("网传某地一名局长被查",
               "据网友爆料，某地一名局长已被带走，具体情况不明。")
    res = pec.check(ctx)
    assert res.status == "FAIL"
    codes = {f.code for f in res.findings}
    assert {"PUBLIC_EVENT_SELF_MEDIA_ONLY", "PUBLIC_EVENT_UNCITED"} & codes


def test_s4_implicit_accusation_is_caught(queue):
    """④ 隐晦表达（失联/被带走）也算指控，不能因为没写"被查"就放过。"""
    topic = _topic("某国企总经理王五已失联多日")
    ok, res = screen_topic(topic, now=_now())
    assert ok is False
    codes = {f.code for f in res.findings}
    assert any(c.startswith("PUBLIC_EVENT_") for c in codes), codes


def test_s4_implicit_accusation_with_evidence_passes(queue):
    """④-b 间接表达同样可以用官方通报核实通过。"""
    seed_official_notice(
        queue, title="某国企总经理王五接受纪律审查和监察调查", entity="王五",
        excerpt="某国企总经理王五涉嫌严重违纪违法，目前正接受纪律审查和监察调查。")
    topic = ev.attach_to_topic(queue, _topic("某国企总经理王五已失联多日"))
    ok, res = screen_topic(topic, now=_now())
    assert not any(f.code.startswith("PUBLIC_EVENT_") for f in res.findings), \
        [f.code for f in res.findings]


def test_s5_identity_mismatch(queue):
    """⑤ 具体人员身份错误（文章写张三、通报写李四）→ 不得放行。"""
    seed_official_notice(
        queue, title="某省属企业原董事长李四接受纪律审查和监察调查", entity="李四",
        excerpt="某省属企业原董事长李四涉嫌严重违纪违法，目前正接受纪律审查和监察调查。")
    ctx = _ctx("某省属企业原董事长张三被查",
               "某省属企业原董事长张三涉嫌严重违纪违法，正接受审查调查。",
               notices=ev.lookup_notices(queue, "张三"))
    res = pec.check(ctx)
    assert res.status in ("FAIL", "NEEDS_REVIEW")
    assert res.status != "PASS"


def test_s6_time_mismatch(queue):
    """⑥ 文章声称的时间晚于通报发布日，通报无法支持 → 不得放行。"""
    seed_official_notice(
        queue, title="某省属企业原董事长张三接受纪律审查和监察调查", entity="张三",
        published_at="2026-10-31T17:30:00+08:00",
        excerpt="某省属企业原董事长张三涉嫌严重违纪违法，目前正接受纪律审查和监察调查。")
    ctx = _ctx("某省属企业原董事长张三被查",
               "2026年11月20日，某省属企业原董事长张三被带走接受调查。",
               notices=ev.lookup_notices(queue, "张三"))
    res = pec.check(ctx)
    codes = {f.code for f in res.findings}
    assert res.status != "PASS"
    assert "PUBLIC_EVENT_TIME_MISMATCH" in codes, codes


def test_s7_conflicting_sources():
    """⑦ 多来源说法冲突（一方说被查、一方说辟谣）→ 淘汰。"""
    topic = _topic("某省属企业原董事长张三被查",
                   extra={"corroborating_texts": [
                       "某省属企业原董事长张三被查",
                       "官方辟谣：网传张三被查为不实信息"]})
    ok, res = screen_topic(topic, now=_now())
    assert ok is False
    assert "PUBLIC_EVENT_SOURCE_CONFLICT" in {f.code for f in res.findings}


def test_s8_normal_public_news_not_touched():
    """⑧ 正常公共新闻：不存在人员指控 → 规则完全不介入。"""
    ok, res = screen_topic(_topic("全国秋粮收获进度过半"), now=_now())
    assert ok is True
    assert res.data.get("public_event_blocked") is None


def test_s8_normal_accident_news_is_not_killed():
    """⑧-b 事故类新闻不属于人员指控，不因类别敏感被自动判违法。"""
    ctx = _ctx("某地一厂房发生火灾",
               "某地一厂房发生火灾，消防部门已到场处置，暂无人员伤亡报告。")
    res = pec.check(ctx)
    assert res.status == "PASS"


def test_s9_forged_official_domain():
    """⑨ 官方域名伪造：ccdi-gov.cn / ccdi.gov.cn.evil.com 都不算官方。"""
    assert pec.is_official_url("https://www.ccdi.gov.cn/x") is True
    assert pec.is_official_url("https://www.ccdi-gov.cn/x") is False
    assert pec.is_official_url("https://ccdi.gov.cn.evil.example/x") is False
    assert pec.is_official_url("https://evil.example/ccdi.gov.cn") is False

    # 伪造域名 + 自称官方 + 无证据记录 → 不放行
    topic = _topic("某省属企业原董事长张三被查",
                   url="https://www.ccdi-gov.cn/tongbao/1")
    ok, res = screen_topic(topic, now=_now())
    assert ok is False
    assert any(f.code.startswith("PUBLIC_EVENT_") for f in res.findings)


def test_s10_adapter_declaration_mismatch():
    """⑩ 适配器声明与真实 URL 不匹配 → 拒绝（含"官方适配器 + 转载域名"）。"""
    # 官方适配器 + 非官方列表页
    with pytest.raises(SourceValidationError):
        _adapter(FakeHttp({}), url="https://www.toutiao.com/hot-event/hot-board/")
    # 官方适配器 + 配置域名越界
    with pytest.raises(SourceValidationError):
        _adapter(FakeHttp({}), domains=("toutiao.com",))


# ====================================================================
# C. 证据关联（指令三）
# ====================================================================
def test_evidence_record_has_all_required_fields(queue):
    """九个字段一个都不能少。"""
    seed_official_notice(
        queue, title="某省属企业原董事长张三接受纪律审查和监察调查", entity="张三",
        excerpt="张三涉嫌严重违纪违法，正接受纪律审查和监察调查。")
    verdict = ev.verify(queue, "某省属企业原董事长张三被查",
                        task_id="t-1", content_type="micro_post", record=True)

    rows = queue.list_official_evidence(task_id="t-1", limit=10)
    picked = [r for r in rows if r["verification_result"] == verdict["result"]]
    assert picked, rows

    row = picked[0]
    required = ("event_id", "involved_entity", "claim", "official_source",
                "official_source_url", "evidence_excerpt", "verification_result",
                "checked_at", "content_fingerprint")
    for key in required:
        assert key in row, f"缺少字段 {key}"
    assert row["event_id"].startswith("ev-")
    assert row["involved_entity"] == "张三"
    assert row["official_source_url"].startswith("https://www.ccdi.gov.cn/")
    assert "纪律审查" in row["evidence_excerpt"]
    assert row["verification_result"] == "VERIFIED"
    assert len(row["content_fingerprint"]) == 64
    assert row["checked_at"]


def test_no_evidence_record_blocks_production(queue):
    """没有证据记录 → 不放行（指令三），且被拦任务留在 COLLECTED。"""
    from ttauto.queue import COLLECTED, SELECTED, TopicReviewBlocked

    task = _make_task(queue, "某省属企业原董事长张三被查", trend="tr-x")

    # 生产入口会先跑一遍审核并写记录，再据此拦下
    with pytest.raises(TopicReviewBlocked):
        topic_review.ensure_pass(queue, task)

    record = queue.get_topic_review(task.task_id)
    assert record["status"] == "FAIL"
    assert "PUBLIC_EVENT_" in " ".join(record.get("finding_codes") or [])
    assert record["evidence_result"] in (el.RESULT_NO_EVIDENCE, el.RESULT_NO_ENTITY)

    # 状态机守卫是另一道门：即使绕过审核入口，COLLECTED → SELECTED 也不放行
    with pytest.raises(TopicReviewBlocked):
        queue.update_status(task.task_id, SELECTED)
    assert queue.get_task(task.task_id).status == COLLECTED


def test_topic_review_records_evidence_result(queue):
    """选题审核会把证据结论写进记录，便于复盘"为什么过/为什么不过"。"""
    seed_official_notice(
        queue, title="某省属企业原董事长张三接受纪律审查和监察调查", entity="张三",
        excerpt="张三涉嫌严重违纪违法，正接受纪律审查和监察调查。")
    task = _make_task(queue, "某省属企业原董事长张三被查", trend="tr-y")

    record = topic_review.ensure(queue, task)
    assert record["evidence_verified"] is True
    assert record["evidence_event_id"].startswith("ev-")
    assert record["status"] == "PASS"


def test_article_image_video_share_same_event_evidence(queue):
    """文章/图片/视频继承同一事件证据：不同内容指纹，同一 event_id。"""
    notice = seed_official_notice(
        queue, title="某省属企业原董事长张三接受纪律审查和监察调查", entity="张三",
        excerpt="张三涉嫌严重违纪违法，正接受纪律审查和监察调查。")

    verdicts = []
    for ctype, text in (
        ("article", "某省属企业原董事长张三被查，官方已通报。"),
        ("micro_post", "张三被查，官方通报来了。"),
        ("video", "某省属企业原董事长张三被查。"),
    ):
        verdicts.append(ev.verify(queue, text, task_id="t-9",
                                  content_type=ctype, record=True))

    assert all(v["verified"] for v in verdicts)
    assert len({v["event_id"] for v in verdicts}) == 1
    assert verdicts[0]["event_id"] == notice["event_id"]
    assert len({v["content_fingerprint"] for v in verdicts}) == 3

    rows = queue.list_official_evidence(task_id="t-9", limit=20)
    assert {r["content_type"] for r in rows} == {"article", "micro_post", "video"}
    assert {r["event_id"] for r in rows} == {notice["event_id"]}


def test_reprint_cannot_become_official_evidence(queue):
    """转载站链接即使标题像通报，也进不了证据库，因此也就无法用于放行。

    V4.1.4 / P0-3 之后这条更强了：**直写库也会被拒**。
    旧实现只校验 ``event_id`` 非空，任何脚本都能把转载站记录塞进证据库；
    现在 ``save_official_notice()`` 会做来源与主机名校验。
    """
    from ttauto.queue.store import EvidenceWriteRefused

    with pytest.raises(EvidenceWriteRefused):
        seed_official_notice(
            queue, title="某省属企业原董事长张三接受纪律审查和监察调查", entity="张三",
            url="https://weibo.com/ttarticle/p/show?id=1",   # 转载站
            excerpt="转载：张三被查。", adapter_key="ccdi_notice")

    # 记录确实没进库
    assert queue.list_official_notices(limit=50) == []

    # 采集入库通道同样拒绝
    from ttauto.collector.base import HotItem
    stats = ev.ingest(queue, [HotItem(
        source="weibo", adapter_key="ccdi_notice",
        source_url="https://weibo.com/ttarticle/p/show?id=2",
        title="某省属企业原董事长张三接受纪律审查和监察调查",
        collected_at="2026-11-02T00:00:00+08:00",
        extra={"official_source_url": "https://weibo.com/ttarticle/p/show?id=2",
               "excerpt": "转载"}),
    ])
    assert stats["ingested"] == 0
    assert stats["rejected"]


# ====================================================================
# D. 一致性 / 边界
# ====================================================================
@pytest.mark.parametrize("host", [
    "www.ccdi.gov.cn", "CCDI.GOV.CN", "ccdi.gov.cn.", "news.ccdi.gov.cn",
    "ccdi.gov.cn.evil.example", "evil-ccdi.gov.cn", "ccdi-gov.cn",
])
def test_host_matching_consistent_with_topic_gate(host):
    """采集层的 ``host_in`` 与审核层的 ``host_matches`` 语义必须一致。

    两处刻意各写一份（避免采集依赖审核包），因此必须有用例锁住一致性。
    """
    domains = ("ccdi.gov.cn",)
    assert host_in("https://" + host + "/x", domains) == \
        host_matches(host, domains), host


def test_official_domains_do_not_leak_into_trusted_adapters():
    """指令第 7 条：官方来源不得被塞进热点来源白名单。"""
    from content_quality.topic_gate import ADAPTER_TRUSTED_HOSTS, TRUSTED_ADAPTERS

    for key in OFFICIAL_ADAPTER_REGISTRY:
        assert key not in TRUSTED_ADAPTERS, f"{key} 不应出现在热点白名单"
        assert key not in ADAPTER_TRUSTED_HOSTS, f"{key} 不应出现在域名白名单"


def test_official_domains_registry_values():
    assert "ccdi.gov.cn" in OFFICIAL_DOMAINS


# ====================================================================
# E. 真实语料回归（用真实采集到的**写法**做结构回归，内容仍为模拟样本）
# ====================================================================
@pytest.mark.parametrize("text,expect_name,expect_role", [
    # 三字姓名后面紧跟"严重违纪违法" —— "严"不做终止字符时整条抽不出来
    ("某局原党组书记、局长张建龙严重违纪违法被开除党籍", "张建龙", "局长"),
    # "副理事长"曾漏在职务词表外
    ("某基金会原党组成员、副理事长王文灵严重违纪违法被开除党籍和公职", "王文灵", "副理事长"),
    # "副总裁"
    ("某保险公司原党委委员、副总裁俞小平严重违纪违法被开除党籍", "俞小平", "副总裁"),
    # 姓名在前、职务在后
    ("张某局长涉嫌严重违纪违法", "张某", "局长"),
])
def test_entity_extraction_covers_real_title_shapes(text, expect_name, expect_role):
    found = el.extract_identities(text)
    assert found, f"未能抽取实体：{text}"
    assert found[0].name == expect_name
    assert found[0].role == expect_role


@pytest.mark.parametrize("text,expect_code", [
    # "接受国家监委监察调查" 不含任何"接受+机构名"的固定串，必须靠"监察调查"命中
    ("某省属企业原董事长张三接受国家监委监察调查", "under_investigation"),
    ("某省属企业原董事长张三被开除党籍和公职", "expelled"),
    ("某省属企业原董事长张三一审被判处有期徒刑十二年", "sentenced"),
    ("某省属企业原董事长张三分明在正常上班", ""),
])
def test_claim_classification_levels(text, expect_code):
    assert el.classify_claim(text).code == expect_code


def test_lookup_notices_falls_back_to_literal_name(queue):
    """正文只写姓名、不写职务时，检索仍要召回候选（否则会误判'查不到证据'）。"""
    seed_official_notice(
        queue, title="某省属企业原董事长张三接受纪律审查和监察调查", entity="张三",
        excerpt="张三涉嫌严重违纪违法，正接受纪律审查和监察调查。")

    assert ev.lookup_notices(queue, "张三被查，官方通报来了。")        # 无职务
    assert ev.lookup_notices(queue, "某省属企业原董事长张三被查")      # 有职务
    assert not ev.lookup_notices(queue, "李四被查")                    # 库里没有这个人


def test_lookup_notices_ambiguous_names_do_not_pass(queue):
    """库里同时有张三和李四的通报时，只写"张三是李四的领导"不能靠猜放行。"""
    for idx, name in enumerate(("张三", "李四"), start=1):
        seed_official_notice(
            queue, title=f"某省属企业原董事长{name}接受纪律审查和监察调查",
            entity=name,
            # event_id 由 adapter_key+url 决定，两条通报必须用不同 URL 才是两条
            url=CCDI_SAMPLE_URL.replace("519869", f"51986{idx}"),
            excerpt=f"{name}涉嫌严重违纪违法，正接受纪律审查和监察调查。")

    verdict = ev.verify(queue, "张三是李四的领导，两人都被查。", task_id="t-amb")
    assert verdict["verified"] is False
    assert verdict["result"] == el.RESULT_NO_ENTITY      # 歧义 → 失败关闭

