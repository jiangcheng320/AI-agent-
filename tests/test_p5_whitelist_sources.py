"""D-045：事实白名单的数字**只来自已批准来源的正文**，不来自采集元数据。

背景（测试 qa-cloud-1fafdab 报告 §六-6.3）：``build_evidence_text`` 曾把
``collected_at`` / ``source_url`` / ``trend_id`` / ``extra`` 拼进证据，
``allowed_numbers`` 取其中全部数字串，于是「共 22 人」「第 05 场」只因与采集时刻
的分/秒巧合就被判 VERIFIED，KNOWN（正文不可作证据）的来源也一样。

本文件的断言口径：
    * 正对照：已批准来源的正文数字照常进入白名单、照常核验通过；
    * 反对照：只出现在采集时刻 / URL / feed / 标识 / list_time_raw / origin_source_raw
      里的数字，一律不进白名单，稿件引用它们判 FACT_NUMBER_UNVERIFIED；
    * 原文发布时间只作**日期语义**证据（``11月22日`` 与发布日期一致才算有据），
      不拆成独立数字（``22 人`` 不沾光）；未获批来源的发布时间同样不背书。

所有 ``collected_at`` / ``published_at`` 均为显式写入的字面量，**不依赖运行时钟**。
"""
from __future__ import annotations

import pytest

from content_quality import fact_checker as fc
from content_quality import source_registry as sr
from ttauto.validator import build_allowed_digit_set, check_fact_verifiability
from ttauto.writer import ContentDraft

from _b12_helpers import (
    approved_registry as _approved_registry,
    hotspot_topic,
    known_registry as _known_registry,
    make_ctx,
    make_draft,
    news_block,
    news_topic,
)

#: 采集时刻：时/分/秒 = 05/02/41，与「22 人」「第 05 场」「41 人」这类巧合数字对应
COLLECTED = "2026-11-22T05:02:41+08:00"
PUBLISHED = "2026-11-22T03:06:25+08:00"
URL = "https://news.cctv.com/2026/11/22/ARTI9876543210.shtml"
#: 正文只含 3721 与 58（带单位写法与裸数字写法都有）
BODY = "现场共有 3721 人参加，其中 58 家企业首次亮相，主办方表示活动运行平稳。"


def _with_cctv_host(reg):
    """夹具来源默认是中新网域名；本文件用 CCTV 形态的 URL，所以把注册表域名换成 news.cctv.com。"""
    return {k: dict(v, allowed_hosts=["news.cctv.com"]) for k, v in reg.items()}


def approved_registry():
    return _with_cctv_host(_approved_registry())


def known_registry():
    return _with_cctv_host(_known_registry())


def _topic(*, body: str = BODY, published_at: str = PUBLISHED, source_url: str = URL,
           collected_at: str = COLLECTED, trend_id=None, extra=None,
           **news_overrides):
    block = news_block(content=body, published_at=published_at,
                       original_url=source_url, final_url=source_url,
                       source_host="news.cctv.com", **news_overrides)
    topic = news_topic(news=block, collected_at=collected_at)
    topic["source_url"] = source_url
    topic["trend_id"] = trend_id
    if extra is not None:
        topic["extra"] = extra
    return topic


def _verdict(topic, text: str, registry):
    """返回 (该稿唯一 claim 的核验状态, finding code 集合)。"""
    with sr.override_registry(registry):
        res = fc.check(make_ctx(topic, draft=make_draft(body=text)))
    # 只看含数字的 claim：不含数字的句子（「主办方表示…」）与白名单无关
    statuses = {c["verification_status"] for c in res.data.get("claims", [])
                if any(ch.isdigit() for ch in c["claim_text"])}
    return statuses, {f.code for f in res.findings}


def _allowed(topic, registry):
    with sr.override_registry(registry):
        return fc.allowed_numbers(fc.build_evidence_text(topic))


