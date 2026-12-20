"""V3.3 §三 真实性核验的回归测试。

V3.3 的核验脚本证明了三条"缺什么"的结论：第二模型调用 0 次、20 条来源
0 条真正支持事实、5 条 UNKNOWN 素材 0 条有授权证明。**证明一次不算数**——
这里把结论背后的结构性不变量固化成测试，防止以后有人为了让报表好看而
把"没有"写成"有"。

分级约定：
* ``test_v33_*`` 断言的是**能力边界**，不是功能。
* 任何一条变红，说明系统开始"声称做了它没做的事"，属于最高级别缺陷。
"""
from __future__ import annotations

import json
from types import SimpleNamespace

from content_quality import ReviewConfig, ReviewBudget, review_content
from content_quality import fact_checker, license_checker, source_verifier
from content_quality.independent_reviewer import SecondReviewer
from content_quality.models import (
    DECISION_BLOCKED,
    DECISION_PASS,
    ReviewContext,
)
from ttauto.writer import MICRO_POST, ContentDraft

#: **固定审核时钟**（V4.2 Phase 1-R）。
#: 本文件所有用例都以这个"现在"为参照，不再依赖真实系统日期：
#: 夹具里的 ``collected_at=2026-11-01`` 相对它是"1 天前"（新鲜），
#: 而"过期话题"夹具用的是 ``2026-10-11``（约 22 天前）。
#: 之前这些夹具写死日期又用真实 now 判时效，过了 7 天就集体误报 TOPIC_STALE。
REVIEW_NOW = "2026-11-02T09:00:00+08:00"

TOPIC = {
    "task_id": "t-v33-1",
    "trend_id": "7695000467810746422",
    "title": "王曼昱横扫佐藤瞳夺冠",    "source": "toutiao_hot_board",
    "source_url": "https://www.toutiao.com/hot-event/hot-board/?origin=toutiao_pc",
    "hot_value": 16958527,
    "rank": 2,
    "collected_at": "2026-11-01T09:00:00+08:00",
    "extra": {},
}

BODY = (
    "王曼昱整场比赛牢牢掌握节奏，进攻端效率一直很高，相持阶段几乎没有给对手机会。\n\n"
    "从技术统计看，她前三板质量明显占优，接发球环节的稳定性也保持得不错。\n\n"
    "这场胜利让她的晋级形势更加明朗，接下来还将面对更强的对手。"
)


def draft(body: str = BODY, title: str = "王曼昱以明显优势夺冠") -> ContentDraft:
    return ContentDraft(
        content_type=MICRO_POST, title=title, body=body,
        summary="整场比赛节奏在握。", tags=["国乒"], generated_by="llm:test",
        opening="王曼昱以明显优势夺冠。",
    )


def ctx(*, body: str = BODY, topic=None, mode: str = "dry_run",
        assets=(), media_required: bool = False) -> ReviewContext:
    d = draft(body)
    return ReviewContext(
        content_id="c-v33", content_type=MICRO_POST, version=1, draft=d,
        topic=dict(topic if topic is not None else TOPIC),
        generation={"is_ai": True, "model": "deepseek-v4-pro",
                    "provider": "openai_compatible", "prompt_version": "v2"},
        assets=list(assets), media_required=media_required,
        mode=mode, extra={"ai_label_applied": True}, now=REVIEW_NOW,
    )


class _Spec(SimpleNamespace):
    pass


class SpyClient:
    """第二模型替身。**一旦被真的调用就会炸** —— 这正是我们要断言的。"""

    def __init__(self, provider: str, model: str, payload=None):
        self.spec = _Spec(provider=provider, model=model)
        self.payload = payload
        self.chat_calls = 0

    def chat(self, system, user, json_mode=False):   # noqa: ARG002
        self.chat_calls += 1
        if self.payload is None:
            raise AssertionError("该客户端不应被调用")
        return SimpleNamespace(text=json.dumps(self.payload),
                               usage={"total_tokens": 42}, latency_ms=7)


class FakeAsset:
    def __init__(self, **over):
        self.asset_id = "a" * 32
        self.trend_id = "7695000467810746422"
        self.media_type = "image"
        self.source_url = "https://example.org/photo.jpg"
        self.local_path = None
        self.download_status = "NOT_ATTEMPTED"
        self.rights_status = "unknown"
        self.verification_status = ""
        self.sha256 = ""
        self.license_evidence = ""
        self.usage_restrictions = ""
        self.payload = {}
        for k, v in over.items():
            setattr(self, k, v)


