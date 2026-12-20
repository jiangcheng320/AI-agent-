"""V4.2-A.4.4 / R-08.2 专项测试：证据副本完整性增强。

## 本文件锁住什么

R-08.1 只读审计（``reports/V420A4_3_R081_LONG_TEXT_AUDIT.md``）登记了四项 P3：

| # | 缺陷 | 本文件对应组 |
|---|---|---|
| a | 第 9 步两侧摘录各 ``[:200]`` 后比较，200 字之后不设防 | A / B / C / D / E / F |
| b | 写入侧 ``[:400]`` 造成两侧长度不对称 | G（修复2） |
| c | ``rejected`` 的真实原因被降级成 ``NO_EVIDENCE`` | H（修复3） |
| d | 证据行副本没有独立完整性校验 | I（修复4） |

## 修复口径（不改变 R-08 语义）

* **L1 指纹**（``n2``，覆盖摘录全文）与 **L2 长期封签**（``v420a``，``_SEALED_FIELDS``
  含 ``evidence_excerpt``）**一个字节都没动** —— 本文件 G-08/I-09 会重新验证这一点；
* 九步判据的数量、顺序、通过条件不变；改的只是"第 9 步用多长的串去比"；
* 证据行副本哈希存在 ``official_evidence.detail_json`` 里，**不改表结构、不做历史迁移**。

## 数据

沿用 R03.1 的真实语料形态（郭永航 / ccdi 通报标题），长文本为**同一条摘录的
中性主体 + 中性填充句**，不引入任何案件情节描述。全部在 ``tmp_path`` 独立库里跑。

**全程离线、不发布、不启动 scheduler、不碰生产库与生产密钥。**
"""
from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from content_quality import evidence_linkage as el  # noqa: E402
from content_quality import official_trust as trust  # noqa: E402
from ttauto.queue import evidence as ev  # noqa: E402
from ttauto.queue import status as st  # noqa: E402
from ttauto.queue import topic_review as tr  # noqa: E402

from _seed_helpers import TRUSTED_ADAPTER, TRUSTED_SOURCE, TRUSTED_URL  # noqa: E402
from _seed_helpers import seed_official_notice  # noqa: E402

GUO_URL = "https://www.ccdi.gov.cn/toutiaon/202611/t20261102_520007.html"
XIA_URL = "https://www.ccdi.gov.cn/toutiaon/202611/t20261102_520008.html"
NOTICE_GUO = "广东省政协原党组成员、副主席郭永航严重违纪违法被开除党籍和公职"
CASE_A = "广东省政协原党组成员、副主席郭永航严重违纪违法，被开除党籍和公职"
NOTICE_XIA = "北京市政协原党组成员、副主席夏林茂严重违纪违法被开除党籍和公职"

EXCERPT = ("中央纪委国家监委网站讯 经中共中央批准，中央纪委国家监委对广东省政协"
           "原党组成员、副主席郭永航严重违纪违法问题进行了立案审查调查。")

#: 中性填充句：不含任何 CLAIM / RUMOR / IMPLICIT / DENIAL 词，也不含数目字，
#: 所以把它接在 EXCERPT 后面不会改变核实的任何一项判据（实体/时间/数量/强度），
#: 只会把摘录变长 —— 这正是本文件需要的"只是长"的样本。
FILLER = ("通报要求各地区各部门引以为戒严格执行相关规定切实把制度落到实处"
          "共同维护良好秩序确保各项工作有序推进")

#: 特殊字符样本（中文 / emoji / 换行 / 制表 / 全角标点 / 反斜杠 / 斜杠）
SPECIAL_TAIL = "（测试）\n😀\t全角：，。！？；、“引号”【】《》 \\ 反斜杠 / 斜杠"


def _long(n: int, head: str = EXCERPT) -> str:
    """构造**恰好** ``n`` 个字符的摘录：``head`` + ``FILLER`` 重复后裁到 n。"""
    assert n >= len(head), f"目标长度 {n} 小于主体长度 {len(head)}，会改坏核实判据"
    text = head
    while len(text) < n:
        text += FILLER
    return text[:n]