# ======================================================================
# 一、正对照：已批准来源的正文数字仍然进入白名单、仍然核验通过
# ======================================================================
def test_approved_body_numbers_still_enter_whitelist_and_verify():
    topic = _topic()
    allowed = _allowed(topic, approved_registry())
    assert {"3721", "58"} <= allowed

    statuses, codes = _verdict(topic, "现场共有 3721 人参加。", approved_registry())
    assert statuses == {"VERIFIED"}, (statuses, codes)
    assert "FACT_NUMBER_UNVERIFIED" not in codes


def test_known_source_body_numbers_still_excluded():
    """KNOWN 来源的正文本来就不进白名单——本次改动不得改变这一点。"""
    allowed = _allowed(_topic(), known_registry())
    assert "3721" not in allowed and "58" not in allowed


# ======================================================================
# 二、反对照：采集时刻的数字不进白名单（含已批准、正文可用的情形）
# ======================================================================
COLLECTED_ONLY = ("22", "11", "05", "02", "41", "08", "00", "2026")


@pytest.mark.parametrize("registry_name", ["approved", "known"])
def test_collected_at_digits_not_in_allowed_numbers(registry_name):
    registry = approved_registry() if registry_name == "approved" else known_registry()
    # 正文换成不含这些数字的文字，确保它们**只可能**来自采集元数据
    topic = _topic(body="主办方表示活动运行平稳，现场秩序良好，观众反响热烈，组织有序。")
    allowed = _allowed(topic, registry)
    leaked = [n for n in COLLECTED_ONLY if n in allowed]
    assert leaked == [], f"采集元数据数字泄漏进白名单：{leaked}"


@pytest.mark.parametrize("text", [
    "共 22 人晋级。",
    "共有 2026 人报名。",
    "共 41 人受伤。",
    "第 05 场比赛打响。",
    "测试编号 2026 已登记。",
])
@pytest.mark.parametrize("registry_name", ["approved", "known"])
def test_claims_matching_only_collected_time_are_unverified(text, registry_name):
    registry = approved_registry() if registry_name == "approved" else known_registry()
    topic = _topic()          # 正文数字是 3721 / 58，与采集时刻数字不相交
    statuses, codes = _verdict(topic, text, registry)
    assert "VERIFIED" not in statuses, (text, statuses, codes)
    assert "FACT_NUMBER_UNVERIFIED" in codes, (text, codes)


# ======================================================================
# 三、URL / feed / 标识 / extra / list_time_raw / origin_source_raw
# ======================================================================
def test_url_digits_not_in_allowed_numbers():
    topic = _topic(body="主办方表示活动运行平稳，现场秩序良好，观众反响热烈，组织有序。")
    allowed = _allowed(topic, approved_registry())
    assert "9876543210" not in allowed
    statuses, codes = _verdict(topic, "登记号 9876543210 已确认。", approved_registry())
    assert "VERIFIED" not in statuses and "FACT_NUMBER_UNVERIFIED" in codes


def test_trend_id_and_extra_metadata_digits_not_in_allowed_numbers():
    topic = _topic(
        body="主办方表示活动运行平稳，现场秩序良好，观众反响热烈，组织有序。",
        trend_id="7695000467810746422",
        extra={"feed_url": "https://www.chinanews.com.cn/rss/scroll-news.xml?id=24680",
               "source_name": "央视网13579", "content_status": "OK"})
    allowed = _allowed(topic, approved_registry())
    for n in ("7695000467810746422", "24680", "13579"):
        assert n not in allowed, n


def test_list_time_raw_and_origin_source_raw_not_in_allowed_numbers():
    topic = _topic(
        body="主办方表示活动运行平稳，现场秩序良好，观众反响热烈，组织有序。",
        list_time_raw="2026-11-22 05:02:41 第 31 场",
        origin_source_raw="来源：测试转载源86420")
    with sr.override_registry(approved_registry()):
        assert sr.body_usable_as_evidence(topic)[0] is True
        ev = fc.build_evidence_text(topic)
        allowed = fc.allowed_numbers(ev)
    assert "86420" not in ev and "31" not in allowed and "86420" not in allowed


def test_news_topic_extra_is_not_evidence_at_all():
    topic = _topic(extra={"feed_url": "https://x.example/rss/777888.xml",
                          "content_status": "OK", "anything": "编号 777999"})
    with sr.override_registry(approved_registry()):
        ev = fc.build_evidence_text(topic)
    assert "777888" not in ev and "777999" not in ev