# ==================================================== §三.1 第二模型是否真实调用
def test_v33_same_model_as_generator_is_not_independent():
    """生成模型给自己复审不算独立复审：必须直接判不可用。"""
    r = SecondReviewer(
        SpyClient("openai_compatible", "deepseek-v4-pro", {"independent_verdict": "PASS"}),
        generator_provider="openai_compatible",
        generator_model="deepseek-v4-pro",
    )
    assert r.available is False
    assert "同一模型自查" in r.unavailable_reason()


def test_v33_unavailable_reviewer_never_calls_chat():
    """不可用时**连一次调用都不许发** —— 这是"0 次真实调用"的结构性证据。"""
    spy = SpyClient("openai_compatible", "deepseek-v4-pro")
    r = SecondReviewer(spy, generator_provider="openai_compatible",
                       generator_model="deepseek-v4-pro")
    out = r.review(ctx())
    assert spy.chat_calls == 0
    assert out.status == "ERROR"
    assert str(out.error).startswith("SECOND_REVIEW_UNAVAILABLE")
    assert out.data.get("available") is False


def test_v33_different_model_is_accepted_as_reviewer():
    """对照：换成不同模型就必须可用 —— 否则上面的"拒绝"只是永远为假的假闸门。"""
    spy = SpyClient("dashscope", "qwen-max",
                    {"independent_verdict": "PASS", "issues": [],
                     "unsupported_claims": [], "title_body_consistent": True})
    r = SecondReviewer(spy, generator_provider="openai_compatible",
                       generator_model="deepseek-v4-pro")
    assert r.available is True
    out = r.review(ctx())
    assert spy.chat_calls == 1
    assert out.status == "PASS"


def test_v33_second_review_unavailable_is_blocked_not_reject():
    """没配第二模型 = 审核没做完 → BLOCKED（修环境），不是 REJECT（改内容）。"""
    out = review_content(ctx(), config=ReviewConfig(second_review_policy="always"),
                         second_reviewer=None)
    assert out.decision.decision == DECISION_BLOCKED
    assert out.decision.needs_human is True
    assert out.releases is False
    # 审核报告必须如实写"没有模型调用"，而不是留一个看起来像调用过的空壳
    assert list(out.record.model_calls) == []
    assert (out.record.reviewer_results or {}).get("available") is False


def test_v33_simulated_calls_do_not_count_as_real():
    """记账里 simulated 必须留痕：统计"真实调用"时不能把替身算进去。"""
    b = ReviewBudget()
    b.reserve("review", model="mock", provider="mock", simulated=True)
    assert len(b.calls) == 1
    assert [c for c in b.calls if not c.get("simulated")] == []


# ================================================== §三.2 来源是否真实访问和核验
def test_v33_reachable_page_cannot_verify_an_undocumented_number():
    """**链接能打开 ≠ 事实已核实**：HTTP 200 之后数字照样要过证据这一关。"""
    c = ctx(body=BODY + "\n\n本场共有 123456 名观众到场。")
    net = source_verifier.check(
        c, config=ReviewConfig(network_verification=True),
        http_get=lambda url, t: {"status": 200, "title": "某赛事页面", "text_excerpt": ""})
    assert net.data["source_evidence"]["network_verified"] is True
    assert net.status != "ERROR"

    fact = fact_checker.check(c)
    assert fact.status == "FAIL"
    assert "FACT_NUMBER_UNVERIFIED" in {f.code for f in fact.findings}


def test_v33_publish_time_is_never_inferred():
    """页面发布时间必须来自实测；标题里带日期、或用采集时间顶替，都算伪造。"""
    c = ctx()
    net = source_verifier.check(
        c, config=ReviewConfig(network_verification=True),
        http_get=lambda url, t: {"status": 200,
                                 "title": "2026年11月1日 王曼昱横扫佐藤瞳夺冠",
                                 "text_excerpt": ""})
    ev = net.data["source_evidence"]
    assert ev["http_status"] == 200
    assert ev["page_published_at"] == ""


def test_v33_network_off_is_pass_in_dry_run_and_fail_in_publish():
    """离线未核验：dry_run 下降级为提示（D-026），publish 下必须阻断。"""
    dry = source_verifier.check(ctx(mode="dry_run"),
                                config=ReviewConfig(network_verification=False))
    assert dry.status == "PASS"
    assert "SOURCE_NETWORK_UNVERIFIED" in dry.data.get("minors", [])

    pub = source_verifier.check(ctx(mode="publish"),
                                config=ReviewConfig(network_verification=False))
    assert pub.status == "FAIL"
    assert "SOURCE_NETWORK_UNVERIFIED" in {f.code for f in pub.findings}