# ====================================================================
# 工具
# ====================================================================
def _seed_task(queue, title: str, *, trend_id: str = "tr-r082"):
    from datetime import datetime, timedelta, timezone

    now = datetime.now(timezone(timedelta(hours=8)))
    payload = {
        "title": title, "source": TRUSTED_SOURCE, "adapter_key": TRUSTED_ADAPTER,
        "source_url": TRUSTED_URL, "trend_id": trend_id,
        "hot_value": 100000, "rank": 1, "collected_at": now.isoformat(), "extra": {},
    }
    task, _ = queue.create_task(
        task_type="hotspot", dedup_key=f"r082-{trend_id}-{title}",
        title=title, source=TRUSTED_SOURCE, source_url=TRUSTED_URL,
        trend_id=trend_id, payload=payload, status=st.COLLECTED,
    )
    return task


def _reviewed(queue, *, title: str = CASE_A, notice_title: str = NOTICE_GUO,
              excerpt: str = EXCERPT, url: str = GUO_URL,
              entity: str = "郭永航", trend_id: str = "tr-r082"):
    """建一条"通报 + 任务 + 真实走完核实"的完整链路。"""
    notice = seed_official_notice(queue, title=notice_title, entity=entity,
                                  role="副主席", url=url,
                                  published_at="2026-11-02T14:30:00+08:00",
                                  excerpt=excerpt)
    task = _seed_task(queue, title, trend_id=trend_id)
    record = tr.ensure(queue, task)
    assert record["status"] == tr.REVIEW_PASS, record
    return notice, task, record


def _sql(queue, statement: str, params: tuple = ()):
    """直接改库（模拟"绕过 ORM 的数据库级篡改"）。"""
    conn = sqlite3.connect(str(queue.db_path))
    try:
        conn.execute(statement, params)
        conn.commit()
    finally:
        conn.close()


def _verified_row(queue, task):
    rows = [r for r in queue.list_official_evidence(task_id=task.task_id, limit=50)
            if str(r.get("verification_result") or "") == "VERIFIED"]
    assert rows, "核实通过时应有一条 VERIFIED 证据行"
    return rows[0]


def _detail_of(queue, evidence_id: str) -> dict:
    conn = sqlite3.connect(f"file:{Path(queue.db_path).as_posix()}?mode=ro", uri=True)
    try:
        row = conn.execute(
            "SELECT detail_json FROM official_evidence WHERE evidence_id = ?",
            (evidence_id,)).fetchone()
    finally:
        conn.close()
    assert row is not None, f"找不到证据行 {evidence_id}"
    return json.loads(row[0] or "{}")


def _patch_detail(queue, evidence_id: str, **kw):
    """覆盖 ``detail_json`` 里的若干键（其余原样保留）。"""
    detail = _detail_of(queue, evidence_id)
    for key, value in kw.items():
        if value is _DROP:
            detail.pop(key, None)
        else:
            detail[key] = value
    _sql(queue, "UPDATE official_evidence SET detail_json = ? WHERE evidence_id = ?",
         (json.dumps(detail, ensure_ascii=False), evidence_id))


class _Drop:
    def __repr__(self) -> str:                     # pragma: no cover - 调试用
        return "<DROP>"


_DROP = _Drop()


def _set_row_excerpt(queue, evidence_id: str, text: str, *, rehash: bool):
    """改证据行副本；``rehash=True`` 表示"攻击者把哈希也一起改了"。"""
    _sql(queue, "UPDATE official_evidence SET evidence_excerpt = ? WHERE evidence_id = ?",
         (text, evidence_id))
    if rehash:
        _patch_detail(queue, evidence_id,
                      **{el.EXCERPT_HASH_KEY: el.evidence_excerpt_sha256(text),
                         el.EXCERPT_LEN_KEY: len(text)})


def _evidence_reason(queue, task) -> str:
    """直接跑证据闸门，返回拒绝原因（断言具体机制时用）。"""
    record = tr.get(queue, task.task_id)
    ok, why = tr.validate_evidence(queue, record, task)
    return ok, why


def _must_reject(queue, task, *, expect: str = "") -> str:
    ok, why = _evidence_reason(queue, task)
    assert ok is False, f"应当拒绝，实际通过：{why!r}"
    if expect:
        assert expect in why, why
    return why


def _must_pass(queue, task) -> str:
    ok, why = _evidence_reason(queue, task)
    assert ok is True, f"应当通过，实际拒绝：{why!r}"
    return why


def _gate_reason(queue, task) -> str:
    """真实入口（``require_pass``）的拒绝原因。"""
    with pytest.raises(tr.TopicReviewBlocked) as exc:
        tr.require_pass(queue, task)
    return str(exc.value)


