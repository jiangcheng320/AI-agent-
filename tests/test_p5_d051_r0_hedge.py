"""D-051 第 2 项（负责人 2026-11-27 14:31 授权，14:46 分批）：R0「预计」误报。

口径：来源依据句含不确定性表述时，稿件所在句**自身**保留了同族不确定表述 → 不记
FACT_EVIDENCE_UNCERTAIN；稿件去掉不确定表述 → 照拦（PARTIAL）。

同族清单（``fact_checker._draft_keeps_uncertainty``）：
* 预测族（来源「预计」「或将」「可能会」）→ 稿件句含 预计 / 预估 / 估计 / 计划 / 有望 / 或将 /
  可能会 / 可能（不含「不可能」）/ 拟（不含「模拟」「虚拟」「草拟」「比拟」「拟人」）；
* 未证实族（来源「疑似」「据传」「据悉」「传闻」「消息人士称」「尚未证实」「未经证实」
  「有待核实」「尚不确定」「尚未确认」「尚不清楚」）→ 稿件句含同一组表述之一。
跨族不算保留（来源「疑似」、稿件写「预计」照拦）。

C3 没有不确定性规则（D-048 已裁定的残留），本项不改 validator：正反例 C3 都应通过。
「这意味着」类 FACT_SPECULATION_AS_FACT 不受影响。全部离线。
"""
from __future__ import annotations

import json
import types
from pathlib import Path

import pytest

from content_quality import fact_checker as fc
from content_quality import source_registry as sr
from content_quality.models import ReviewContext
from ttauto.config import adapter_key_by_name, load_config
from ttauto.pipeline import topic_from_task
from ttauto.validator import check_fact_verifiability
from ttauto.writer import ContentDraft

import test_p5_whitelist_sources as W
from _b12_helpers import make_ctx, make_draft

AP = W.approved_registry
ROOT = Path(__file__).resolve().parents[1]
ARTICLES = json.loads((ROOT / "tests/fixtures/d048_articles/tasks.json").read_text(encoding="utf-8"))
NOW = "2026-11-22T06:04:00+08:00"


def c2(topic, text):
    with sr.override_registry(AP()):
        res = fc.check(make_ctx(topic, draft=make_draft(body=text)))
    statuses = {c["verification_status"] for c in res.data.get("claims", [])
                if any(ch.isdigit() for ch in c["claim_text"])}
    return statuses, {f.code for f in res.findings}


def c3_ok(topic, text):
    with sr.override_registry(AP()):
        res = check_fact_verifiability(ContentDraft("article", title="t", body=text), topic)
    return not any(i.code == "UNVERIFIED_SPECIFIC_CLAIM" for i in res.issues)


FORECAST_SRC = "预计投资 3.5 万元，运行平稳。"
UNCONFIRMED_SRC = "疑似有 58 人受伤，运行平稳。"


# ---------------- 正例：稿件句保留同族表述 → 不记（拦→过） ----------------
# D-051 第 2b 项（负责人 15:07）：「拟」改为白名单（拟于/拟将/拟在/拟定于/拟举办/拟开展），
# 原参数里的裸「拟」（「项目拟投资」）不再算保留，已移到下方反转用例
# ``test_forecast_bare_ni_not_kept_d051_2b``；本用例改用白名单写法「拟将」。
@pytest.mark.parametrize("hedge", ["预计", "预估", "估计", "计划", "有望", "或将", "可能会", "可能", "拟将"])
def test_forecast_source_draft_keeps_hedge_verified(hedge):
    topic = W._topic(body=FORECAST_SRC)
    text = f"项目{hedge}投资 3.5 万元。"
    st, codes = c2(topic, text)
    assert st == {"VERIFIED"}, (hedge, st)
    assert "FACT_EVIDENCE_UNCERTAIN" not in codes
    assert c3_ok(topic, text)