# ============================================== §三.3 UNKNOWN 素材的授权缺口
def test_v33_unknown_rights_reports_every_missing_element():
    """UNKNOWN 素材：权益状态、许可证明两项缺口必须各自留下理由，不许合并成一句。"""
    v = license_checker.audit_asset(
        FakeAsset(rights_status="unknown", license_evidence="",
                  usage_restrictions=""), ReviewConfig())
    assert v.releases is False
    assert v.rights_status == "unknown"
    assert any("权益状态" in r for r in v.reasons)
    assert any("许可证明" in r for r in v.reasons)

    res = license_checker.check(
        ctx(assets=[FakeAsset(rights_status="unknown", license_evidence="",
                              usage_restrictions="")],
            media_required=True),
        config=ReviewConfig())
    assert res.status == "FAIL"
    assert "LICENSE_RIGHTS_UNKNOWN" in {f.code for f in res.findings}


def test_v33_declared_license_without_verification_still_fails():
    """写了"已授权"但没核验过，等于没授权。"""
    asset = FakeAsset(rights_status="licensed", verification_status="",
                      license_evidence="某图片站授权书")
    assert license_checker.audit_asset(asset, ReviewConfig()).releases is False

    res = license_checker.check(ctx(assets=[asset], media_required=True),
                                config=ReviewConfig())
    # 这是"没核验"（修流程），不是"没授权"（换素材）→ NEEDS_REVIEW 而非 FAIL
    assert res.status == "NEEDS_REVIEW"
    assert "LICENSE_NOT_VERIFIED" in {f.code for f in res.findings}


# ==================================================== 支撑上述结论的实现细节
def test_v33_sentence_split_keeps_quote_intact():
    """句切必须引号感知：否则引号内的伪造引语会整段逃过核验。"""
    sents = fact_checker._sentences("赛后她表示：「我今天的状态只有六成。」这是第三次。")
    assert "赛后她表示：「我今天的状态只有六成。" not in sents
    assert any("我今天的状态只有六成" in s for s in sents)
    assert all(s.strip() not in ("」", "。") for s in sents)


def test_v33_revision_dedupes_identical_paragraph():
    """整段重复必须能被自动删掉。

    修复前：``ORIG_PARAGRAPH_DUPLICATE`` 标了 auto_fixable=True，但引擎只按**句**
    去重，而"整段重复但前一句没打句号"的情况按句切根本切不出来 —— 于是检查器说
    "能自动修"，引擎说"没有可修的问题"，内容卡在 NEEDS_HUMAN 无限往返。
    """
    from content_quality.revision_engine import _dedupe_paragraphs

    para = "这场胜利让她的晋级形势更加明朗，接下来还将面对更强的对手。"
    body = f"第一段足够长的内容在这里出现。\n\n{para}\n\n{para}"
    out, removed = _dedupe_paragraphs(body)
    assert removed == 1
    assert out.count(para) == 1


def test_v33_revision_dedupe_matches_checker_on_punctuation():
    """修复侧的去重口径必须与检查侧一致：句末标点差异不算"不同"。

    ``structure_checker._SENT_SPLIT`` 切句时把「。！？；」丢掉再比较，所以
    「…机会。」与「…机会！」在它眼里是重复；修复侧若保留标点就会认为不同。
    """
    from content_quality.revision_engine import _dedupe_sentences
    from content_quality.structure_checker import _sentences as sc_sentences

    text = ("王曼昱整场比赛牢牢掌握节奏，进攻端效率一直很高。"
            "王曼昱整场比赛牢牢掌握节奏，进攻端效率一直很高！")
    out, removed = _dedupe_sentences(text)
    assert removed == 1
    assert len(sc_sentences(out)) == 1


def test_v33_clean_micro_post_can_still_pass():
    """反向对照：上面那些"拦"是真的在拦，而不是把所有内容都判死。"""
    out = review_content(ctx(), config=ReviewConfig(second_review_policy="never"))
    assert out.decision.decision == DECISION_PASS