# ======================================================================
# 四、热榜：标题、hot_value、rank、extra 的数字一律不进白名单（D-045 05:34 裁定）
# ======================================================================
def test_hotspot_numbers_never_enter_whitelist():
    """热榜来自未批准来源：标题、hot_value、rank、内容类 extra、URL、标识一个数字都不进。

    （本条在 D-045 首轮写成「内容类数值照旧」，05:34 裁定收紧后反转，不放宽。）
    """
    topic = hotspot_topic(
        title="某队 2188 分夺冠",
        hot_value=13884467, rank=3,
        collected_at=COLLECTED,
        url="https://www.iesdouyin.com/web/api/v2/hotsearch/billboard/word/55667788",
        extra={"video_count": 4242, "event_time": 1700000000,
               "cluster_id": "9988776655", "detail_url": "https://m.example/d/31415926",
               "word_cover": "https://p.example/cover/27182818.jpg"})
    topic["trend_id"] = "tr-4455"
    allowed = fc.allowed_numbers(fc.build_evidence_text(topic))
    assert allowed == set(), allowed
    assert build_allowed_digit_set(topic) == set()


@pytest.mark.parametrize("text", [
    "该话题热度值为 13884467。",         # hot_value
    "该队 2188 分夺冠。",                # 热榜标题里的数字
    "相关视频累计 4242 次播放。",        # extra 里的平台指标
])
def test_hotspot_title_hot_value_digits_are_unverified(text):
    topic = hotspot_topic(title="某队 2188 分夺冠", hot_value=13884467, rank=3,
                          extra={"video_count": 4242})
    with sr.override_registry(approved_registry()):
        res = fc.check(make_ctx(topic, draft=make_draft(body=text)))
    statuses = {c["verification_status"] for c in res.data.get("claims", [])
                if any(ch.isdigit() for ch in c["claim_text"])}
    codes = {f.code for f in res.findings}
    assert statuses and "VERIFIED" not in statuses, (text, statuses, codes)
    assert "FACT_NUMBER_UNVERIFIED" in codes, (text, codes)


def test_rank_digit_not_in_whitelist_both_layers():
    topic = hotspot_topic(hot_value=13884467, rank=7)
    assert "7" not in fc.allowed_numbers(fc.build_evidence_text(topic))
    assert "7" not in build_allowed_digit_set(topic)


def test_context_text_still_anchors_on_title():
    """锚定文本与白名单文本分开：标题仍在上下文第一行（is_anchored 依赖），
    热榜与 KNOWN 来源的锚定/语义反转不因白名单收紧而放松。"""
    hot = hotspot_topic(title="某队 2188 分夺冠")
    assert fc.build_context_text(hot).split("\n")[0] == "某队 2188 分夺冠"
    assert fc.is_anchored("某队 2188 分夺冠，全场气氛热烈", fc.build_context_text(hot))
    known = _topic()
    known["title"] = "共 2188 人参与的活动落幕"
    with sr.override_registry(known_registry()):
        ctx = fc.build_context_text(known)
    assert ctx.split("\n")[0] == known["title"]
    # ……但白名单文本里没有它
    with sr.override_registry(known_registry()):
        assert "2188" not in fc.build_evidence_text(known)


# ======================================================================
# 五、新闻任务标题：仅 SOURCE_APPROVED 且正文可作证据时，标题数字才算有据
# ======================================================================
TITLE_TEXT = "共 2188 人参与的活动落幕"
NO_DIGIT_BODY = "主办方表示活动运行平稳，现场秩序良好，观众反响热烈，组织有序。"


def _titled(**kw):
    topic = _topic(body=NO_DIGIT_BODY, **kw)
    topic["title"] = TITLE_TEXT
    topic["news"]["title"] = TITLE_TEXT
    return topic


