"""V4.2-A.4 / N-2：发布闸门完整拒绝原因返回。

## N-2 是什么

``ttauto/publisher/__init__.py`` 里写死了一句：

```python
raise PublishBlockedError("放行闸门拒绝发布：" + "；".join(result.reasons[:5]))
```

``result.reasons`` 本身是**完整**的（``GateResult.reasons``），但展示层只取前 5 条。
后果：

* 第 6 条之后的拒绝原因在异常消息里**彻底消失**；
* 异常对象上没有任何结构化字段可以回捞，调用方拿到的字符串就是全部信息；
* 现场只能看到"被拒了"，看不到"还因为什么被拒"，归因只能靠重跑。

同类问题在 ``release_gate.assert_release``（同样 ``[:5]``）、
``check()`` 的 ``blocking[:3]``、``pipeline`` 的 ``blocking_reasons[:5]`` / ``[:8]``、
``cli`` 的 ``blocking_reasons[:8]`` 上都存在。

## 修复口径

把"完整"和"摘要"拆成两个显式的 API：

| 用途 | API | 是否截断 |
|---|---|---|
| 内部判定 / 归因 / 审计 | ``GateResult.reasons``、``GateResult.checks``、``ReleaseBlockedError.reasons``、``PublishBlockedError.reasons`` | **永不截断** |
| 界面/CLI 摘要 | ``format_reasons(limit=N)``、``GateResult.summary()`` | 截断，但**必须显式标注省略条数** |

本文件锁定的就是这条分界：凡是结构化字段必须与 ``checks`` 一一对应；
凡是缩略展示必须自报"还有多少条没显示"。
"""
from __future__ import annotations

import logging
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from content_quality import release_gate as rg  # noqa: E402
from content_quality import seal_key  # noqa: E402
from ttauto.publisher import (  # noqa: E402
    DryRunPublisher,
    PublishBlockedError,
    ToutiaoPublisher,
)

#: 一个**不会**触发"公共事件必须带官方证据"的中性标题 ——
#: 本文件测的是"原因是否完整"，不是公共事件识别。
NEUTRAL_TITLE = "本市马拉松赛事周末顺利举行"


# ====================================================================
# 最小替身：一个必然被拒绝的任务
# ====================================================================
class _Task:
    def __init__(self, task_id="t-n2-1", *, status="COLLECTED",
                 content_type="micro_post", title=NEUTRAL_TITLE,
                 payload=None, trend_id=""):
        self.task_id = task_id
        self.status = status
        self.content_type = content_type
        self.title = title
        self.payload = payload or {"content": {"content_type": content_type,
                                               "title": title,
                                               "body": "正文"}}
        self.trend_id = trend_id


class _Queue:
    def __init__(self, task):
        self._task = task

    def get_task(self, tid):
        return self._task if tid == self._task.task_id else None


@pytest.fixture
def blocked_task(tmp_path, monkeypatch):
    """一个状态/审核记录/密钥三重不满足的任务 → 拒绝原因必然 > 5 条。"""
    # 把密钥目录指到一个**空目录**：status() 只读 → seal_key_available 必然失败。
    # （顺便证明 N-3 之后这里不会因为查状态而"自动变可用"）
    d = tmp_path / "seal"
    d.mkdir()
    monkeypatch.setenv(seal_key.ENV_KEY_DIR, str(d))
    monkeypatch.delenv(seal_key.ENV_KEY_FILE, raising=False)
    seal_key.reset_cache()
    try:
        yield _Task(), _Queue
    finally:
        seal_key.reset_cache()


def _gate(queue, task):
    return rg.ReleaseGate(None, task_queue=queue(task))


# ====================================================================
# 1. GateResult 保留全部失败项
# ====================================================================
def test_n2_01_gate_result_keeps_all_failed_checks(blocked_task):
    """``check_by_task_id`` 的 ``reasons`` / ``checks`` 与失败项**逐一对应**。"""
    task, Q = blocked_task
    res = _gate(Q, task).check_by_task_id(task.task_id)

    assert res.ok is False
    failed = res.failed_checks()
    assert len(failed) > 5, f"前置条件不成立：只有 {len(failed)} 项失败，测不出截断"
    assert len(res.reasons) == len(failed), (
        f"原因条数({len(res.reasons)}) 与失败检查项({len(failed)}) 不一致 —— "
        "有失败项没进入 reasons")
    # 每个失败项的名字都必须能在 reasons 里找到
    joined = "；".join(res.reasons)
    for c in failed:
        assert c.name in joined, f"检查项 {c.name} 不在拒绝原因里"


def test_n2_02_all_checks_still_participate_in_judgement(blocked_task):
    """没有"只记录不影响结论"的软检查：``ok == all(c.ok)``。"""
    task, Q = blocked_task
    res = _gate(Q, task).check_by_task_id(task.task_id)
    assert res.ok == all(c.ok for c in res.checks)
    assert res.ok is (not res.failed_checks())