def _replace_at(text: str, offset: int, repl: str) -> str:
    """替换 ``text[offset]``（单字符）。"""
    return text[:offset] + repl + text[offset + 1:]


# ====================================================================
# A. 前 200 字符一致、第 201 字符不同
# ====================================================================
def test_r082_a_diff_at_201_is_rejected(queue):
    """R-08.1 场景 I：只改证据行副本第 201 位起，通报原件不动。

    攻击者把副本哈希也一起改了（``rehash=True``），所以**哈希这一层不会报警** ——
    能拦住它的只剩第 9 步的完整摘录比较。修复前这里会**通过**。
    """
    notice, task, _ = _reviewed(queue, excerpt=_long(620))
    row = _verified_row(queue, task)
    original = row["evidence_excerpt"]
    assert len(original) == 620, f"前提不成立：副本长度 {len(original)}"
    assert original == notice_side(queue, notice), "前提不成立：两侧本应完全一致"
    assert original[:200] == notice_side(queue, notice)[:200]

    forged = _replace_at(original, 200, "改")
    assert forged[:200] == original[:200] and forged != original
    _set_row_excerpt(queue, row["evidence_id"], forged, rehash=True)

    why = _must_reject(queue, task, expect="不一致")
    assert "改写或替换" in why, why

    # 副本哈希此时是**自洽**的 → 证明拦住它的不是哈希，而是完整摘录比较
    assert _detail_of(queue, row["evidence_id"])[el.EXCERPT_HASH_KEY] == \
        el.evidence_excerpt_sha256(forged)


def notice_side(queue, notice) -> str:
    """通报当前摘录（统一取数口径）。"""
    return el.notice_excerpt(queue.get_official_notice(notice["event_id"]))


# ====================================================================
# B. 末尾字符不同
# ====================================================================
def test_r082_b_diff_at_tail_is_rejected(queue):
    notice, task, _ = _reviewed(queue, excerpt=_long(620))
    row = _verified_row(queue, task)
    original = row["evidence_excerpt"]

    forged = _replace_at(original, len(original) - 1, "改")
    assert forged[:-1] == original[:-1] and forged != original
    _set_row_excerpt(queue, row["evidence_id"], forged, rehash=True)

    _must_reject(queue, task, expect="不一致")


# ====================================================================
# C. 两侧长度 200 / 400 / 1200 / 5000 且内容一致 → 必须通过
# ====================================================================
@pytest.mark.parametrize("length", [200, 400, 1200, 5000])
def test_r082_c_equal_long_excerpts_pass(queue, length):
    notice, task, _ = _reviewed(queue, excerpt=_long(length),
                                trend_id=f"tr-c-{length}")
    row = _verified_row(queue, task)

    # 修复2 的核心断言：写入侧**不再截到 400**，副本与通报原文完全等长
    assert len(row["evidence_excerpt"]) == len(notice_side(queue, notice))
    assert row["evidence_excerpt"] == notice_side(queue, notice)
    assert row["detail"][el.EXCERPT_LEN_KEY] == len(row["evidence_excerpt"])
    assert row["detail"][el.EXCERPT_HASH_KEY] == \
        el.evidence_excerpt_sha256(row["evidence_excerpt"])

    _must_pass(queue, task)


# ====================================================================
# D. 中文 / emoji / 换行 / 全角标点 / 反斜杠
# ====================================================================
def test_r082_d_special_characters_roundtrip_and_detect_tamper(queue):
    special = EXCERPT + SPECIAL_TAIL
    notice, task, _ = _reviewed(queue, excerpt=special, trend_id="tr-d")
    row = _verified_row(queue, task)

    assert row["evidence_excerpt"] == special, "特殊字符在落库往返中被改写了"
    assert row["detail"][el.EXCERPT_HASH_KEY] == el.evidence_excerpt_sha256(special)
    _must_pass(queue, task)

    # 改一个 emoji（内容等长、前 200 字符不变）也必须被发现
    idx = special.index("😀")
    forged = _replace_at(special, idx, "🙂")
    assert forged != special and len(forged) == len(special)
    _set_row_excerpt(queue, row["evidence_id"], forged, rehash=True)
    _must_reject(queue, task, expect="不一致")


