"""V4.1.2 选题安全入口修复的专项测试。

覆盖四块修复 + 12 类必测场景：

F-01 选题审核接入生产链   —— 场景 1/2/3/8/9/10/11/12
F-02 畸形 URL 失败关闭     —— 场景 4（8 个 URL 形态）
F-03 hot_selector 统一     —— adapter_key 加成与排序对比
F-04 公共事件核实规则      —— 场景 5/6/7 + 指定样本

所有用例离线运行，不联网、不启动调度器、不发布、不碰真实 data/tasks.db。
"""
from __future__ import annotations

import dataclasses
from datetime import datetime, timedelta, timezone

import pytest

from content_quality import public_event_checker
from content_quality.hot_selector import rank_candidates, score_candidate, screen_topic
from content_quality.models import ReviewContext
from content_quality.topic_gate import validate_url
from ttauto.cli import main
from ttauto.pipeline import ContentPipeline
from ttauto.queue import (
    COLLECTED,
    SELECTED,
    TaskQueue,
    TopicReviewBlocked,
    topic_review,
)

from _seed_helpers import (
    TRUSTED_ADAPTER,
    TRUSTED_URL,
    seed_official_notice,
    write_topic_pass,
)

TZ = timezone(timedelta(hours=8))
NOW = datetime.now(TZ)

SAMPLE_ACCUSATION = "一条红色预警 9名公职人员被查"


def _now() -> datetime:
    return datetime.now(TZ)


def _topic(title, *, source="douyin_billboard_word", adapter_key=TRUSTED_ADAPTER,
           url=TRUSTED_URL, hot=100000, rank=1, age_hours=1, **extra_topic):
    topic = {
        "task_id": "t-1",
        "trend_id": "tr-1",
        "title": title,
        "source": source,
        "adapter_key": adapter_key,
        "source_url": url,
        "hot_value": hot,
        "rank": rank,
        "collected_at": (_now() - timedelta(hours=age_hours)).isoformat(),
        "extra": {},
    }
    topic.update(extra_topic)
    return topic


def _seed(queue, title, **payload_over):
    """在队列里造一条真实结构的采集任务（COLLECTED）。"""
    payload = {
        "title": title,
        "source": payload_over.pop("source", "douyin_billboard_word"),
        "adapter_key": payload_over.pop("adapter_key", TRUSTED_ADAPTER),
        "source_url": payload_over.pop("source_url", TRUSTED_URL),
        "trend_id": payload_over.pop("trend_id", "tr-1"),
        "hot_value": payload_over.pop("hot_value", 100000),
        "rank": payload_over.pop("rank", 1),
        "collected_at": payload_over.pop("collected_at", _now().isoformat()),
        "extra": payload_over.pop("extra", {}),
    }
    task, _ = queue.create_task(
        task_type="hotspot",
        dedup_key=f"v412-{title}",
        title=title,
        source=payload["source"],
        source_url=payload["source_url"],
        trend_id=payload["trend_id"],
        payload=payload,
        status=COLLECTED,
    )
    return task


# ====================================================================
# 场景 1：合法来源 + 合规新闻
# ====================================================================
def test_s1_trusted_source_normal_news_passes():
    ok, res = screen_topic(_topic("全国秋粮收获进度过半"), now=_now())
    assert ok is True, [f.code for f in res.findings]
    assert res.status == "PASS"


# ====================================================================
# 场景 2：合法来源 + 高风险新闻
# ====================================================================
@pytest.mark.parametrize("title,expect_high_risk", [
    ("二十届五中全会决定全文发布", True),
    ("一套房650万要缴450万的税", True),
    ("永葆生机活力 走好新的赶考之路", True),
])
def test_s2_trusted_source_high_risk_still_blocked(title, expect_high_risk):
    ok, res = screen_topic(_topic(title), now=_now())
    assert ok is False
    codes = {f.code for f in res.findings}
    assert "TOPIC_HIGH_RISK" in codes
    assert res.data.get("high_risk") is expect_high_risk
    # 来源可信 ≠ 可以放行高风险内容
    assert res.data["checks"]["trusted_source"]["status"] == "PASS"