def test_n2_03_final_evidence_review_failures_are_all_reported(blocked_task):
    """``_extra_checks``（发布前证据复核）的失败项必须**全部**进入 reasons。"""
    task, Q = blocked_task
    res = _gate(Q, task).check_by_task_id(task.task_id)
    names = res.failed_check_names()
    # 密钥不可用是这一组里最容易被"前 5 条"挤掉的一项，专门点名
    assert "seal_key_available" in names, f"证据复核项没进终判：{names}"
    assert any(r.startswith("seal_key_available") for r in res.reasons), res.reasons


# ====================================================================
# 2. 发布器异常携带完整原因
# ====================================================================
def test_n2_04_publisher_message_contains_every_reason(blocked_task):
    """``PublishBlockedError`` 消息里必须包含**全部**原因，而不只是前 5 条。"""
    task, Q = blocked_task
    gate = _gate(Q, task)
    expected = gate.check_by_task_id(task.task_id)

    pub = ToutiaoPublisher(enabled=False, gate=gate, task_queue=Q(task))
    with pytest.raises(PublishBlockedError) as ei:
        pub.publish("micro_post", {"task_id": task.task_id})

    msg = str(ei.value)
    assert len(expected.reasons) > 5, "前置条件不成立：原因不足 6 条"
    missing = [r for r in expected.reasons if r not in msg]
    assert not missing, f"异常消息漏掉了 {len(missing)} 条原因：{missing}"
    # 第 6 条以后也必须可见（这正是旧实现丢掉的部分）
    assert expected.reasons[5] in msg, (
        f"第 6 条原因没进消息，疑似仍在截断：{expected.reasons[5]}")


def test_n2_05_publisher_exception_carries_structured_reasons(blocked_task):
    """异常对象上必须有完整结构化字段，调用方不必从字符串里抠。"""
    task, Q = blocked_task
    gate = _gate(Q, task)
    expected = gate.check_by_task_id(task.task_id)

    pub = ToutiaoPublisher(enabled=False, gate=gate, task_queue=Q(task))
    with pytest.raises(PublishBlockedError) as ei:
        pub.publish("micro_post", {"task_id": task.task_id})

    exc = ei.value
    assert exc.reasons == expected.reasons, "异常上的 reasons 与闸门结果不一致"
    assert len(exc.failed_checks) == len(expected.failed_checks())
    assert exc.failed_checks[0]["name"], "failed_checks 缺 name 字段"
    assert exc.gate_result is not None, "没有挂闸门原始结果，无法回查全部 checks"
    assert exc.gate_result.reasons == expected.reasons


def test_n2_06_publisher_logs_complete_reason_list(blocked_task, caplog):
    """日志里同样是完整列表（不能"消息截断、日志完整"这种两套事实）。"""
    task, Q = blocked_task
    gate = _gate(Q, task)
    expected = gate.check_by_task_id(task.task_id)

    pub = ToutiaoPublisher(enabled=False, gate=gate, task_queue=Q(task))
    with caplog.at_level(logging.ERROR, logger="ttauto.publisher"):
        with pytest.raises(PublishBlockedError):
            pub.publish("micro_post", {"task_id": task.task_id})

    text = "\n".join(r.getMessage() for r in caplog.records)
    # ``%s`` 格式化列表会走 ``repr``，路径里的反斜杠被写成 ``\\`` ——
    # 归一化后再比对，避免把转义差异误判成"原因丢失"。
    text_norm = text.replace("\\\\", "\\")
    missing = [r for r in expected.reasons if r not in text_norm]
    assert not missing, f"日志漏掉 {len(missing)} 条原因：{missing}"


# ====================================================================
# 3. assert_release 同样完整
# ====================================================================
def test_n2_07_assert_release_keeps_all_reasons(blocked_task):
    """``ReleaseGate.assert_release`` 不再 ``reasons[:5]``。"""
    task, Q = blocked_task
    gate = _gate(Q, task)
    res = gate.check_by_task_id(task.task_id)

    with pytest.raises(rg.ReleaseBlockedError) as ei:
        gate.assert_release(res)
    exc = ei.value
    assert exc.reasons == res.reasons
    assert len(exc.reasons) > 5
    msg = str(exc)
    assert not [r for r in res.reasons if r not in msg], "消息里漏了原因"
    assert len(exc.failed_checks) == len(res.failed_checks())


def test_n2_08_assert_release_is_noop_when_ok():
    """通过时不得抛错（防止"加了结构化字段把正常路径搞坏"）。"""
    res = rg.GateResult(ok=True, checks=[rg.GateCheck("x", True, "")])
    rg.ReleaseGate(None).assert_release(res)          # 不抛即通过


# ====================================================================
# 4. 摘要 vs 完整：显式分界
# ====================================================================
def test_n2_09_format_reasons_default_is_complete(blocked_task):
    task, Q = blocked_task
    res = _gate(Q, task).check_by_task_id(task.task_id)
    text = rg.format_reasons(res.reasons)
    assert not [r for r in res.reasons if r not in text]


