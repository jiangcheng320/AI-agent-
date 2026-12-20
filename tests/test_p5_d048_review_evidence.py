"""D-048 第 1 项：审核编排器与 C2/C3 共用 D-045/D-046 白名单和正文证据。

夹具来自演练库 tasks_d047.db 的两篇已生成稿件（只读副本抽取，不改原库）。
原 /workspace/rehearsal/d047/out/ 目录在本轮开始时已不在，改用库内
payload.content，与当时稿件同一份正文。
"""
from __future__ import annotations

import json
import types
from pathlib import Path

import pytest

from content_quality import fact_checker as fc, source_registry as sr
from content_quality.models import ReviewContext, draft_from_dict
from content_quality.orchestrator import ReviewOrchestrator
from ttauto import cli
from ttauto.config import adapter_key_by_name, load_config
from ttauto.pipeline import topic_from_task
from ttauto.validator import check_fact_verifiability
from ttauto.writer import ContentDraft

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests" / "fixtures" / "d048_articles" / "tasks.json"
NOW = "2026-11-22T06:04:00+08:00"

ARTICLES = json.loads(FIXTURE.read_text(encoding="utf-8"))


def _cfg():
    return load_config(ROOT / "config.yaml", use_env=False)


def _task(rec):
    row = dict(rec["row"])
    return types.SimpleNamespace(**row, payload=rec["payload"])


def _draft(rec):
    return draft_from_dict(rec["payload"]["content"])


def _c2(topic, draft, now=NOW):
    ctx = ReviewContext(
        content_id="d048", content_type="article", version=1,
        draft=draft, topic=topic, mode="dry_run", timezone="Asia/Shanghai",
        requires_image=False, now=now,
    )
    return fc.check(ctx)


def _c3(topic, draft):
    return check_fact_verifiability(
        ContentDraft("article", title=draft.title, body=draft.body,
                     summary=getattr(draft, "summary", "")),
        topic,
    )


def _orch_fact(topic, draft):
    ctx = ReviewContext(
        content_id="d048", content_type="article", version=1,
        draft=draft, topic=topic, mode="dry_run", timezone="Asia/Shanghai",
        requires_image=False, now=NOW,
    )
    rec = ReviewOrchestrator(timezone="Asia/Shanghai").review(ctx)
    return rec.checks["fact_checker"]


@pytest.mark.parametrize("rec", ARTICLES, ids=lambda r: r["task_id"][:8])
def test_cq_review_topic_matches_pipeline_and_includes_news(rec):
    """1c0c5ea：cq review 与流水线共用 topic_from_task，news 进得了证据。"""
    cfg = _cfg()
    lookup = adapter_key_by_name(cfg)
    task = _task(rec)
    t_cq = cli._cq_review_topic(task, lookup)
    t_pipe = topic_from_task(task, adapter_lookup=lookup)
    assert t_cq["news"] == t_pipe["news"]
    assert t_cq.get("merged_sources") == t_pipe.get("merged_sources")
    assert t_cq["news"] and t_cq["news"].get("content")
    # 旧入口不透传 news：锁定这一缺口已被堵住
    t_old = cli._cq_topic_from_task(task, lookup)
    assert not t_old.get("news")


@pytest.mark.parametrize("rec", ARTICLES, ids=lambda r: r["task_id"][:8])
def test_three_layers_share_body_evidence_and_fact_findings(rec):
    cfg = _cfg()
    lookup = adapter_key_by_name(cfg)
    task, draft = _task(rec), _draft(rec)
    topic = cli._cq_review_topic(task, lookup)
    r2 = _c2(topic, draft)
    r3 = _c3(topic, draft)
    orch = _orch_fact(topic, draft)
    policy = r2.data["evidence_policy"]
    assert policy["included_body"] is True, policy
    assert policy["reason"] == "ok"
    assert policy["source_grade"] == "SOURCE_APPROVED"
    assert r2.status == orch.status
    assert [f.code for f in r2.findings] == [f.code for f in orch.findings]
    # 数字/引语：C3 不得在 C2 已拦（UNVERIFIED）的句子上放行
    c3_codes = {i.code for i in r3.issues}
    for cl in r2.data["claims"]:
        if cl["verification_status"] == "UNVERIFIED":
            # 该句若含阿拉伯数字或引语，C3 也应拦住或同样没有放过
            text = cl["claim_text"]
            if any(ch.isdigit() for ch in text) or "「" in text or "“" in text:
                one = check_fact_verifiability(
                    ContentDraft("article", title="t", body=text), topic)
                assert any(i.code == "UNVERIFIED_SPECIFIC_CLAIM" for i in one.issues) or not any(
                    ch.isdigit() for ch in text
                ), text[:80]


def test_contiguous_quote_in_body_verifies_in_all_three_layers():
    rec = ARTICLES[0]
    cfg = _cfg()
    topic = topic_from_task(_task(rec), adapter_lookup=adapter_key_by_name(cfg))
    body = topic["news"]["content"]
    # 「云顶巅峰赛季」在原文中连续出现
    assert "云顶巅峰赛季" in body
    draft = ContentDraft("article", title="t", body='场馆发布了“云顶巅峰赛季”赛程。')
    r2 = _c2(topic, draft)
    statuses = {c["verification_status"] for c in r2.data["claims"] if "云顶巅峰赛季" in c["claim_text"]}
    assert statuses == {"VERIFIED"}
    assert "FACT_FAKE_QUOTE" not in {f.code for f in r2.findings}
    assert _orch_fact(topic, draft).status == r2.status
    r3 = _c3(topic, draft)
    assert not any(i.code == "UNVERIFIED_SPECIFIC_CLAIM" for i in r3.issues)