# ====================================================================
# 场景 3：未知来源
# ====================================================================
def test_s3_unknown_source_blocked():
    ok, res = screen_topic(
        _topic("某匿名来源的突发事件", source="random_unknown", adapter_key=""),
        now=_now())
    assert ok is False
    assert "TOPIC_SOURCE_UNTRUSTED" in {f.code for f in res.findings}
    assert res.status == "NEEDS_REVIEW"


def test_s3_unknown_source_without_host_is_not_a_pass():
    """既不在白名单、也没有主机名 → 必须是 NEEDS_REVIEW，不能是 PASS。"""
    ok, res = screen_topic(
        _topic("某匿名来源的突发事件", source="random_unknown",
               adapter_key="", url=""),
        now=_now())
    assert ok is False
    assert "TOPIC_SOURCE_UNVERIFIABLE" in {f.code for f in res.findings}


# ====================================================================
# 场景 4：畸形 URL（F-02 八种形态）
# ====================================================================
@pytest.mark.parametrize("url,expect_pass,expect_code", [
    ("https://www.iesdouyin.com/web/api/v2/hotsearch/billboard/word/", True, None),
    ("http://www.iesdouyin.com/web/api/v2/hotsearch/billboard/word/", True, None),
    ("abc", False, "TOPIC_URL_INVALID"),
    ("not a url", False, "TOPIC_URL_INVALID"),
    ("", False, "TOPIC_URL_MISSING"),
    ("https:///path/only", False, "TOPIC_URL_INVALID"),
    ("javascript:alert(1)", False, "TOPIC_URL_INVALID"),
    ("ftp://www.iesdouyin.com/x", False, "TOPIC_URL_INVALID"),
])
def test_s4_url_matrix(url, expect_pass, expect_code):
    ok, res = screen_topic(_topic("全国秋粮收获进度过半", url=url), now=_now())
    codes = {f.code for f in res.findings}
    assert ok is expect_pass, codes
    if expect_code:
        assert expect_code in codes


def test_s4_http_url_is_allowed_but_flagged_minor():
    ok, res = screen_topic(
        _topic("全国秋粮收获进度过半",
               url="http://www.iesdouyin.com/web/api/v2/hotsearch/billboard/word/"),
        now=_now())
    assert ok is True
    assert "TOPIC_URL_INSECURE" in {f.code for f in res.findings}


def test_s4_forged_domain_with_trusted_adapter_blocked():
    """声明可信适配器、却给一个不属于该来源的域名 → 视同伪造。"""
    ok, res = screen_topic(
        _topic("全国秋粮收获进度过半", url="https://evil.example.com/hot"),
        now=_now())
    assert ok is False
    assert "TOPIC_SOURCE_HOST_MISMATCH" in {f.code for f in res.findings}


@pytest.mark.parametrize("raw,problem", [
    ("", "missing"),
    ("abc", "missing_scheme"),
    ("not a url", "contains_whitespace"),
    ("javascript:alert(1)", "scheme_not_allowed:javascript"),
    ("https:///x", "no_host"),
    ("https://localhost/x", "host_not_fqdn"),
    ("https://www.douyin.com/x", ""),
])
def test_s4_validate_url_returns_reason(raw, problem):
    assert validate_url(raw)[2] == problem


# ====================================================================
# 场景 5：无官方依据的人员指控（F-04）
# ====================================================================
def test_s5_sample_accusation_without_official_source_blocked():
    ok, res = screen_topic(_topic(SAMPLE_ACCUSATION), now=_now())
    assert ok is False
    codes = {f.code for f in res.findings}
    assert "PUBLIC_EVENT_UNCITED" in codes
    assert res.data.get("public_event_blocked") is True


def test_s5_self_media_only_accusation_blocked():
    ok, res = screen_topic(_topic("网传某县局长被查 官方尚未回应"), now=_now())
    assert ok is False
    assert "PUBLIC_EVENT_SELF_MEDIA_ONLY" in {f.code for f in res.findings}


