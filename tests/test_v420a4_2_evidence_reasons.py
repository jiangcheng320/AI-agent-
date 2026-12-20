"""V4.2-A.4.2 专项测试：P2-1 证据链原因静默截断修复（A–H）。

## P2-1 是什么

``ttauto/queue/topic_review.py`` 的 ``validate_evidence()`` 里写死了一句：

```python
reasons = "；".join(verdict.get("reasons") or [])[:160]
```

这段文本的去处是放行闸门的 ``evidence_chain_valid.detail`` —— **内部审核证据**，
不是给人扫一眼的界面摘要。按字符砍到 160 的后果：

* 最后一条原因会被切成半句，读的人把半句话当成完整结论；
* 没有任何省略标记，无法区分"原因只有这些"和"原因被砍过"；
* 与 V4.2-A.4 / N-2 修掉的 ``result.reasons[:5]`` 同类，但位置更靠近"发布拒绝原因"。

## 修复口径

1. 内部 detail **永不截断** —— 去掉 ``[:160]``，改为
   :func:`ttauto.queue.topic_review.join_evidence_reasons`（不截断 / 不合并 /
   不改写 / 顺序不变）；
2. 判定逻辑一行未动：本文件 G 组用**真实闸门**证明 detail 变长不会让审核被绕过；
3. 展示层若需短版本，仍由 ``content_quality.release_gate.format_reasons``
   显式标注省略条数，与 N-2 的分工保持一致。

## 本文件各组对应的闸门位置

| 组 | 断言的重心 |
|---|---|
| A | 短原因时输出与修复前**逐字相同**（没顺手改文案） |
| B | 合计超 160 时 detail 完整 |
| C | 多条原因各自完整、顺序不变 |
| D | 单条原因自身超 160 不被切 |
| E | 中文/标点/换行/特殊字符经序列化可原样读回 |
| F | **落库 + 换连接重读**后仍逐条一致（磁盘往返，不只是内存字符串） |
| G | 真实 ``ReleaseGate`` 仍按原判定拒绝，长 detail 不构成绕过 |
| H | 25 条原因全部保留且顺序一致 |

**全程不联网、不碰生产库、不发布。** 密钥与数据库由 ``conftest`` 会话级隔离。
"""
from __future__ import annotations

import io
import json
import sqlite3
import sys
import tokenize
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from content_quality import ReleaseGate  # noqa: E402
from content_quality import evidence_linkage as el  # noqa: E402
from content_quality import public_event_checker as pec  # noqa: E402
from ttauto.queue import evidence as ev  # noqa: E402
from ttauto.queue import status as st  # noqa: E402
from ttauto.queue import topic_review as tr  # noqa: E402

from _seed_helpers import TRUSTED_ADAPTER, TRUSTED_SOURCE, TRUSTED_URL  # noqa: E402
from _seed_helpers import seed_official_notice  # noqa: E402

#: 证据复核未通过时的前缀（与修复前一致，A 组会逐字比对）
PREFIX = "证据复核未通过："

#: 分隔符以被测模块为唯一权威，测试不自己另写一套
SEP = tr.EVIDENCE_REASON_SEP

#: 一条**真实**的公共事件指控标题（R03 语料，未被改写）——
#: 本文件需要它才能走到"证据复核"这一步
CASE_TITLE = "广东省政协原党组成员、副主席郭永航严重违纪违法，被开除党籍和公职"
NOTICE_TITLE = "广东省政协原党组成员、副主席郭永航严重违纪违法被开除党籍和公职"
GUO_URL = "https://www.ccdi.gov.cn/toutiaon/202611/t20261102_520007.html"
EXCERPT = ("中央纪委国家监委网站讯 经中共中央批准，中央纪委国家监委对广东省政协原"
           "党组成员、副主席郭永航严重违纪违法问题进行了立案审查调查。")

RESULT = "NO_EVIDENCE"


# ====================================================================
# 工具
# ====================================================================
def _task(title: str = CASE_TITLE, task_id: str = "t-p21") -> SimpleNamespace:
    """最小任务对象：``validate_evidence`` 只读 ``title`` / ``task_id``。"""
    return SimpleNamespace(title=title, task_id=task_id)


def _record(event_id: str = "ev-p21") -> dict:
    """一条"声称已核实"的选题审核记录（第 2 步能过，才会走到第 5 步）。"""
    return {
        "evidence_verified": True,
        "evidence_event_id": event_id,
        "evidence_result": "VERIFIED",
    }