# 「尚未证实」「尚未确认」等含否定词的写法会另被语义反转规则判 CONTRADICTED（与本项无关），不列入正例。
# D-051 第 2 项清单收窄（负责人 14:52）：原参数里的「据传」「据悉」「传闻」属转述组，不再为来源
# 「疑似」背书，已移到下方反转用例 ``test_unconfirmed_source_hearsay_hedge_rejected_d051_narrow``；
# 本用例只保留未证实组同组互认（新增「尚不清楚」「尚不确定」）。
@pytest.mark.parametrize("hedge", ["疑似", "有待核实", "尚不清楚", "尚不确定"])
def test_unconfirmed_source_draft_keeps_hedge_verified(hedge):
    topic = W._topic(body=UNCONFIRMED_SRC)
    text = f"现场{hedge}有 58 人受伤。"
    st, codes = c2(topic, text)
    assert st == {"VERIFIED"}, (hedge, st)
    assert "FACT_EVIDENCE_UNCERTAIN" not in codes
    assert c3_ok(topic, text)


# ---------------- 反例：去掉不确定表述 / 伪保留 / 跨族 → 照拦 ----------------
@pytest.mark.parametrize("text", [
    "项目投资 3.5 万元。",
    "项目投资3.5万元。",
    "模拟投资 3.5 万元。",
    "虚拟投资 3.5 万元。",
    "草拟投资 3.5 万元。",
    "比拟投资 3.5 万元。",
    "拟人化投资 3.5 万元。",
    "不可能投资 3.5 万元。",
    "疑似投资 3.5 万元。",        # 跨族：来源预测、稿件写未证实
])
def test_forecast_source_draft_drops_hedge_still_partial(text):
    topic = W._topic(body=FORECAST_SRC)
    st, codes = c2(topic, text)
    assert st == {"PARTIALLY_VERIFIED"}, (text, st)
    assert "FACT_EVIDENCE_UNCERTAIN" in codes
    assert c3_ok(topic, text)          # C3 无对应规则（D-048 残留），不改


@pytest.mark.parametrize("text", [
    "现场有 58 人受伤。",
    "现场预计有 58 人受伤。",     # 跨族：来源未证实、稿件写预测
    "现场计划有 58 人受伤。",
])
def test_unconfirmed_source_draft_drops_or_wrong_family_still_partial(text):
    topic = W._topic(body=UNCONFIRMED_SRC)
    st, codes = c2(topic, text)
    assert st == {"PARTIALLY_VERIFIED"}, (text, st)
    assert "FACT_EVIDENCE_UNCERTAIN" in codes
    assert c3_ok(topic, text)


def test_certain_source_unaffected():
    topic = W._topic(body="今年投资 3.5 万元，运行平稳。")
    for text in ("项目投资 3.5 万元。", "项目预计投资 3.5 万元。"):
        st, codes = c2(topic, text)
        assert st == {"VERIFIED"}
        assert "FACT_EVIDENCE_UNCERTAIN" not in codes


# ---------------- 夹具滑雪稿（d050b 试写误报原句） ----------------
def _fixture_topic(prefix):
    rec = next(r for r in ARTICLES if r["task_id"].startswith(prefix))
    cfg = load_config(ROOT / "config.yaml", use_env=False)
    task = types.SimpleNamespace(**dict(rec["row"]), payload=rec["payload"])
    return topic_from_task(task, adapter_lookup=adapter_key_by_name(cfg))


def _fixture_c2(topic, text):
    ctx = ReviewContext(content_id="d051", content_type="article", version=1,
                        draft=ContentDraft("article", title="t", body=text), topic=topic,
                        mode="dry_run", timezone="Asia/Shanghai", requires_image=False, now=NOW)
    res = fc.check(ctx)
    return res, {f.code for f in res.findings}


def _fixture_c3_ok(topic, text):
    res = check_fact_verifiability(ContentDraft("article", title="t", body=text), topic)
    return not any(i.code == "UNVERIFIED_SPECIFIC_CLAIM" for i in res.issues)