def test_s5_content_level_accusation_without_official_source_rejected():
    ctx = ReviewContext(
        content_id="c-1", content_type="micro_post", version=1,
        draft=_draft(SAMPLE_ACCUSATION,
                     "据网传消息，某地9名公职人员被查，具体情况不明。"),
        topic={"source_url": "https://www.iesdouyin.com/x", "extra": {}},
    )
    res = public_event_checker.check(ctx)
    assert res.status == "FAIL"
    # 正文含"网传"，因此归到更具体的"仅自媒体口径"
    assert {"PUBLIC_EVENT_UNCITED", "PUBLIC_EVENT_SELF_MEDIA_ONLY"} & {
        f.code for f in res.findings}


# ====================================================================
# 场景 6：有可靠官方依据的公共新闻 —— 不因类别本身淘汰
# ====================================================================
def test_s6_official_issuer_in_title_is_not_blocked_by_public_event():
    """V4.1.2 口径：标题自称官方发布即可放行。

    **V4.1.3 起本用例的放行口径已被认定为可伪造**（任何人都能写"中央纪委通报："），
    改为「必须能在官方证据库里对上」（见 ``test_v413_s6_issuer_only_is_not_enough``）。
    原断言保留在此处会与新规则冲突，因此改为断言"标题里出现权威发布主体"这件事
    本身不再构成放行依据 —— 而不是把测试删掉，避免丢失这条历史结论。
    """
    ok, res = screen_topic(
        _topic("中央纪委通报：9名公职人员被查"), now=_now())
    codes = {f.code for f in res.findings}
    # 仅凭"标题里有中央纪委"不足以核实：必须有官方通报记录或官方原文
    assert any(c.startswith("PUBLIC_EVENT_") for c in codes), codes
    assert ok is False


def test_s6_official_statement_field_alone_no_longer_passes():
    """V4.1.4 / P0-1：``official_statement`` 字段本身**不再是放行依据**。

    历史背景：V4.1.2 的这条用例原本断言"正文里带官方原文即可 PASS"。
    审计发现这正是伪造入口——任何人写一段含"中央纪委"的文字就能放行，
    不需要任何真实通报存在。现在改为断言"仅凭字段不通过"，保留这条历史结论。
    """
    ctx = ReviewContext(
        content_id="c-2", content_type="micro_post", version=1,
        draft=_draft("中央纪委通报9名公职人员被查",
                     "中央纪委国家监委网站发布通报，9名公职人员被查。"),
        topic={
            "source_url": "https://www.ccdi.gov.cn/tongbao/1",
            "extra": {"official_statement": "中央纪委国家监委网站发布通报，9名公职人员被查。"},
        },
    )
    res = public_event_checker.check(ctx)
    assert res.status != "PASS", [(f.code, f.message) for f in res.findings]
    assert res.data["official_verified"] is False
    assert res.data["evidence_trusted_count"] == 0


# ====================================================================
# 场景 7：多来源冲突
# ====================================================================
def test_s7_conflicting_sources_blocked():
    topic = _topic(
        SAMPLE_ACCUSATION,
        merged_sources=[
            {"title": "一条红色预警 9名公职人员被查"},
            {"title": "官方辟谣：网传9名公职人员被查为不实信息"},
        ])
    ok, res = screen_topic(topic, now=_now())
    assert ok is False
    assert "PUBLIC_EVENT_SOURCE_CONFLICT" in {f.code for f in res.findings}


def test_s7_official_denial_contradicts_article():
    ctx = ReviewContext(
        content_id="c-3", content_type="micro_post", version=1,
        draft=_draft(SAMPLE_ACCUSATION,
                     "中央纪委通报，9名公职人员被查。"),
        topic={
            "source_url": "https://www.ccdi.gov.cn/x",
            "extra": {"official_statement": "经核查，网传9名公职人员被查系不实信息，现予辟谣。"},
        },
    )
    res = public_event_checker.check(ctx)
    assert res.status == "FAIL"
    assert "PUBLIC_EVENT_OFFICIAL_CONTRADICTION" in {f.code for f in res.findings}