def test_r082_d_hash_is_byte_exact_for_unicode():
    """哈希对 Unicode 逐字节敏感：等价写法也必须得到不同哈希。"""
    pairs = [
        ("中文", "中文 "),                 # 尾部空格
        ("中文", "中 文"),                 # 内部空格
        ("😀", "😀\u200b"),               # 零宽字符
        ("Ａ", "A"),                       # 全角 vs 半角
        ("\\", "/"),                       # 反斜杠 vs 斜杠
    ]
    for a, b in pairs:
        assert el.evidence_excerpt_sha256(a) != el.evidence_excerpt_sha256(b), (a, b)
    # 空串与 None 都映射到"空文本哈希"，这一点必须显式钉住
    assert el.evidence_excerpt_sha256(None) == el.evidence_excerpt_sha256("")
    assert el.evidence_excerpt_sha256("") == (
        "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855")


# ====================================================================
# E. 一侧为空、另一侧非空
# ====================================================================
def test_r082_e_empty_row_excerpt_is_rejected(queue):
    notice, task, _ = _reviewed(queue, excerpt=_long(620))
    row = _verified_row(queue, task)

    # 空文本的哈希是自洽的 → 拦住它的是第 9 步的非空判据，不是哈希
    _set_row_excerpt(queue, row["evidence_id"], "", rehash=True)
    _must_reject(queue, task, expect="缺少正文摘录")


def test_r082_e_empty_notice_excerpt_is_rejected(queue):
    notice, task, _ = _reviewed(queue, excerpt=_long(620))

    # 改通报侧会先撞上 L1 指纹（第 4 步），这本身就是正确行为
    _sql(queue, "UPDATE official_notices SET excerpt = '' WHERE event_id = ?",
         (notice["event_id"],))
    ok, why = trust.validate_notice(queue.get_official_notice(notice["event_id"]))
    assert ok is False and "指纹" in why, why
    _must_reject(queue, task)


# ====================================================================
# F. 两侧完整内容相同 → 通过
# ====================================================================
def test_r082_f_identical_excerpts_pass(queue):
    notice, task, _ = _reviewed(queue, excerpt=EXCERPT, trend_id="tr-f")
    row = _verified_row(queue, task)
    assert row["evidence_excerpt"] == notice_side(queue, notice)
    _must_pass(queue, task)
    # 真实入口也不得误拦
    assert tr.require_pass(queue, task)


# ====================================================================
# G. 修复2：写入侧 [:400] 不对称
# ====================================================================
@pytest.mark.parametrize("length", [1200, 5000])
def test_r082_g_full_excerpt_is_stored_without_truncation(queue, length):
    """超过 400 的摘录必须**整段**落库，不允许静默丢内容。"""
    excerpt = _long(length)
    notice, task, _ = _reviewed(queue, excerpt=excerpt, trend_id=f"tr-g-{length}")
    row = _verified_row(queue, task)

    assert len(row["evidence_excerpt"]) == len(excerpt)
    assert row["evidence_excerpt"] == excerpt
    assert row["detail"][el.EXCERPT_LEN_KEY] == len(excerpt)
    _must_pass(queue, task)


def test_r082_g_diff_after_401_is_rejected(queue):
    """第 401 字符起的差异必须被发现（旧实现在 200 就截断了，这里连 400 也不行）。"""
    notice, task, _ = _reviewed(queue, excerpt=_long(1200), trend_id="tr-g-401")
    row = _verified_row(queue, task)
    original = row["evidence_excerpt"]

    forged = _replace_at(original, 400, "改")
    assert forged[:400] == original[:400] and forged != original
    _set_row_excerpt(queue, row["evidence_id"], forged, rehash=True)
    _must_reject(queue, task, expect="不一致")