def _patch_verify(monkeypatch, reasons, *, result: str = RESULT):
    """把 ``evidence.verify`` 换成"复核未通过 + 指定原因"的确定返回。

    只替换**上游结论**，不碰 ``validate_evidence`` 自身的任何逻辑 ——
    本文件要测的正是"上游给出 N 条原因之后，它们是否被完整带到 detail 上"。
    """

    def _fake(queue, text, *, task_id="", content_type="", notices=None, record=False):
        return {
            "result": result,
            "verified": False,
            "code": "E_NO_EVIDENCE",
            "label": "无证据",
            "reasons": list(reasons),
            "content_fingerprint": el.content_fingerprint(str(text or "")),
            "event_id": "",
            "rejected": [],
        }

    monkeypatch.setattr(ev, "verify", _fake)
    return _fake


def _detail(monkeypatch, reasons, *, result: str = RESULT) -> str:
    """跑一次 ``validate_evidence``，返回它给出的失败说明。

    ``queue`` 用一个占位对象即可：本组把 ``evidence.verify`` 整体换掉了，
    真正被调用的是"构造原因文本"这一段。传 ``None`` 会在更早的
    "无法访问证据库"分支就返回，所以不能省。
    """
    _patch_verify(monkeypatch, reasons, result=result)
    ok, why = tr.validate_evidence(object(), _record(), _task())
    assert ok is False, f"用例前提不成立：应当判定未通过，实际 {ok!r}"
    return why


def _reasons_from_detail(detail: str) -> list:
    """从 detail 里把原因**按分隔符**切回来（顺序敏感）。

    detail 形如 ``证据复核未通过：<result>（r1；r2；r3）``；``result`` 本身不含
    ``（``，所以第一个 ``（`` 之后、最后一个 ``）`` 之前就是原因区。
    """
    assert detail.startswith(PREFIX), detail
    body = detail[len(PREFIX):]
    assert body.endswith("）"), f"detail 结尾不是全角右括号，说明被截断了：{detail[-40:]!r}"
    start = body.index("（")
    return body[start + 1:-1].split(SEP)


def _code_only(src: str) -> str:
    """去掉注释与字符串字面量，只留可执行代码（用于防回归扫描）。"""
    parts = []
    try:
        for tok in tokenize.generate_tokens(io.StringIO(src).readline):
            if tok.type in (tokenize.COMMENT, tokenize.STRING):
                continue
            parts.append(tok.string)
    except tokenize.TokenError:            # 语法不完整时退化为原文，宁可多报
        return src
    return "".join(parts)


# ====================================================================
# A. 原因总长度小于 160：与原有行为逐字一致
# ====================================================================
def test_p21_a_short_reasons_are_byte_identical_to_legacy(monkeypatch):
    """A：短原因时输出必须与修复前**完全相同**。

    修复只应去掉截断，不应顺手改文案 —— 否则所有下游的日志对比、
    报告 diff 都会无谓漂移，也说不清"变的是文案还是行为"。
    """
    reasons = ["证据库中没有与该实体匹配的官方通报", "正文未出现「职务+姓名」结构"]
    legacy = PREFIX + RESULT + "（" + "；".join(reasons) + "）"
    assert len(legacy) < 160, "用例前提不成立：本组要求总长度 < 160，旧代码才与真实一致"

    detail = _detail(monkeypatch, reasons)

    assert detail == legacy, f"短原因输出发生变化：\n  现在={detail!r}\n  修复前={legacy!r}"
    assert _reasons_from_detail(detail) == reasons