def test_ski_youth_event_keeps_yuji_not_recorded():
    topic = _fixture_topic("0fa2b126")
    text = "这是国内迄今规格最高的青年国际雪上赛事，也是青奥会资格赛，预计将有20至30个国家和地区的300余名青年选手参赛，并为2029年张家口世锦赛预热。"
    res, codes = _fixture_c2(topic, text)
    assert "FACT_EVIDENCE_UNCERTAIN" not in codes
    assert {c["verification_status"] for c in res.data["claims"]} == {"VERIFIED"}
    assert _fixture_c3_ok(topic, text)


@pytest.mark.parametrize("text", [
    "这是国内迄今规格最高的青年国际雪上赛事，也是青奥会资格赛，将有20至30个国家和地区的300余名青年选手参赛。",
    "共有300余名青年选手参赛。",
    "将有来自12至13个国家和地区的160至180名运动员及随队官员参赛。",
])
def test_ski_draft_drops_yuji_still_partial(text):
    topic = _fixture_topic("0fa2b126")
    res, codes = _fixture_c2(topic, text)
    assert "FACT_EVIDENCE_UNCERTAIN" in codes
    assert "PARTIALLY_VERIFIED" in {c["verification_status"] for c in res.data["claims"]}
    assert _fixture_c3_ok(topic, text)


def test_speculation_zhejiuweizhe_unaffected_even_with_hedge():
    """「这意味着」类 FACT_SPECULATION_AS_FACT 不受本项影响：带「预计」也照记。"""
    topic = _fixture_topic("a13c441b")
    for text in ("这意味着总决赛表现不仅关系到单站荣誉，也会对选手的年度排名和后续发展产生更直接的影响。",
                 "这意味着总决赛表现预计将对选手的年度排名产生更直接的影响。"):
        res, codes = _fixture_c2(topic, text)
        assert "FACT_SPECULATION_AS_FACT" in codes, text


# ====================================================================
# D-051 第 2 项清单收窄（负责人 14:52）：分组只认同组；作用范围收窄到分句
# ====================================================================
@pytest.mark.parametrize("hedge", ["据传", "据悉", "传闻"])
def test_unconfirmed_source_hearsay_hedge_rejected_d051_narrow(hedge):
    """D-051 第 2 项清单收窄（反转，原为 ``test_unconfirmed_source_draft_keeps_hedge_verified``
    的参数 ``据传`` / ``据悉`` / ``传闻``）：转述组不为来源「疑似」背书。

    旧断言为 ``st == {"VERIFIED"}`` 且 ``FACT_EVIDENCE_UNCERTAIN not in codes``。
    """
    topic = W._topic(body=UNCONFIRMED_SRC)
    text = f"现场{hedge}有 58 人受伤。"
    st, codes = c2(topic, text)
    assert "VERIFIED" not in st, (hedge, st)
    assert "FACT_EVIDENCE_UNCERTAIN" in codes
    assert c3_ok(topic, text)


HEARSAY_SRC = "据悉有 58 人受伤，运行平稳。"


@pytest.mark.parametrize("text", ["现场据悉有 58 人受伤。", "现场据传有 58 人受伤。",
                                  "消息人士称现场有 58 人受伤。"])
def test_hearsay_source_same_group_verified(text):
    topic = W._topic(body=HEARSAY_SRC)
    st, codes = c2(topic, text)
    assert st == {"VERIFIED"}, (text, st)
    assert "FACT_EVIDENCE_UNCERTAIN" not in codes
    assert c3_ok(topic, text)


@pytest.mark.parametrize("text", ["现场疑似有 58 人受伤。",     # 未证实组不为转述组背书（反向同样拦）
                                  "现场有待核实有 58 人受伤。",
                                  "现场预计有 58 人受伤。",
                                  "现场有 58 人受伤。"])
def test_hearsay_source_other_group_or_dropped_still_partial(text):
    topic = W._topic(body=HEARSAY_SRC)
    st, codes = c2(topic, text)
    assert st == {"PARTIALLY_VERIFIED"}, (text, st)
    assert "FACT_EVIDENCE_UNCERTAIN" in codes
    assert c3_ok(topic, text)


CLAUSE_SRC = "预计 A 区将有 58 家门店开业，B 区有 300 人参加。"