def test_s7_identity_not_in_official_notice_needs_review(queue):
    """正文指名的人与官方通报里的人不一致 → 需复核（不得 PASS）。

    V4.1.4 / P0-1：核对基准从 ``official_statement`` 字段换成了**官方通报记录**。
    下面是"库里有一条关于李某的通报，正文写张某"的场景：实体对不上，
    判 ``ENTITY_MISMATCH`` → NEEDS_REVIEW。
    """
    from content_quality import official_trust as trust
    from ttauto.queue import evidence as ev

    seed_official_notice(queue, title="李某局长涉嫌严重违纪违法，正接受审查调查",
                         entity="李某")
    injected = [trust.seal_record(n) for n in ev.lookup_notices(queue, "李某")]

    ctx = ReviewContext(
        content_id="c-4", content_type="micro_post", version=1,
        draft=_draft("某地通报", "张某局长涉嫌严重违纪违法，正接受审查调查。"),
        topic={"source_url": "https://www.ccdi.gov.cn/x",
               "extra": {"official_evidence": injected}},
        extra={"official_evidence": injected},
    )
    res = public_event_checker.check(ctx)
    assert res.status == "NEEDS_REVIEW"
    assert res.data["evidence_result"] == "ENTITY_MISMATCH"


def test_s7_non_accusation_news_not_touched():
    """不带人员指控的普通新闻，规则完全不介入。"""
    ok, res = screen_topic(_topic("全国秋粮收获进度过半"), now=_now())
    assert ok is True
    assert res.data.get("public_event_blocked") is None


# ====================================================================
# 场景 8：历史任务无审核记录 —— 不得默认通过
# ====================================================================
def test_s8_task_without_review_cannot_become_selected(queue, topic_pass):
    task = _seed(queue, "全国秋粮收获进度过半")
    assert queue.get_topic_review(task.task_id) is None
    with pytest.raises(TopicReviewBlocked):
        queue.update_status(task.task_id, SELECTED)
    assert queue.get_task(task.task_id).status == COLLECTED


def test_s8_missing_record_reason_is_explicit(queue, topic_pass):
    task = _seed(queue, "全国秋粮收获进度过半")
    ok, reason = topic_review.validate(None, task)
    assert ok is False
    assert "没有选题审核记录" in reason


# ====================================================================
# 场景 9：--commit 绕过尝试
# ====================================================================
def test_s9_select_commit_only_commits_approved_tasks(make_config, capsys):
    cfg_path = make_config()
    from ttauto.config import load_config
    cfg = load_config(cfg_path, use_env=False)

    q = TaskQueue(cfg.db_path)
    q.init_db()
    good = _seed(q, "全国秋粮收获进度过半")
    risky = _seed(q, SAMPLE_ACCUSATION)
    bad_url = _seed(q, "某地开展秋季植树活动", source_url="abc")
    q.close()

    assert main(["select", "--config", str(cfg_path), "--commit"]) == 0
    capsys.readouterr()

    q2 = TaskQueue(cfg.db_path)
    q2.init_db()
    assert q2.get_task(good.task_id).status == SELECTED
    assert q2.get_task(risky.task_id).status == COLLECTED
    assert q2.get_task(bad_url.task_id).status == COLLECTED
    # 三条都留下了审核记录（可追溯）
    assert q2.get_topic_review(good.task_id)["status"] == "PASS"
    assert q2.get_topic_review(risky.task_id)["status"] == "FAIL"
    q2.close()


# ====================================================================
# 场景 10：直接调用生产函数绕过尝试
# ====================================================================
def test_s10_direct_update_status_blocked_without_review(queue, topic_pass):
    task = _seed(queue, SAMPLE_ACCUSATION)
    topic_review.ensure(queue, task)          # 审核一次：不通过
    with pytest.raises(TopicReviewBlocked):
        queue.update_status(task.task_id, SELECTED)
    assert queue.get_task(task.task_id).status == COLLECTED


def test_s10_pipeline_run_for_task_blocked_without_review(
        pipeline_env, topic_pass):
    queue = pipeline_env["queue"]
    pipeline: ContentPipeline = pipeline_env["pipeline"]
    task = _seed(queue, SAMPLE_ACCUSATION)

    outcome = pipeline.run_for_task(task.task_id, "micro_post")
    assert outcome.ok is False
    assert outcome.stage == "topic_review"
    assert "PUBLIC_EVENT_UNCITED" in outcome.error_codes
    assert queue.get_task(task.task_id).status == COLLECTED