def test_approved_usable_title_digits_enter_whitelist_and_verify():
    """正向：已批准来源 + 正文可作证据，原文标题里的数字有据（正文里没有也可以）。"""
    topic = _titled()
    assert "2188" in _allowed(topic, approved_registry())
    statuses, codes = _verdict(topic, "共 2188 人参与服务。", approved_registry())
    assert statuses == {"VERIFIED"}, (statuses, codes)
    with sr.override_registry(approved_registry()):
        assert "2188" in build_allowed_digit_set(topic)


@pytest.mark.parametrize("case", ["known", "unknown", "body_unusable", "no_publish_time"])
def test_title_digits_not_whitelisted_unless_approved_and_body_usable(case):
    if case == "known":
        topic, reg = _titled(), known_registry()
    elif case == "unknown":
        topic, reg = _titled(), {}
    elif case == "body_unusable":
        topic, reg = _titled(content_status="TOO_SHORT"), approved_registry()
    else:
        topic, reg = _titled(published_at="", published_at_status="MISSING"), approved_registry()
    assert "2188" not in _allowed(topic, reg)
    with sr.override_registry(reg):
        assert "2188" not in build_allowed_digit_set(topic)
    statuses, codes = _verdict(topic, "共 2188 人参与服务。", reg)
    assert "VERIFIED" not in statuses and "FACT_NUMBER_UNVERIFIED" in codes, (case, statuses, codes)


def test_source_name_digits_not_in_whitelist():
    topic = _topic(body=NO_DIGIT_BODY)
    topic["source"] = "央视网13579"
    topic["news"]["source_name"] = "央视网13579"
    assert "13579" not in _allowed(topic, approved_registry())
    with sr.override_registry(approved_registry()):
        assert "13579" not in build_allowed_digit_set(topic)
    hot = hotspot_topic(source="toutiao_hot_board24680")
    assert "24680" not in fc.allowed_numbers(fc.build_evidence_text(hot))
    assert "24680" not in build_allowed_digit_set(hot)


# ======================================================================
# 六、原文发布时间：只按日期语义，不拆成独立数字
# ======================================================================
def test_publish_date_helpers():
    with sr.override_registry(approved_registry()):
        assert fc.publish_date_of(_topic()) == (2026, 11, 22)
        # UTC 的 11-21 17:00 在上海是 11-22 01:00
        assert fc.publish_date_of(_topic(published_at="2026-11-21T17:00:00Z")) == (2026, 11, 22)
        assert fc.publish_date_of(_topic(published_at="不是时间")) is None
    # 未获批 / 状态非 OK → 失败关闭
    with sr.override_registry(known_registry()):
        assert fc.publish_date_of(_topic()) is None
    with sr.override_registry(approved_registry()):
        assert fc.publish_date_of(_topic(published_at_status="MISSING")) is None

    pub = (2026, 11, 22)
    assert fc.mask_publish_dates("11月22日，共 22 人", pub) == (" ，共 22 人", ["11月22日"])
    assert fc.mask_publish_dates("2026年11月22日发布", pub)[1] == ["2026年11月22日"]
    assert fc.mask_publish_dates("2026-11-22 发布", pub)[1] == ["2026-11-22"]
    # 不一致的日期、孤立的月/日/年都不抹
    for s in ("11月21日", "2025年11月22日", "22日", "11月", "2026年", "第 22 日"):
        masked, hits = fc.mask_publish_dates(s, pub)
        assert masked == s and hits == [], s
    assert fc.mask_publish_dates("11月22日", None) == ("11月22日", [])


def test_date_equal_to_publish_date_verified_by_date_semantics():
    topic = _topic(body="主办方表示活动运行平稳，现场秩序良好，观众反响热烈，组织有序。")
    for text in ("11月22日，活动在当地举行。", "2026年11月22日，活动在当地举行。"):
        statuses, codes = _verdict(topic, text, approved_registry())
        assert statuses == {"VERIFIED"}, (text, statuses, codes)
        assert not {"FACT_NUMBER_UNVERIFIED", "FACT_DATE_UNVERIFIED"} & codes, (text, codes)