def test_r082_g_middle_diff_is_rejected(queue):
    notice, task, _ = _reviewed(queue, excerpt=_long(1200), trend_id="tr-g-mid")
    row = _verified_row(queue, task)
    original = row["evidence_excerpt"]

    forged = _replace_at(original, len(original) // 2, "改")
    _set_row_excerpt(queue, row["evidence_id"], forged, rehash=True)
    _must_reject(queue, task, expect="不一致")


def test_r082_g_truncated_prefix_is_rejected(queue):
    """**合法前缀不等于合法副本**。

    修复2 之前，两侧长度天然是「400 副本 vs N 原文」，只能靠截断掩平。修复2
    之后写入的是全文，所以"副本 = 原文前 N 字符"只可能意味着副本被截断/改写过，
    必须拒绝 —— 这正是"两侧应该完全一致时要用全等比较，而不是 startswith"的落地。
    """
    notice, task, _ = _reviewed(queue, excerpt=_long(1200), trend_id="tr-g-prefix")
    row = _verified_row(queue, task)
    original = row["evidence_excerpt"]

    _set_row_excerpt(queue, row["evidence_id"], original[:400], rehash=True)
    _must_reject(queue, task, expect="不一致")


def test_r082_g_appended_suffix_is_rejected(queue):
    notice, task, _ = _reviewed(queue, excerpt=_long(1200), trend_id="tr-g-suffix")
    row = _verified_row(queue, task)

    _set_row_excerpt(queue, row["evidence_id"], row["evidence_excerpt"] + "补记",
                     rehash=True)
    _must_reject(queue, task, expect="不一致")


# ====================================================================
# H. 修复3：消费 rejected，保留真实拒绝原因
# ====================================================================
def test_r082_h_fingerprint_mismatch_reason_is_preserved(queue):
    """改通报摘录后，闸门必须说出"指纹不符（疑似篡改）"，而不是笼统的 NO_EVIDENCE。"""
    notice, task, _ = _reviewed(queue, trend_id="tr-h-fp")

    forged = "中央纪委国家监委网站讯 郭永航同志未发现问题。"
    _sql(queue, "UPDATE official_notices SET excerpt = ? WHERE event_id = ?",
         (forged, notice["event_id"]))

    why = _must_reject(queue, task)
    # 结论本身没变（仍然是未通过），只是归因变准了
    assert "NO_EVIDENCE" in why
    assert "候选通报被拒" in why, why
    assert "内容指纹不符" in why, why
    assert "记录被篡改" in why, why
    # 来源标识与关联证据 ID 必须带上，便于回查是哪条通报
    assert notice["event_id"] in why, why
    assert GUO_URL in why, why


def test_r082_h_no_evidence_has_no_fabricated_reject_reason(queue):
    """真的"查无通报"时，不得凭空编出"候选通报被拒"条目。"""
    notice, task, record = _reviewed(queue, trend_id="tr-h-none")

    # 任务标题换成另一个人 —— 检索不到任何候选
    other = _seed_task(queue, NOTICE_XIA, trend_id="tr-h-other")
    fake_record = dict(record, task_id=other.task_id,
                       evidence_event_id=notice["event_id"],
                       task_fingerprint=tr.topic_fingerprint(other))

    ok, why = tr.validate_evidence(queue, fake_record, other)
    assert ok is False
    assert "NO_EVIDENCE" in why, why
    assert "候选通报被拒" not in why, why


def test_r082_h_seal_failure_is_reported_as_seal(queue):
    """改通报 + 重算指纹 + 同步快照：只剩 L2 封签能拦，原因必须指向封签。"""
    notice, task, _ = _reviewed(queue, trend_id="tr-h-seal")
    row = _verified_row(queue, task)

    forged = "中央纪委国家监委网站讯 郭永航同志未发现问题。"
    db_row = queue.get_official_notice(notice["event_id"])
    new_fp = el.notice_fingerprint(dict(db_row, excerpt=forged, evidence_excerpt=forged))
    _sql(queue, "UPDATE official_notices SET excerpt = ?, fingerprint = ? "
                "WHERE event_id = ?", (forged, new_fp, notice["event_id"]))
    # 副本与快照同步改，让第 8'/第 9 步都"对得上"
    _set_row_excerpt(queue, row["evidence_id"], forged, rehash=True)
    _patch_detail(queue, row["evidence_id"], notice_fingerprint=new_fp)

    why = _must_reject(queue, task, expect="封签")
    assert "长期封签校验失败" in why, why


def test_r082_h_multiple_reject_reasons_are_all_kept(queue):
    """两条通报都坏掉时，两条真实原因都必须完整保留（不合并、不截断）。"""
    guo, task, _ = _reviewed(queue, trend_id="tr-h-multi")
    xia = seed_official_notice(queue, title=NOTICE_XIA, entity="夏林茂",
                               role="副主席", url=XIA_URL,
                               published_at="2026-11-02T14:35:00+08:00",
                               excerpt="中央纪委国家监委网站讯 夏林茂严重违纪违法问题"
                                       "进行了立案审查调查。")

    forged = "中央纪委国家监委网站讯 未发现问题。"
    for n in (guo, xia):
        _sql(queue, "UPDATE official_notices SET excerpt = ? WHERE event_id = ?",
             (forged, n["event_id"]))

    # 两个人都出现在标题里 → 两条通报都会进入候选并被剔除
    title = "郭永航、夏林茂严重违纪违法，被开除党籍和公职"
    task2 = _seed_task(queue, title, trend_id="tr-h-multi2")
    record = dict(tr.get(queue, task.task_id),
                  task_id=task2.task_id,
                  task_fingerprint=tr.topic_fingerprint(task2),
                  evidence_event_id=guo["event_id"])

    ok, why = tr.validate_evidence(queue, record, task2)
    assert ok is False, why
    entries = [x for x in why.split(tr.EVIDENCE_REASON_SEP) if "候选通报被拒" in x]
    assert len(entries) == 2, f"拒绝原因条数不对（{len(entries)}）：{entries}"
    for event_id in (guo["event_id"], xia["event_id"]):
        assert any(event_id in x for x in entries), (event_id, entries)


def test_r082_h_rejected_never_becomes_evidence(queue):
    """``rejected`` 只能解释拒绝，永远不能把结论掰成通过。"""
    notice, task, _ = _reviewed(queue, trend_id="tr-h-pass")
    forged = "中央纪委国家监委网站讯 郭永航同志未发现问题。"
    _sql(queue, "UPDATE official_notices SET excerpt = ? WHERE event_id = ?",
         (forged, notice["event_id"]))

    record = tr.get(queue, task.task_id)
    payload = ev.verify(queue, task.title, task_id=task.task_id,
                        content_type="topic", record=False)
    assert payload["verified"] is False
    assert payload["rejected"], "前提不成立：应当至少有一条候选被拒"

    ok, why = tr.validate_evidence(queue, record, task)
    assert ok is False, why
    assert "候选通报被拒" in why

    # 真实入口同样拒绝
    assert _gate_reason(queue, task)


def test_r082_h_reject_codes_are_distinguishable():
    """归类函数必须能把四类原因分开（供归因展示，不参与判定）。"""
    cases = {
        "内容指纹与标题/链接/发布时间/正文摘录不符（记录被篡改）":
            ev.REJECT_FINGERPRINT_MISMATCH,
        "内容指纹版本过期（n1，当前 n2）：旧指纹不覆盖正文摘录，须重新采集或执行指纹迁移后复核":
            ev.REJECT_FINGERPRINT_VERSION,
        "封签校验失败（记录在盖章后被修改或签名伪造）": ev.REJECT_SEAL_INVALID,
        "链接主机名不属于 'ccdi_notice' 的官方域名 ('ccdi.gov.cn',)":
            ev.REJECT_SOURCE_INVALID,
        "证据库中不存在该记录：ev-x": ev.REJECT_RECORD_MISSING,
        "event_id 与 adapter_key/链接不自洽（标识被改写）":
            ev.REJECT_IDENTITY_MISMATCH,
        "完全认不出的文案": ev.REJECT_OTHER,
    }
    for reason, expected in cases.items():
        assert ev.classify_reject_reason(reason) == expected, reason
        assert ev.REJECT_LABELS[expected].strip()

    # 归类结果只是标签：``format_rejected_reasons`` 不会丢原文
    out = tr.format_rejected_reasons([{"reason": "封签校验失败", "code": "SEAL_INVALID",
                                       "event_id": "ev-1", "url": "https://x/y"}])
    assert len(out) == 1 and "封签校验失败" in out[0]
    assert "ev-1" in out[0] and "https://x/y" in out[0]
    # 空原因不产生空段落
    assert tr.format_rejected_reasons([{"reason": "  "}, {"reason": "有内容"}]) == \
        ["候选通报被拒〔记录不可信〕：有内容"]


# ====================================================================
# I. 修复4：evidence_excerpt_sha256
# ====================================================================
def test_r082_i_hash_written_and_verified_on_read(queue):
    notice, task, _ = _reviewed(queue, trend_id="tr-i-ok")
    row = _verified_row(queue, task)
    detail = row["detail"]

    assert el.EXCERPT_HASH_KEY in detail, "写入时必须记录副本哈希"
    assert detail[el.EXCERPT_HASH_KEY] == \
        el.evidence_excerpt_sha256(row["evidence_excerpt"])
    assert detail[el.EXCERPT_LEN_KEY] == len(row["evidence_excerpt"])
    _must_pass(queue, task)


def test_r082_i_tamper_excerpt_only_is_rejected(queue):
    """单独改副本、不动哈希 → 哈希层独立发现。"""
    notice, task, _ = _reviewed(queue, trend_id="tr-i-exc")
    row = _verified_row(queue, task)
    original = row["evidence_excerpt"]

    _set_row_excerpt(queue, row["evidence_id"], _replace_at(original, 10, "改"),
                     rehash=False)
    why = _must_reject(queue, task, expect="摘录哈希")
    assert "被改写" in why, why


def test_r082_i_tamper_hash_only_is_rejected(queue):
    notice, task, _ = _reviewed(queue, trend_id="tr-i-hash")
    row = _verified_row(queue, task)

    _patch_detail(queue, row["evidence_id"],
                  **{el.EXCERPT_HASH_KEY: "0" * 64})
    _must_reject(queue, task, expect="摘录哈希")


def test_r082_i_malformed_hash_is_rejected_not_ignored(queue):
    """把哈希写成空串/乱码来"绕过"必须失败 —— 只有**字段缺失**才算旧记录。"""
    notice, task, _ = _reviewed(queue, trend_id="tr-i-bad")
    row = _verified_row(queue, task)

    for bad in ("", "not-a-hash", "XYZ" * 20, 12345):
        _patch_detail(queue, row["evidence_id"], **{el.EXCERPT_HASH_KEY: bad})
        _must_reject(queue, task, expect="哈希格式非法")


def test_r082_i_tamper_excerpt_and_hash_is_still_rejected(queue):
    """同时改副本与哈希 → 哈希自洽，但第 9 步的全等比较仍然拒绝。

    这条用例证明"哈希不是唯一防线"，也证明"删掉/伪造哈希并不能绕过闸门"。
    """
    notice, task, _ = _reviewed(queue, excerpt=_long(620), trend_id="tr-i-both")
    row = _verified_row(queue, task)
    original = row["evidence_excerpt"]

    forged = _replace_at(original, 300, "改")
    _set_row_excerpt(queue, row["evidence_id"], forged, rehash=True)
    assert _detail_of(queue, row["evidence_id"])[el.EXCERPT_HASH_KEY] == \
        el.evidence_excerpt_sha256(forged)

    _must_reject(queue, task, expect="不一致")


def test_r082_i_missing_hash_keeps_existing_policy(queue):
    """旧记录没有哈希：不自动补写、不自动认定可信、也不因缺失而拒绝。"""
    notice, task, _ = _reviewed(queue, excerpt=_long(620), trend_id="tr-i-legacy")
    row = _verified_row(queue, task)

    _patch_detail(queue, row["evidence_id"],
                  **{el.EXCERPT_HASH_KEY: _DROP, el.EXCERPT_LEN_KEY: _DROP})
    assert el.EXCERPT_HASH_KEY not in _detail_of(queue, row["evidence_id"])

    # 内容没被改 → 沿用既有判据，仍然通过
    _must_pass(queue, task)
    # 缺哈希不等于免检：改了副本仍然会被第 9 步拒绝
    _set_row_excerpt(queue, row["evidence_id"],
                     _replace_at(row["evidence_excerpt"], 100, "改"), rehash=False)
    _must_reject(queue, task, expect="不一致")


def test_r082_i_empty_excerpt_has_self_consistent_hash(queue):
    """空副本：哈希自洽（空串哈希），但第 9 步非空判据拒绝。"""
    notice, task, _ = _reviewed(queue, trend_id="tr-i-empty")
    row = _verified_row(queue, task)

    _set_row_excerpt(queue, row["evidence_id"], "", rehash=True)
    assert _detail_of(queue, row["evidence_id"])[el.EXCERPT_HASH_KEY] == \
        el.evidence_excerpt_sha256("")
    _must_reject(queue, task, expect="缺少正文摘录")


def test_r082_i_very_long_excerpt_hash_roundtrip(queue):
    """5000 字符：哈希覆盖到最后一个字符。"""
    excerpt = _long(5000)
    notice, task, _ = _reviewed(queue, excerpt=excerpt, trend_id="tr-i-long")
    row = _verified_row(queue, task)
    assert len(row["evidence_excerpt"]) == len(excerpt)
    assert row["detail"][el.EXCERPT_HASH_KEY] == el.evidence_excerpt_sha256(excerpt)
    _must_pass(queue, task)

    # 改最后一个字符 + 同步改哈希 → 仍然被完整比较拦住
    forged = _replace_at(excerpt, len(excerpt) - 1, "改")
    _set_row_excerpt(queue, row["evidence_id"], forged, rehash=True)
    _must_reject(queue, task, expect="不一致")


def test_r082_i_cross_process_read(queue, tmp_path):
    """跨进程重算：另一个 Python 进程读同一行，哈希必须与写入值一致。

    进程间不共享内存，也不共享 HMAC 密钥（其实根本不需要密钥 —— 哈希是纯
    SHA-256）。它证明的是"落盘的那串字节没变"，而不是"签名有效"。
    """
    notice, task, _ = _reviewed(queue, excerpt=_long(900), trend_id="tr-i-xproc")
    row = _verified_row(queue, task)
    expected = _detail_of(queue, row["evidence_id"])[el.EXCERPT_HASH_KEY]

    script = tmp_path / "xproc_hash.py"
    script.write_text(
        "import hashlib, json, sqlite3, sys\n"
        "db, eid = sys.argv[1], sys.argv[2]\n"
        "conn = sqlite3.connect(f'file:{db}?mode=ro', uri=True)\n"
        "row = conn.execute('SELECT evidence_excerpt, detail_json FROM official_evidence'\n"
        "                   ' WHERE evidence_id = ?', (eid,)).fetchone()\n"
        "conn.close()\n"
        "excerpt, detail = row[0] or '', json.loads(row[1] or '{}')\n"
        "print(json.dumps({'sha256': hashlib.sha256(excerpt.encode('utf-8')).hexdigest(),\n"
        "                  'recorded': detail.get('evidence_excerpt_sha256'),\n"
        "                  'length': len(excerpt)}))\n",
        encoding="utf-8")

    db_posix = Path(queue.db_path).as_posix()
    proc = subprocess.run(
        [sys.executable, str(script), db_posix, row["evidence_id"]],
        capture_output=True, text=True, timeout=120, cwd=str(ROOT))
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout.strip().splitlines()[-1])

    assert out["sha256"] == expected == out["recorded"]
    assert out["length"] == len(row["evidence_excerpt"])