# ====================================================================
# B. 原因总长度超过 160：detail 必须完整
# ====================================================================
def test_p21_b_total_over_160_is_kept_in_full(monkeypatch):
    """B：合计超过 160 字符时，最后一条原因不得被切半句。"""
    reasons = [
        "官方通报的发布主体不在可信来源清单内，无法确认其权威性，按失败关闭处理",
        "通报正文摘录与内容指纹不匹配，疑似在核实之后被改写，须重新采集并重新核实",
        "证据关联记录缺少长期封签，无法证明通报自核实以来未被替换，不接受沿用旧结论",
        "证据关联记录的最新结论不是 VERIFIED，存在被更正、失效或待重新核实的记录",
        "两侧摘录必须非空且逐字一致，当前证据行摘录为空，无法核对通报是否被替换",
        "指纹版本不是当前要求的一代，旧指纹不覆盖正文摘录，须先跑迁移再重新核实",
    ]
    total = len("；".join(reasons))
    assert total > 160, f"用例前提不成立：合计 {total} 字符，旧代码不会截断"

    detail = _detail(monkeypatch, reasons)

    assert len(detail) > 160, "detail 长度没有超过 160 —— 说明仍然被截断了"
    assert detail.endswith(reasons[-1] + "）"), \
        f"最后一条原因不完整（可能被切在半句）：{detail[-30:]!r}"
    assert _reasons_from_detail(detail) == reasons

    # 逐条都存在，且不是靠"缩短每条原因"凑出来的
    for r in reasons:
        assert r in detail, f"原因丢失：{r!r}"


# ====================================================================
# C. 多条原因合计超过 160：每条都必须完整存在
# ====================================================================
def test_p21_c_many_reasons_each_stays_complete(monkeypatch):
    """C：8 条原因合计 > 320 字符，每条都要完整且顺序不变。"""
    reasons = [f"第 {i} 层证据链校验未通过：该项判据要求通报与记录逐字一致" for i in range(1, 9)]
    total = len("；".join(reasons))
    assert total > 160

    detail = _detail(monkeypatch, reasons)
    got = _reasons_from_detail(detail)

    assert got == reasons, f"原因条数或顺序发生变化：\n  得到={got}\n  期望={reasons}"
    assert len(got) == len(reasons)
    assert total <= len(detail), f"detail 比原因合计还短：{len(detail)} < {total}（被截断）"


# ====================================================================
# D. 单条原因自身超过 160：不得静默截断
# ====================================================================
def test_p21_d_single_long_reason_is_not_cut(monkeypatch):
    """D：单条 600+ 字原因必须原样出现 —— 这是旧代码切得最难看的情形。

    构造时**刻意不含分隔符**，否则拼接格式本身会产生歧义（见 ``_reasons_from_detail``
    的说明：拼接后的文本是给人读的，结构化数据请读 ``reasons``）。
    """
    long_one = ("该通报的正文摘录在当前库中已不存在，且证据行记录的核实时间早于"
                "最近一次指纹迁移，按照 fail-closed 原则不能沿用旧结论，") * 10
    long_one = long_one.rstrip("，")
    assert len(long_one) > 600
    assert SEP not in long_one

    detail = _detail(monkeypatch, [long_one])

    assert long_one in detail, "单条长原因被截断"
    assert detail == PREFIX + RESULT + "（" + long_one + "）"
    assert _reasons_from_detail(detail) == [long_one]


# ====================================================================
# E. 中文 / 标点 / 换行 / 特殊字符
# ====================================================================
def test_p21_e_special_characters_survive(monkeypatch):
    """E：换行、全角标点、引号、反斜杠、制表符都要原样保留并可读回。
    """
    reasons = [
        "第一行说明：通报标题含全角括号（已核实）\n第二行说明：摘录含换行",
        '包含引号 "双引号"、\'单引号\' 与反斜杠 C:\\path\\to\\notice.json',
        "包含制表符\t与竖线 | 以及 emoji ⚠️ 与百分号 100%",
        "包含 JSON 敏感字符 <>&{{}}[] 与全角方括号【】，均需原样保留",
    ]
    detail = _detail(monkeypatch, reasons)
    got = _reasons_from_detail(detail)

    assert got == reasons, f"特殊字符在拼接/切分往返中失真：\n  得到={got!r}"

    # 经 JSON 序列化（报告 / CLI 输出的真实路径）后逐字相同
    packed = json.dumps({"detail": detail}, ensure_ascii=False)
    assert json.loads(packed)["detail"] == detail