@pytest.mark.parametrize("text", [
    "A 区有 58 家门店开业，预计 B 区有 300 人参加。",   # 预计在另一分句，58 不算保留
    "A 区有 58 家门店开业,预计 B 区有 300 人参加。",    # 半角逗号同样切分
    "A 区有 58 家门店开业，预计如此。",
    "A 区有 58 家门店预计开业。",                      # 不紧邻：中间隔「门店」
])
def test_hedge_outside_number_clause_not_kept(text):
    topic = W._topic(body=CLAUSE_SRC)
    st, codes = c2(topic, text)
    assert st == {"PARTIALLY_VERIFIED"}, (text, st)
    assert "FACT_EVIDENCE_UNCERTAIN" in codes
    assert c3_ok(topic, text)


@pytest.mark.parametrize("text", [
    "预计 A 区有 58 家门店开业，B 区有 300 人参加。",   # 同分句、在数字之前
    "A 区有 58 家预计开业。",                          # 紧跟数字之后
])
def test_hedge_in_number_clause_kept(text):
    topic = W._topic(body=CLAUSE_SRC)
    st, codes = c2(topic, text)
    assert st == {"VERIFIED"}, (text, st)
    assert "FACT_EVIDENCE_UNCERTAIN" not in codes
    assert c3_ok(topic, text)


def test_hedge_scope_helper_direct():
    k = fc._draft_keeps_uncertainty
    assert k("A 有 58 家，预计 B 有 300 人。", "预计", "58 家") == ""
    assert k("A 有 58 家，预计 B 有 300 人。", "预计", "300 人") == "预计"
    assert k("A 有 58 家；预计 B 有 300 人。", "预计", "58 家") == ""
    assert k("58 家预计参展。", "预计", "58 家") == "预计"
    assert k("现场据悉有 58 人受伤。", "疑似", "58 人") == ""
    assert k("现场疑似有 58 人受伤。", "据悉", "58 人") == ""
    assert k("现场疑似有 58 人受伤。", "疑似", "58 人") == "疑似"
    assert k("预计有 58 人。", "预计", "") == ""                 # 无锚点 → 不认
    assert k("预计有 58 人。", "未知标记", "58 人") == ""         # 不在任何组 → 不认
    assert k("预计 58 人到场，后来 58 人离开。", "预计", "58 人") == ""   # 每处出现都须满足


def test_ski_sentence_2029_not_affected():
    """滑雪句「…，预计将有20至30个…300余名…参赛，并为2029年张家口世锦赛预热」：
    R0 只查首个已核验数字（30个），其所在分句「预计将有20至30个…参赛」含「预计」且在数字之前 → 保留；
    2029年 位于下一分句，本项不对它做依据句检查（逐个数字检查属第 3 项，未做）；单独成句判定不变。"""
    topic = _fixture_topic("0fa2b126")
    res, codes = _fixture_c2(topic, "并为2029年张家口世锦赛预热。")
    assert "FACT_EVIDENCE_UNCERTAIN" not in codes
    assert {c["verification_status"] for c in res.data["claims"]} == {"VERIFIED"}


# ================= D-051 第 2b 项（负责人 15:07，依据报告 qa-cloud-d90b3fa） =================
# 反转（D-045 方式）：原 ``test_forecast_source_draft_keeps_hedge_verified[拟]`` 断言「项目拟投资
# 3.5 万元」不记；第 2b 项「拟」只认白名单后改为照拦。
def test_forecast_bare_ni_not_kept_d051_2b():
    topic = W._topic(body=FORECAST_SRC)
    text = "项目拟投资 3.5 万元。"
    st, codes = c2(topic, text)
    assert "FACT_EVIDENCE_UNCERTAIN" in codes
    assert "PARTIALLY_VERIFIED" in st
    assert c3_ok(topic, text)


@pytest.mark.parametrize("hedge", ["拟于", "拟将", "拟在", "拟定于", "拟举办", "拟开展"])
def test_ni_whitelist_kept_d051_2b(hedge):
    assert fc._draft_keeps_uncertainty(f"今年{hedge}有 58 家企业参展。", "预计", "58 家") == hedge