def test_n2_10_format_reasons_with_limit_declares_omission(blocked_task):
    """缩略必须自报"还有多少条没显示"，不允许悄悄截断。"""
    task, Q = blocked_task
    res = _gate(Q, task).check_by_task_id(task.task_id)
    text = rg.format_reasons(res.reasons, limit=5)
    omitted = len(res.reasons) - 5
    assert omitted > 0
    assert f"另有 {omitted} 条未展示" in text, f"截断没有声明省略条数：{text}"
    # 前 5 条仍然在
    for r in res.reasons[:5]:
        assert r in text


def test_n2_11_gate_result_summary_reports_totals(blocked_task):
    task, Q = blocked_task
    res = _gate(Q, task).check_by_task_id(task.task_id)
    s = res.summary()
    assert s["reasons_total"] == len(res.reasons)
    assert s["checks_failed"] == len(res.failed_checks())
    assert s["checks_total"] == len(res.checks)
    assert s["reasons_omitted"] == max(len(res.reasons) - rg.DISPLAY_REASON_LIMIT, 0)
    assert len(s["reasons_preview"]) == min(len(res.reasons),
                                            rg.DISPLAY_REASON_LIMIT)
    assert s["ok"] == res.ok and s["trusted"] is True


def test_n2_12_publish_blocked_error_format_reasons_marks_omission(blocked_task):
    task, Q = blocked_task
    gate = _gate(Q, task)
    pub = ToutiaoPublisher(enabled=False, gate=gate, task_queue=Q(task))
    with pytest.raises(PublishBlockedError) as ei:
        pub.publish("micro_post", {"task_id": task.task_id})
    exc = ei.value
    short = exc.format_reasons(limit=3)
    assert len(exc.reasons) > 3
    assert f"另有 {len(exc.reasons) - 3} 条未展示" in short


# ====================================================================
# 5. dry_run 观测面同样完整
# ====================================================================
def test_n2_13_dry_run_gate_info_is_complete(blocked_task):
    """``DryRunPublisher`` 的 ``extra["gate"]`` 不做 ``[:5]``。"""
    task, Q = blocked_task
    gate = _gate(Q, task)
    expected = gate.check_by_task_id(task.task_id)

    pub = DryRunPublisher(gate=gate, task_queue=Q(task))
    out = pub.publish("micro_post", {"task_id": task.task_id})

    info = (out.extra or {}).get("gate") or {}
    assert info.get("ok") is False
    assert info["reasons"] == expected.reasons, "观测面仍然截断了原因"
    assert info["reasons_total"] == len(expected.reasons)
    assert info["checks_total"] == len(expected.checks)
    assert set(info["failed_checks"]) == set(expected.failed_check_names())


# ====================================================================
# 6. 源码级防回归：闸门/发布器路径不得再有定长截断
# ====================================================================
TRUNCATION_PATTERNS = (
    r"reasons\[\s*:\s*\d+\s*\]",
    r"reasons\[:\s*5\s*\]",
    r"blocking(?:_reasons)?\[\s*:\s*\d+\s*\]",
)


def _code_only(src: str) -> str:
    """去掉注释与字符串字面量，只留可执行代码（用于防回归扫描）。"""
    import io
    import tokenize

    parts = []
    try:
        for tok in tokenize.generate_tokens(io.StringIO(src).readline):
            if tok.type in (tokenize.COMMENT, tokenize.STRING):
                continue
            parts.append(tok.string)
    except tokenize.TokenError:            # 语法不完整时退化为原文，宁可多报
        return src
    return "".join(parts)


@pytest.mark.parametrize("rel", [
    "content_quality/release_gate.py",
    "ttauto/publisher/__init__.py",
    "ttauto/pipeline/__init__.py",
])
def test_n2_14_no_fixed_length_truncation_in_gate_path(rel):
    """闸门/发布器/流水线**代码**里不得再用定长切片截断拒绝原因。

    只扫代码，不扫注释与文档字符串 —— 文档里为了说明"旧实现错在哪"会引用
    ``reasons[:5]``，那不是违规。用 ``tokenize`` 去掉 STRING / COMMENT
    之后剩下的才是可执行代码。
    """
    src = (ROOT / rel).read_text(encoding="utf-8")
    body = _code_only(src)
    hits = []
    for pat in TRUNCATION_PATTERNS:
        hits.extend(m.group(0) for m in re.finditer(pat, body))
    assert not hits, f"{rel} 的代码里仍存在定长截断：{hits}"


def test_n2_15_release_gate_exposes_both_apis():
    """完整与摘要必须是两个显式入口，而不是一个函数靠参数猜意图。"""
    assert callable(rg.format_reasons)
    assert isinstance(rg.DISPLAY_REASON_LIMIT, int) and rg.DISPLAY_REASON_LIMIT > 0
    res = rg.GateResult(ok=False, reasons=["a", "b", "c"])
    assert res.format_reasons() == "a；b；c"
    assert hasattr(res, "summary") and hasattr(res, "failed_checks")