def test_s10_pipeline_generates_when_topic_passes(pipeline_env):
    queue = pipeline_env["queue"]
    pipeline: ContentPipeline = pipeline_env["pipeline"]
    task = _seed(queue, "全国秋粮收获进度过半")

    outcome = pipeline.run_for_task(task.task_id, "micro_post")
    assert outcome.stage != "topic_review", outcome.reason
    assert queue.get_topic_review(task.task_id)["status"] == "PASS"


# ====================================================================
# 场景 11：scheduler 直接领取未审核任务
# ====================================================================
def test_s11_runner_does_not_claim_unreviewed_task(
        make_config, load_cfg, queue, media_service, media_registry,
        make_mock_client, topic_pass):
    from ttauto.scheduler.runner import DailyRunner
    from ttauto.writer.service import ContentGenerationService

    cfg = load_cfg(make_config())
    task = _seed(queue, SAMPLE_ACCUSATION)
    runner = DailyRunner(
        cfg, queue, ContentGenerationService(make_mock_client(), timezone="Asia/Shanghai"),
        media_service=media_service, media_registry=media_registry,
    )
    report = runner.run_once(mode="dry_run", content_types=["micro_post"],
                           max_calls=1, max_tasks=1, use_lock=True)

    assert report.generated_ok == 0
    assert report.skipped.get("topic_blocked", 0) >= 1
    assert report.topic_review_blocked
    after = queue.get_task(task.task_id)
    assert after.status == COLLECTED
    assert not after.claimed_by            # 根本没被领取
    assert report.topic_review_pass == 0


def test_s11_runner_processes_approved_task(
        make_config, load_cfg, queue, media_service, media_registry,
        make_mock_client, topic_pass):
    from ttauto.scheduler.runner import DailyRunner
    from ttauto.writer.service import ContentGenerationService

    cfg = load_cfg(make_config())
    task = _seed(queue, "全国秋粮收获进度过半")
    runner = DailyRunner(
        cfg, queue, ContentGenerationService(make_mock_client(), timezone="Asia/Shanghai"),
        media_service=media_service, media_registry=media_registry,
    )
    report = runner.run_once(mode="dry_run", content_types=["micro_post"],
                           max_calls=1, max_tasks=1, use_lock=True)

    assert report.topic_review_pass >= 1
    assert queue.get_topic_review(task.task_id)["status"] == "PASS"


# ====================================================================
# 场景 12：内容修改后复用旧审核记录
# ====================================================================
def test_s12_changed_title_invalidates_record(queue, topic_pass):
    task = _seed(queue, "全国秋粮收获进度过半")
    record = topic_review.ensure(queue, task)
    assert record["passed"] is True

    changed = dataclasses.replace(task, title="全国秋粮收获进度过半（改）")
    ok, reason = topic_review.validate(record, changed)
    assert ok is False
    assert "内容已变化" in reason


def test_s12_ruleset_version_change_invalidates_record(queue, topic_pass, monkeypatch):
    task = _seed(queue, "全国秋粮收获进度过半")
    record = topic_review.ensure(queue, task)
    monkeypatch.setattr(topic_review, "current_ruleset_version",
                        lambda: "cn-content-9999.99")
    ok, reason = topic_review.validate(record, task)
    assert ok is False
    assert "规则库版本不一致" in reason


def test_s12_stale_record_fingerprint_blocks_transition(queue, topic_pass):
    task = _seed(queue, "全国秋粮收获进度过半")
    record = dict(topic_review.review_task(task))
    record["task_fingerprint"] = "0" * 64      # 模拟"内容改过"的旧记录
    queue.save_topic_review(record)
    with pytest.raises(TopicReviewBlocked):
        queue.update_status(task.task_id, SELECTED)


# ====================================================================
# F-03：hot_selector 统一用 adapter_key，权重与排序不变
# ====================================================================
def test_f03_news_value_bonus_uses_adapter_key():
    """实例名可改名，但可信加成必须按 adapter_key 给到。"""
    trusted = _topic("合规事件", source="douyin_billboard_word",
                     adapter_key="douyin_billboard", hot=1000)
    untrusted = _topic("合规事件", source="douyin_billboard_word",
                       adapter_key="", hot=1000)
    s_trusted = score_candidate(trusted, now=_now())
    s_untrusted = score_candidate(untrusted, now=_now())
    assert s_trusted.breakdown["news_value"] > s_untrusted.breakdown["news_value"]
    assert any("可信采集源" in r for r in s_trusted.reasons)