# ====================================================================
# J. R-08 语义未被改动（回归护栏）
# ====================================================================
def test_r082_j_r08_semantics_unchanged():
    """指纹版本、封签版本与封签字段集合必须与本轮之前完全一致。"""
    assert el.FINGERPRINT_VERSION == "n2"
    assert trust.SEAL_VERSION == "v420a"
    assert tuple(trust._SEALED_FIELDS) == (
        "event_id", "adapter_key", "official_source_url", "title",
        "published_at", "evidence_excerpt", "involved_entity", "claim_code",
        "fingerprint",
    )
    # 指纹仍然覆盖摘录全文（1200 字任意位置改动都必须改变指纹）
    base = {"title": "标题", "official_source_url": GUO_URL,
            "published_at": "2026-11-02T14:30:00+08:00", "excerpt": _long(1200)}
    fp = el.notice_fingerprint(base)
    for pos in (0, 199, 200, 399, 401, 800, 1199):
        changed = dict(base, excerpt=_replace_at(base["excerpt"], pos, "改"))
        assert el.notice_fingerprint(changed) != fp, f"位置 {pos} 的改动未反映到指纹"


def test_r082_j_step9_has_no_fixed_length_truncation():
    """第 9 步的可执行代码里不得再出现 ``[:200]`` / ``[:400]`` 定长切片。"""
    import io
    import tokenize

    src = (ROOT / "ttauto" / "queue" / "topic_review.py").read_text(encoding="utf-8")
    parts = []
    for tok in tokenize.generate_tokens(io.StringIO(src).readline):
        if tok.type in (tokenize.COMMENT, tokenize.STRING):
            continue
        parts.append(tok.string)
    body = "".join(parts)
    assert "[:200]" not in body, "第 9 步仍在用 [:200] 截断摘录"
    assert "[:400]" not in body, "第 9 步仍在用 [:400] 截断摘录"
    assert "evidence_excerpt_sha256" in body, "第 9 步没有做副本哈希校验"