def test_noncontiguous_or_missing_quote_still_blocked():
    rec = ARTICLES[0]
    cfg = _cfg()
    topic = topic_from_task(_task(rec), adapter_lookup=adapter_key_by_name(cfg))
    # 把原文里不相邻的两段拼成一句引语，原文并不连续出现
    draft = ContentDraft("article", title="t",
                         body='有人表示：“云顶滑雪公园青奥会资格赛测试”。')
    quoted = "云顶滑雪公园青奥会资格赛测试"
    assert quoted not in topic["news"]["content"]
    r2 = _c2(topic, draft)
    assert "FACT_FAKE_QUOTE" in {f.code for f in r2.findings}
    assert r2.status == "FAIL"
    assert _orch_fact(topic, draft).status == "FAIL"


def test_residual_c2_yuji_kept_in_draft_verified_d051():
    """D-051 第 2 项（反转，原名 ``test_residual_c2_partial_not_loosened_to_match_c3``）：
    稿件句自身保留了「预计」（与来源句同族的不确定表述）→ 不再记 FACT_EVIDENCE_UNCERTAIN，
    C2 VERIFIED；C3 仍通过。稿件去掉「预计」仍拦，见 tests/test_p5_d051_r0_hedge.py。

    原锁定说明：对齐只能靠放宽 C2 或给 C3 加新规则。本轮不放宽，先锁定现状等裁定。
    """
    rec = next(r for r in ARTICLES if r["task_id"].startswith("0fa2b126"))
    cfg = _cfg()
    topic = topic_from_task(_task(rec), adapter_lookup=adapter_key_by_name(cfg))
    text = "预计将有来自12至13个国家和地区的160至180名运动员及随队官员参赛。"
    draft = ContentDraft("article", title="t", body=text)
    r2 = _c2(topic, draft)
    st = {c["verification_status"] for c in r2.data["claims"] if any(ch.isdigit() for ch in c["claim_text"])}
    # D-051：旧断言为 ``"PARTIALLY_VERIFIED" in st`` 与 ``"FACT_EVIDENCE_UNCERTAIN" in codes``
    assert st == {"VERIFIED"}
    assert "FACT_EVIDENCE_UNCERTAIN" not in {f.code for f in r2.findings}
    r3 = _c3(topic, draft)
    assert not any(i.code == "UNVERIFIED_SPECIFIC_CLAIM" for i in r3.issues)


def test_residual_c2_partial_speculation_zhejiuweizhe_not_loosened():
    """残留分歧（不放宽 C2）：稿件含「这意味着」→ C2 PARTIAL（FACT_SPECULATION_AS_FACT）；C3 无对应规则仍通过。"""
    rec = next(r for r in ARTICLES if r["task_id"].startswith("a13c441b"))
    cfg = _cfg()
    topic = topic_from_task(_task(rec), adapter_lookup=adapter_key_by_name(cfg))
    text = "这意味着总决赛表现不仅关系到单站荣誉，也会对选手的年度排名和后续发展产生更直接的影响。"
    draft = ContentDraft("article", title="t", body=text)
    r2 = _c2(topic, draft)
    st = {c["verification_status"] for c in r2.data["claims"] if "这意味着" in c["claim_text"]}
    assert "PARTIALLY_VERIFIED" in st
    assert "FACT_SPECULATION_AS_FACT" in {f.code for f in r2.findings}
    r3 = _c3(topic, draft)
    assert not any(i.code == "UNVERIFIED_SPECIFIC_CLAIM" for i in r3.issues)


def test_residual_c2_yuji_youth_event_kept_in_draft_verified_d051():
    """D-051 第 2 项（反转，原名 ``test_residual_c2_partial_yuji_youth_event_not_loosened``）：
    稿件句自身保留了「预计」→ 不再记 FACT_EVIDENCE_UNCERTAIN，C2 VERIFIED；C3 仍通过。
    即试写 d050b 滑雪稿「…预计将有20至30个国家和地区的300余名青年选手参赛…」的 R0 误报。

    原锁定说明：残留分歧（不放宽 C2）：另一句含「预计」→ C2 PARTIAL（FACT_EVIDENCE_UNCERTAIN）；C3 无对应规则仍通过。
    """
    rec = next(r for r in ARTICLES if r["task_id"].startswith("0fa2b126"))
    cfg = _cfg()
    topic = topic_from_task(_task(rec), adapter_lookup=adapter_key_by_name(cfg))
    text = "这是国内迄今规格最高的青年国际雪上赛事，也是青奥会资格赛，预计将有20至30个国家和地区的300余名青年选手参赛，并为2029年张家口世锦赛预热。"
    draft = ContentDraft("article", title="t", body=text)
    r2 = _c2(topic, draft)
    st = {c["verification_status"] for c in r2.data["claims"] if "预计" in c["claim_text"]}
    # D-051：旧断言为 ``"PARTIALLY_VERIFIED" in st`` 与 ``"FACT_EVIDENCE_UNCERTAIN" in codes``
    assert st == {"VERIFIED"}
    assert "FACT_EVIDENCE_UNCERTAIN" not in {f.code for f in r2.findings}
    r3 = _c3(topic, draft)
    assert not any(i.code == "UNVERIFIED_SPECIFIC_CLAIM" for i in r3.issues)