# 测试报告 9 类假保留，各至少 1 个反例（d90b3fa 下均被放过）。
NINE_FAKE = [
    "今年并非预计而是确定有 58 家企业参展。",    # 1 并非预计而是确定
    "今年不是计划而是已有 58 家企业参展。",      # 2 不是计划而是已有
    "今年已按计划有 58 家企业参展。",            # 3 已按计划
    "今年不太可能有 58 家企业参展。",            # 4 不太可能
    "今年绝无可能有 58 家企业参展。",            # 5 绝无可能
    "今年尽可能有 58 家企业参展。",              # 6 尽可能
    "今年摹拟有 58 家企业参展。",                # 7 摹拟
    "按拟合结果今年有 58 家企业参展。",          # 8 拟合
    "今年拟态展区有 58 家企业参展。",            # 9 拟态
]
YUJI_58_SRC = "预计今年将有 58 家企业参展。"


@pytest.mark.parametrize("text", NINE_FAKE)
def test_nine_fake_retention_blocked_d051_2b(text):
    topic = W._topic(body=YUJI_58_SRC)
    st, codes = c2(topic, text)
    assert "FACT_EVIDENCE_UNCERTAIN" in codes, (text, st, codes)
    assert "VERIFIED" != st
    assert fc._draft_keeps_uncertainty(text, "预计", "58 家") == ""


@pytest.mark.parametrize("text", [
    "今年按计划有 58 家企业参展。", "今年如计划有 58 家企业参展。", "今年计划内已有 58 家企业参展。",
    "今年已经按计划有 58 家企业参展。", "今年没有预计有 58 家企业参展。", "今年无法估计有 58 家企业参展。",
    "今年未预计有 58 家企业参展。", "今年非预计有 58 家企业参展。", "今年不预计有 58 家企业参展。",
    "今年已预计有 58 家企业参展。",
    "今年不可能有 58 家企业参展。", "今年无可能有 58 家企业参展。", "今年尽可能会有 58 家企业参展。",
    "今年模拟有 58 家企业参展。", "今年虚拟有 58 家企业参展。", "今年拟有 58 家企业参展。",
    "预计今年开幕、共有 58 家企业参展。", "预计今年开幕：共有 58 家企业参展。",
    "预计今年开幕:共有 58 家企业参展。", "预计今年开幕；共有 58 家企业参展。",
])
def test_negation_exclusion_and_separator_not_kept_d051_2b(text):
    topic = W._topic(body=YUJI_58_SRC)
    st, codes = c2(topic, text)
    assert "FACT_EVIDENCE_UNCERTAIN" in codes, (text, st, codes)
    assert fc._draft_keeps_uncertainty(text, "预计", "58 家") == ""


@pytest.mark.parametrize("text", [
    "今年预计有 58 家企业参展。", "今年计划有 58 家企业参展。", "今年可能有 58 家企业参展。",
    "今年可能会有 58 家企业参展。", "今年拟于有 58 家企业参展。",
    "今年可能有 58 家企业参展，不可能更多。",   # 否定词在后一分句，不影响本分句
])
def test_plain_hedge_still_kept_d051_2b(text):
    topic = W._topic(body=YUJI_58_SRC)
    st, codes = c2(topic, text)
    assert st == {"VERIFIED"}, (text, st, codes)
    assert "FACT_EVIDENCE_UNCERTAIN" not in codes


def test_ski_bingfei_yuji_blocked_d051_2b():
    """真实滑雪句改为「并非预计而是确定将有…」必须拦。"""
    topic = _fixture_topic("0fa2b126")
    text = "这是国内迄今规格最高的青年国际雪上赛事，也是青奥会资格赛，并非预计而是确定将有20至30个国家和地区的300余名青年选手参赛，并为2029年张家口世锦赛预热。"
    res, codes = _fixture_c2(topic, text)
    assert "FACT_EVIDENCE_UNCERTAIN" in codes
    assert "PARTIALLY_VERIFIED" in {c["verification_status"] for c in res.data["claims"]}