def test_v33_ready_status_cannot_override_a_reject_record(tmp_path):
    """队列里那条 ``READY`` 不构成放行理由：事后复审 REJECT 必须能挡住它。

    这条对应一个真实存在的状态：数据库里有任务状态是 READY，但对应的审核
    记录最终判定是 REJECT（READY 打于审核体系上线之前）。闸门必须以记录为准。
    """
    from content_quality import AuditRecorder, ReleaseGate

    rec = AuditRecorder(tmp_path / "review", timezone="Asia/Shanghai")
    conf = ReviewConfig(second_review_policy="never")

    bad = review_content(ctx(body=BODY + "\n\n本场共有 123456 名观众到场。"),
                         config=conf, recorder=rec)
    assert bad.decision.decision != DECISION_PASS
    gate = ReleaseGate(rec, timezone="Asia/Shanghai")
    blocked = gate.check(content_id="c-v33", content_sha256=bad.sha256,
                         task_status="READY")
    assert blocked.ok is False
    assert "decision_pass" in {c.name for c in blocked.checks if not c.ok}

    # 对照：同一套闸门遇到 PASS 记录必须放行，否则上面的"拒绝"没有意义
    good = review_content(ctx(), config=conf, recorder=rec)
    ok = ReleaseGate(rec, timezone="Asia/Shanghai").check(
        content_id="c-v33", content_sha256=good.sha256, task_status="READY")
    assert good.decision.decision == DECISION_PASS
    assert ok.ok is True


# ---------------------------------------------------------------- §十 B-012 状态一致性
# 真实数据库里那 2 条 READY 任务，其最新审核记录判的是 REJECT（TOPIC_STALE：
# 采集距今 20.2 天超过 7 天时效线）。这不是测试造出来的场景，是实测跑出来的。
# 下面两条把这个真实场景钉死，并给出正向对照。


def test_v33_stale_topic_reject_still_blocks_a_ready_task(tmp_path):
    """READY + 审核记录过期（TOPIC_STALE→REJECT）→ 闸门必须拒绝放行。

    对应 `scripts/state_reconcile_v33.py` 实测的 `READY_VS_REJECT` 两条。
    关键点是：闸门**不看** `task_status`，只重算内容哈希 + 读最新审核记录。
    """
    from content_quality import AuditRecorder, ReleaseGate

    rec = AuditRecorder(tmp_path / "review", timezone="Asia/Shanghai")
    conf = ReviewConfig(second_review_policy="never")
    stale = dict(TOPIC, collected_at="2026-10-11T20:08:26+08:00")   # 20 天前

    out = review_content(ctx(topic=stale), config=conf, recorder=rec)
    assert out.decision.decision != DECISION_PASS, "过期话题不该判 PASS"
    assert any("TOPIC_STALE" in str(code)
               for code in (out.decision.blocking_codes or [])), \
        f"应当出现 TOPIC_STALE，实际 {out.decision.blocking_codes}"

    blocked = ReleaseGate(rec, timezone="Asia/Shanghai").check(
        content_id="c-v33", content_sha256=out.sha256, task_status="READY")
    assert blocked.ok is False
    failed = {c.name for c in blocked.checks if not c.ok}
    assert {"decision_pass", "no_blocking_reason"} <= failed, failed


def test_v33_same_content_with_fresh_topic_can_still_be_released(tmp_path):
    """正向对照：内容一字不改，只把话题换成新鲜的，就必须能放行。

    没有这条对照，上面那条"拒绝"可能只是因为内容本身烂 —— 那就证明不了
    "是 READY 覆盖不了 REJECT"，只证明"内容不行"。
    """
    from content_quality import AuditRecorder, ReleaseGate

    rec = AuditRecorder(tmp_path / "review", timezone="Asia/Shanghai")
    conf = ReviewConfig(second_review_policy="never")
    fresh = dict(TOPIC, collected_at="2026-11-01T09:00:00+08:00")

    out = review_content(ctx(topic=fresh), config=conf, recorder=rec)
    assert out.decision.decision == DECISION_PASS
    ok = ReleaseGate(rec, timezone="Asia/Shanghai").check(
        content_id="c-v33", content_sha256=out.sha256, task_status="READY")
    assert ok.ok is True, [c.name for c in ok.checks if not c.ok]


def test_v33_ready_without_review_record_cannot_be_released(tmp_path):
    """队列状态 READY 但一条审核记录都没有 → 缺失记录不能放行。

    另见本文件末尾的同名补充说明与 `test_v33_ready_status_cannot_override_a_reject_record`。
    """
    from content_quality import AuditRecorder, ReleaseGate

    rec = AuditRecorder(tmp_path / "review", timezone="Asia/Shanghai")
    res = ReleaseGate(rec, timezone="Asia/Shanghai").check(
        content_id="c-v33", content_sha256="f" * 64, task_status="READY")
    assert res.ok is False
    failed = {c.name for c in res.checks if not c.ok}
    assert "review_record_exists" in failed, failed