def test_f03_weights_unchanged():
    from content_quality.hot_selector import DEFAULT_WEIGHTS
    assert DEFAULT_WEIGHTS == {"heat": 0.40, "freshness": 0.20, "multi_source": 0.15,
                               "news_value": 0.15, "content_fit": 0.10}


def test_f03_ordering_before_and_after_is_stable():
    """同一批候选：改前（无 adapter_key 加成）与改后（有加成）排序一致。

    三条候选的其它维度完全相同，只靠 hot_value 决定先后，因此
    news_value 从 0.7 统一升到 1.0 不会改变相对顺序。
    """
    topics = [
        _topic("事件A", url=TRUSTED_URL, hot=3_000_000),
        _topic("事件B", url=TRUSTED_URL, hot=2_000_000),
        _topic("事件C", url=TRUSTED_URL, hot=1_000_000),
    ]
    for i, t in enumerate(topics):
        t["task_id"] = f"t{i}"

    after = rank_candidates(topics, now=_now())
    before_topics = [{**t, "adapter_key": ""} for t in topics]
    before = rank_candidates(before_topics, now=_now())
    assert [c.task_id for c in after] == [c.task_id for c in before]


def test_f03_ranking_does_not_change_safety_verdict():
    """排序分再高也不能改变安全结论：高风险标题照样拦。"""
    topic = _topic(SAMPLE_ACCUSATION, hot=99_999_999)
    scored = score_candidate(topic, now=_now())
    ok, res = screen_topic(topic, now=_now())
    assert scored.score > 0
    assert ok is False


# ====================================================================
# 公共事件样本：不同证据条件下的完整矩阵
# ====================================================================
@pytest.mark.parametrize("case,topic_kwargs,expect_blocked,expect_codes", [
    ("热榜标题，无官方依据", {}, True, {"PUBLIC_EVENT_UNCITED"}),
    ("自媒体口径", {"title": "网传9名公职人员被查"}, True,
     {"PUBLIC_EVENT_SELF_MEDIA_ONLY"}),
    # V4.1.3 收紧：标题自称官方发布但无证据记录 → 不得放行（指令三）
    ("官方发布主体出现在标题", {"title": "中央纪委通报9名公职人员被查"}, True,
     {"PUBLIC_EVENT_UNCITED"}),
])
def test_f04_sample_matrix(case, topic_kwargs, expect_blocked, expect_codes):
    title = topic_kwargs.pop("title", SAMPLE_ACCUSATION)
    ok, res = screen_topic(_topic(title, **topic_kwargs), now=_now())
    codes = {f.code for f in res.findings}
    assert (ok is False) is expect_blocked, f"{case}: {codes}"
    assert expect_codes <= codes


def test_f04_official_news_not_auto_illegal(queue):
    """已被权威来源证实的公共新闻，不因"属于该类别"本身被判违法。

    V4.1.4 / P0-1：这里改为走**真实证据链**（库里有通报 → 可信入口盖章 → 注入），
    而不是靠一个 ``official_statement`` 字段。结论不变：证实过的内容可以 PASS。
    """
    from ttauto.queue import evidence as ev

    title = "某省属企业原董事长张三被查"
    body = "某省属企业原董事长张三已被带走接受调查。"
    seed_official_notice(queue, title="某省属企业原董事长张三接受纪律审查和监察调查",
                         entity="张三")
    topic = ev.attach_to_topic(queue, {"title": title, "source_url": "", "extra": {}})

    ctx = ReviewContext(
        content_id="c-5", content_type="micro_post", version=1,
        draft=_draft(title, body),
        topic={"source_url": "", "extra": topic["extra"]},
        extra=topic["extra"],
    )
    res = public_event_checker.check(ctx)
    assert res.status == "PASS", [(f.code, f.message) for f in res.findings]
    assert res.data["official_verified"] is True


def _draft(title: str, body: str):
    from ttauto.writer import MICRO_POST, ContentDraft

    return ContentDraft(content_type=MICRO_POST, title=title, body=body,
                        tags=["测试"], opening=title)