# ====================================================================
# F. 写入后重新读取：内容完全一致
# ====================================================================
def test_p21_f_reasons_survive_disk_roundtrip(queue, fresh_queue, monkeypatch):
    """F：原因先落进 ``official_evidence.detail_json``，再用**新连接**读回来比对。

    为什么必须落库：P2-1 的文本最终要进审计台账与拒绝报告。如果只断言内存里的
    字符串，等于没验证"存得下、读得回"。这里走的是生产同一条写入路径
    （``evidence.verify(record=True)`` → ``_persist`` → ``save_official_evidence``）。
    """
    reasons = [f"第 {i} 条：证据链复核未通过，须重新核实（含中文与标点，长度不等）" * 2
               for i in range(1, 26)]
    assert len("；".join(reasons)) > 1600

    verdict = el.Verdict(result=el.RESULT_NO_EVIDENCE, reasons=list(reasons))
    monkeypatch.setattr(el, "verify_candidate", lambda *a, **k: verdict)

    payload = ev.verify(queue, CASE_TITLE, task_id="t-p21-f", content_type="topic",
                        record=True)
    assert payload["reasons"] == reasons, "内存里的结论就不完整，落库前已经丢了"

    # ---- 换一条新连接，从磁盘重读（证明持久化，而非连接内缓存）----
    other = fresh_queue("q.db")
    try:
        rows = other.list_official_evidence(task_id="t-p21-f", limit=50)
    finally:
        other.close()
    assert rows, "没有写入任何证据行"
    stored = rows[0]["detail"]["reasons"]
    assert stored == reasons, (
        f"落库后原因不一致：\n  条数 {len(stored)} vs {len(reasons)}\n"
        f"  首条={stored[0][:40]!r}…")


def test_p21_f2_detail_string_survives_sqlite_text_roundtrip(queue, monkeypatch):
    """F2：闸门 detail 作为 TEXT 落库再读回，必须逐字相同（含换行与全角标点）。"""
    reasons = [f"第 {i} 条原因：含换行\n与全角括号（验证往返）" for i in range(1, 6)]
    detail = _detail(monkeypatch, reasons)

    conn = sqlite3.connect(str(queue.db_path))
    try:
        conn.execute("CREATE TABLE IF NOT EXISTS p21_text_probe(payload TEXT)")
        conn.execute("DELETE FROM p21_text_probe")
        conn.execute("INSERT INTO p21_text_probe(payload) VALUES (?)", (detail,))
        conn.commit()
        back = conn.execute("SELECT payload, LENGTH(payload) FROM p21_text_probe").fetchone()
    finally:
        conn.close()

    assert back is not None
    assert back[0] == detail, "TEXT 列往返后内容不一致"
    assert back[1] == len(detail), f"字符数不一致：{back[1]} vs {len(detail)}"
    assert _reasons_from_detail(back[0]) == reasons

    # 清理探针表，避免污染同一 tmp 库上的后续用例
    conn = sqlite3.connect(str(queue.db_path))
    try:
        conn.execute("DROP TABLE IF EXISTS p21_text_probe")
        conn.commit()
    finally:
        conn.close()


# ====================================================================
# G. 最终发布闸门仍然执行原有判定
# ====================================================================
class _NoRecorder:
    """空审核仓库：让内置项 ``review_record_exists`` 稳定不通过。

    这样"整体 ok=False"有确定的归因，证据层的翻转不会被别的层遮住。
    """

    def latest_matching(self, content_id, sha):        # noqa: ARG002
        return None


def _seed_chain(queue, *, title: str = CASE_TITLE):
    """通报 + 任务 + 真实选题 PASS 记录（对照组基线，与 R-14 用同一条路径）。"""
    seed_official_notice(queue, title=NOTICE_TITLE, entity="郭永航", role="副主席",
                         url=GUO_URL, published_at="2026-11-02T14:30:00+08:00",
                         excerpt=EXCERPT)
    from datetime import datetime, timedelta, timezone
    now = datetime.now(timezone(timedelta(hours=8)))
    payload = {
        "title": title, "source": TRUSTED_SOURCE, "adapter_key": TRUSTED_ADAPTER,
        "source_url": TRUSTED_URL, "trend_id": "tr-p21",
        "hot_value": 100000, "rank": 1, "collected_at": now.isoformat(),
        "extra": {},
    }
    task, _ = queue.create_task(
        task_type="hotspot", dedup_key=f"p21-{title}", title=title,
        source=TRUSTED_SOURCE, source_url=TRUSTED_URL, trend_id="tr-p21",
        payload={**payload, "content": {"content_type": "micro_post", "body": title}},
        content_type="micro_post", status=st.READY,
    )
    record = tr.ensure(queue, task)
    assert record["status"] == tr.REVIEW_PASS, record
    assert record["evidence_verified"] is True, record
    return queue.get_task(task.task_id), record


def _evidence_checks(res) -> list:
    return [c for c in res.checks if c.name == "evidence_chain_valid"]