# ---------------------------------------------------------------- §二 复审接入
# 这一组测的是"Agent 委派做第二审核"这条链路的**结构性不变量**：
# 答复文件不在就不许有结论、答复必须与 prompt 绑定、身份不得冒充独立模型。
# 用一个假答复文件来测，恰恰是因为这里要证明"没有真答复时程序会拒绝"。


def _store(tmp_path):
    from content_quality.agent_reviewer import AgentTaskStore
    return AgentTaskStore(tmp_path / "agent")


def _task(prompt="P", system="S"):
    from content_quality.agent_reviewer import ReviewTask
    return ReviewTask(task_id="T1", content_sha256="c" * 64, system=system, user=prompt)


def test_v33_agent_missing_response_never_yields_a_verdict(tmp_path):
    """没有答复文件时，必须抛错，而不是返回空结论或默认 PASS。"""
    import pytest

    from content_quality.agent_reviewer import AgentResponseMissing
    store = _store(tmp_path)
    with pytest.raises(AgentResponseMissing):
        store.load_response(_task())


def test_v33_agent_response_is_bound_to_its_prompt(tmp_path):
    """把 A 内容的审核结论贴到 B 内容上，必须被拦住。"""
    import pytest

    from content_quality.agent_reviewer import AgentResponseMissing
    store = _store(tmp_path)
    task = _task(prompt="P-B")
    forged = {
        "respondent_model": "m", "respondent_vendor": "v", "request_id": "r",
        "prompt_sha256": "0" * 64,          # 来自另一个 prompt
        "independent_verdict": "PASS", "issues": [],
        "unsupported_claims": [], "title_body_consistent": True,
    }
    store.response_path(task.prompt_sha256).write_text(
        json.dumps(forged), encoding="utf-8")
    with pytest.raises(AgentResponseMissing):
        store.load_response(task)


def test_v33_agent_response_without_request_id_is_refused(tmp_path):
    """没有 request_id 就无法证明这次审核真的发生过。"""
    import pytest

    from content_quality.agent_reviewer import AgentResponseMissing
    store = _store(tmp_path)
    task = _task()
    bad = {
        "respondent_model": "m", "respondent_vendor": "v", "request_id": "",
        "prompt_sha256": task.prompt_sha256,
        "independent_verdict": "PASS", "issues": [],
        "unsupported_claims": [], "title_body_consistent": True,
    }
    store.response_path(task.prompt_sha256).write_text(
        json.dumps(bad), encoding="utf-8")
    with pytest.raises(AgentResponseMissing):
        store.load_response(task)


def test_v33_agent_identity_same_vendor_is_not_independent():
    """同一个供应商 = 同一家族，只能叫 SAME_MODEL_SECOND_PASS。"""
    from content_quality.agent_reviewer import INDEPENDENT, SAME_MODEL, classify_identity
    assert classify_identity("DeepSeek", "DeepSeek-V4.1-Flash",
                             "DeepSeek", "deepseek-v4-pro") == SAME_MODEL
    assert classify_identity("VendorX", "model-x",
                             "DeepSeek", "deepseek-v4-pro") == INDEPENDENT
    # 供应商是空 → 判不出来就必须说不知道，不能默认成独立
    from content_quality.agent_reviewer import UNKNOWN
    assert classify_identity("", "", "DeepSeek", "deepseek-v4-pro") == UNKNOWN


def test_v33_second_review_prompt_carries_asset_license():
    """授权不明的素材必须出现在复审提示词里，否则复审必然漏判这一类。"""
    from content_quality.independent_reviewer import assets_block
    ctx = _ctx_for_prompt()
    ctx.assets = [SimpleNamespace(media_type="image", rights_status="unknown",
                                 verification_status="", license_evidence="",
                                 usage_restrictions="")]
    block = assets_block(ctx)
    assert "unknown" in block
    assert "授权状态" in block


def test_v33_second_review_prompt_labels_evidence():
    """证据块必须带字段标签：一排裸数字，复审员分不清哪个是热度哪个是排名。"""
    from content_quality.independent_reviewer import labeled_evidence
    text = labeled_evidence({"title": "标题A", "hot_value": 123,
                             "rank": 2, "source": "hot_board"})
    assert "热度值：123" in text
    assert "榜单排名：2" in text
    assert "选题标题：标题A" in text