@pytest.mark.parametrize("text", [
    "11月21日，活动在当地举行。",            # 与发布日期不同
    "2025年11月22日，活动在当地举行。",      # 年份不同
    "活动于 22日 举行。",                    # 孤立的日
    "活动于 11月 举行。",                    # 孤立的月
])
def test_other_dates_not_helped_by_publish_date(text):
    topic = _topic(body="主办方表示活动运行平稳，现场秩序良好，观众反响热烈，组织有序。")
    statuses, codes = _verdict(topic, text, approved_registry())
    assert "VERIFIED" not in statuses, (text, statuses, codes)
    assert "FACT_NUMBER_UNVERIFIED" in codes, (text, codes)


def test_publish_date_does_not_make_standalone_numbers_verified():
    """发布日期是 11-22：「11月22日」有据，同一句里的「22 人」「11 家」仍无据。"""
    topic = _topic(body="主办方表示活动运行平稳，现场秩序良好，观众反响热烈，组织有序。")
    statuses, codes = _verdict(topic, "11月22日共 22 人到场。", approved_registry())
    assert "VERIFIED" not in statuses and "FACT_NUMBER_UNVERIFIED" in codes
    statuses, codes = _verdict(topic, "11月22日共 11 人到场。", approved_registry())
    assert "VERIFIED" not in statuses and "FACT_NUMBER_UNVERIFIED" in codes


def test_known_source_publish_date_does_not_back_dates():
    topic = _topic(body="主办方表示活动运行平稳，现场秩序良好，观众反响热烈，组织有序。")
    statuses, codes = _verdict(topic, "11月22日，活动在当地举行。", known_registry())
    assert "VERIFIED" not in statuses and "FACT_NUMBER_UNVERIFIED" in codes


def test_body_stated_date_still_verifies_by_whitelist():
    """正文自己写了「11月14日」：照旧靠正文数字有据（发布日期不同也一样）。"""
    topic = _topic(body="据主办方介绍，该活动自 11月14日 起筹备，目前运行平稳。")
    statuses, codes = _verdict(topic, "活动自 11月14日 起筹备。", approved_registry())
    assert statuses == {"VERIFIED"}, (statuses, codes)


# ======================================================================
# 七、C3 （validator.build_allowed_digit_set）与 C2 同口径（F-08）
# ======================================================================
def test_c3_allowed_digits_exclude_collection_metadata():
    topic = _topic(trend_id="7695000467810746422")
    with sr.override_registry(approved_registry()):
        c3 = build_allowed_digit_set(topic)
        c2 = fc.allowed_numbers(fc.build_evidence_text(topic))
    assert {"3721", "58"} <= c3
    for n in ("22", "05", "41", "2026", "9876543210", "7695000467810746422"):
        assert n not in c3, n
    # 同一批元数据数字：C2 与 C3 都不含
    for n in ("22", "05", "41", "2026", "9876543210"):
        assert n not in c2, n


def test_c3_check_fact_verifiability_collected_time_claim_flagged():
    topic = _topic()
    draft = ContentDraft("article", title="活动", body="共 22 人晋级，第 05 场比赛。")
    with sr.override_registry(approved_registry()):
        res = check_fact_verifiability(draft, topic)
    assert any(i.code == "UNVERIFIED_SPECIFIC_CLAIM" for i in res.errors)


def test_c3_publish_date_semantics_only_when_approved():
    topic = _topic(body="主办方表示活动运行平稳，现场秩序良好，观众反响热烈，组织有序。")
    ok = ContentDraft("article", title="活动", body="11月22日，活动在当地举行。")
    with sr.override_registry(approved_registry()):
        assert not any(i.code == "UNVERIFIED_SPECIFIC_CLAIM"
                       for i in check_fact_verifiability(ok, topic).issues)
    with sr.override_registry(known_registry()):
        assert any(i.code == "UNVERIFIED_SPECIFIC_CLAIM"
                   for i in check_fact_verifiability(ok, topic).issues)
    other = ContentDraft("article", title="活动", body="11月21日，活动在当地举行。")
    with sr.override_registry(approved_registry()):
        assert any(i.code == "UNVERIFIED_SPECIFIC_CLAIM"
                   for i in check_fact_verifiability(other, topic).issues)