def test_p21_g_release_gate_still_blocks_and_keeps_full_detail(queue, monkeypatch):
    """G：真实 ``ReleaseGate`` 读同一条证据链 —— 判定不变，detail 变长不是绕过。

    流程：先按真实链路把证据链跑通（``ensure`` 断言 PASS），再让上游复核"翻车"
    并给出 25 条原因，然后走**生产同一个入口** ``check_by_task_id``。
    """
    task, _ = _seed_chain(queue)
    assert pec.assess_public_event(task.title).requires_evidence is True, \
        "用例前提不成立：这条标题不属于公共事件指控"

    reasons = [f"最终复核第 {i} 项判据未通过：证据链在发布前重算时结论不一致"
               for i in range(1, 26)]
    _patch_verify(monkeypatch, reasons)

    gate = ReleaseGate(_NoRecorder(), timezone="Asia/Shanghai", task_queue=queue)
    res = gate.check_by_task_id(task.task_id)

    # ① 判定没有被长 detail 影响：依然拒绝
    assert res.ok is False, "长 detail 竟然让闸门放行了"
    assert res.trusted is True, "不是可信路径产出的结果"

    # ② 失败归因仍在证据层，且原因完整
    ev_checks = _evidence_checks(res)
    assert ev_checks, "没有登记 evidence_chain_valid 检查项"
    failed = [c for c in ev_checks if not c.ok]
    assert failed, "证据层没有失败项 —— 说明复核未通过的结论没被采信"
    detail = failed[0].detail
    assert detail.startswith(PREFIX), detail
    assert _reasons_from_detail(detail) == reasons, "闸门 detail 里的原因不完整"
    assert "evidence_chain_valid" in {c.name for c in res.failed_checks()}

    # ③ 原因也完整进了 reasons（N-2 的结构化字段，不被二次截断）
    hit = [r for r in res.reasons if r.startswith("evidence_chain_valid")]
    assert hit, res.reasons
    for r in reasons:
        assert r in hit[0], f"reasons 里缺原因：{r!r}"


# ====================================================================
# H. 20+ 条原因全部保留、顺序一致
# ====================================================================
def test_p21_h_twenty_five_reasons_keep_order(monkeypatch):
    """H：25 条原因全部保留，且**顺序**与上游给出的顺序完全一致。

    顺序是有意义的：``evidence.verify`` 按"最能说明问题"的优先级排列原因，
    重排等于改结论的可读性。
    """
    reasons = [f"H-{i:02d} 原因：第 {i} 项判据未通过" for i in range(1, 26)]
    assert len(reasons) >= 20

    detail = _detail(monkeypatch, reasons)
    got = _reasons_from_detail(detail)

    assert len(got) == 25, f"原因条数被削减：{len(got)}"
    assert got == reasons, "原因顺序或内容发生变化"
    assert [r.split(" ")[0] for r in got] == [f"H-{i:02d}" for i in range(1, 26)]


def test_p21_h2_no_reason_dropped_when_some_are_empty(monkeypatch):
    """H2：混入空字符串时，只有零信息项被丢弃，其余一条不少、顺序不变。"""
    reasons = ["", "第一层：通报已失效", "", "第二层：封签校验失败", ""]
    detail = _detail(monkeypatch, reasons)
    assert _reasons_from_detail(detail) == ["第一层：通报已失效", "第二层：封签校验失败"]


# ====================================================================
# 源码防回归：不得再出现定长切片
# ====================================================================
def test_p21_source_has_no_fixed_length_truncation():
    """``topic_review.py`` 的**可执行代码**里不得再用定长切片截断证据原因。

    只扫代码、不扫注释与文档字符串 —— 修复说明里为了讲清"旧实现错在哪"会引用
    ``[:160]``，那不是违规（与 N-2 的防回归扫描同一口径）。
    """
    src = (ROOT / "ttauto" / "queue" / "topic_review.py").read_text(encoding="utf-8")
    body = _code_only(src)

    assert "[:160]" not in body, "可执行代码里仍有 [:160] 定长截断"
    # 字符串字面量已被剥掉，只能按函数名断言（调用点是 verdict.get("reasons")）
    assert "join_evidence_reasons(" in body, "证据原因没有走 join_evidence_reasons()"
    assert callable(tr.join_evidence_reasons)
    assert tr.EVIDENCE_REASON_SEP == "；"