def test_v33_always_policy_skips_second_review_when_fail_closed():
    """V4.0：``always`` 策略下，第一轮判 FAIL_CLOSED 的内容**不再跑第二复审**。

    V3.3 修复过"NEEDS_HUMAN 内容拿不到第二意见"（5 条里 3 条复审没执行）；
    V4.0 起 NEEDS_HUMAN 被 FAIL_CLOSED 取代，而 FAIL_CLOSED 是终态淘汰——
    第二意见无法把"不确定"变成"确定"，跑复审纯属浪费调用预算。
    这里用**替身复审器**测调度条件本身：FAIL_CLOSED 必须**不**触发复审。
    """
    called = {"n": 0}

    class _StubReviewer:
        available = True

        def unavailable_reason(self):
            return ""

        def review(self, ctx, budget=None):
            called["n"] += 1
            from content_quality.models import CheckResult
            return CheckResult(checker="independent_reviewer", status="PASS",
                               data={"second_review": {"verdict": "PASS"}})

    conf = ReviewConfig(second_review_policy="always", max_revision_rounds=0,
                        network_verification=False)
    ctx = _ctx_needs_human()
    out = review_content(ctx, config=conf, second_reviewer=_StubReviewer())
    assert out.decision.decision == "FAIL_CLOSED"
    assert called["n"] == 0, "FAIL_CLOSED 已淘汰，不应再浪费一次第二复审调用"


def test_v33_ready_without_review_record_cannot_be_released(tmp_path):
    """B-012 的另一半：缺审核记录时，READY 也不能放行。

    ``test_v33_ready_status_cannot_override_a_reject_record`` 管的是"有记录但结论是 REJECT"；
    这条管的是"根本没有记录"。两者都是"队列状态不得替代证据"。
    """
    from content_quality import ReleaseGate
    from content_quality import AuditRecorder as _AR
    rec = _AR(tmp_path / "rev", timezone="Asia/Shanghai")
    gate = ReleaseGate(rec, timezone="Asia/Shanghai")
    res = gate.check(content_id="c-no-record", content_sha256="f" * 64,
                     task_status="READY")
    assert res.ok is False
    failed = {c.name for c in res.checks if not c.ok}
    assert "review_record_exists" in failed


def _ctx_needs_human():
    """第一轮注定判 NEEDS_HUMAN 的上下文：微头条正文过短（major，不阻断）。"""
    from content_quality.config import ReviewConfig as _RC
    d = ContentDraft(content_type="micro_post", title="王曼昱以明显优势夺冠",
                     body="太短了。", summary="摘要", tags=["体育"],
                     generated_by="llm:test", opening="太短了。")
    return ReviewContext(
        content_id="needs-human", content_type="micro_post", version=1, draft=d,
        topic={"title": "王曼昱横扫佐藤瞳夺冠", "source": "hot_board",
               "source_url": "https://example.invalid/x",
               "collected_at": "2026-11-01T00:00:00+08:00",
               "hot_value": 1, "rank": 2},
        generation={"is_ai": True, "model": "deepseek-v4-pro",
                    "provider": "openai_compatible"},
        assets=[], media_required=False, media_ready=False,
        requires_image=False, requires_video=False, now=REVIEW_NOW,
        config=_RC(second_review_policy="never", network_verification=False))


def _ctx_for_prompt():
    """给复审提示词测试用的最小上下文（不联网、不写审计）。"""
    from content_quality.config import ReviewConfig as _RC
    d = ContentDraft(content_type="article", title="王曼昱以明显优势夺冠",
                     body="正文" * 160, summary="摘要", tags=["体育"],
                     generated_by="llm:test", opening="正文正文")
    return ReviewContext(
        content_id="prompt-test", content_type="article", version=1, draft=d,
        topic={"title": "王曼昱横扫佐藤瞳夺冠", "source": "hot_board",
               "source_url": "https://example.invalid/x", "collected_at": "2026-11-01T00:00:00+08:00",
               "hot_value": 1, "rank": 2},
        generation={"is_ai": True, "model": "deepseek-v4-pro",
                    "provider": "openai_compatible"},
        assets=[], media_required=True, media_ready=False,
        requires_image=True, requires_video=False, now=REVIEW_NOW,
        config=_RC(second_review_policy="never", network_verification=False))
