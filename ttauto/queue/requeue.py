"""D-063（负责人 12-04 12:38）：受控重排入口 FAILED → SELECTED。

状态机（:mod:`ttauto.queue.status`）里 FAILED 只能到 READY / BLOCKED / REJECTED，重采集又按标题 + 来源去重，
因模型/网络失败的任务没有合规的回到生成的入口。本模块只开一条**受控**路径，``ALLOWED_TRANSITIONS`` 不动：

1. 只允许 FAILED → SELECTED；
2. 失败原因须属于封闭白名单（模型/网络类，见 :data:`REQUEUE_ERROR_TYPES`），按库里的记录逐项识别；
   无法确定归类的一律拒绝；校验/事实核查/合规/版权/时效等失败一律拒绝；
3. 重排前重新过选题审核与新鲜度门（复用 ``topic_review.require_pass``：PASS 记录 7 天复用窗口 +
   ``topic_gate.evaluate_freshness`` 7 天时效，时钟可注入），过期直接拒绝；
4. 每任务重排次数上限默认 1（``config.queue.requeue_max_per_task`` 存在时取它；config.yaml 未改，缺省即 1）；
5. 审计写进 ``tasks.payload_json`` 的 ``requeue.history``（追加，不覆盖）；原失败记录（``last_error``、
   ``payload.generation``）原样保留，并在审计条目里留一份快照；
6. 全部在一个 ``BEGIN IMMEDIATE`` 事务里：任一步失败整体回滚，库字节不变；
7. 不发布、不触发 Publisher / 调度；写库前过 db_guard（``TaskQueue._tx``）。
"""
from __future__ import annotations

import json
import os
import re
from datetime import datetime
from typing import Any, Dict, List, Optional

from . import status as st
from . import topic_review
from .models import Task
from .store import TransactionControlRefused, TransactionEndedEarly, merge_payload

#: 封闭白名单：``payload.generation.error_type``（= ttauto/writer/service.py 里 ``type(exc).__name__``，
#: 异常类定义在 ttauto/writer/model_client.py）→ 归类
REQUEUE_ERROR_TYPES = {
    "ModelTimeout": "模型调用超时（requests Timeout）",
    "ModelConnectionError": "模型网络层失败（requests RequestException 等）",
    "ModelHTTPError": "模型服务端 5xx（仅 HTTP 500–599；4xx 不在内）",
}
#: ModelHTTPError 只认 5xx：``generation.error`` 由 model_client 写成「模型返回 HTTP <status>：…」
_HTTP_5XX = re.compile(r"^模型返回 HTTP 5[0-9]{2}：")
#: pipeline 生成失败时写的 last_error 前缀（ttauto/pipeline/__init__.py：f"生成失败（{gen.status}）：{gen.error}"）
_LAST_ERROR_PREFIX = "生成失败（FAILED）："
#: 出现任一键说明任务走过生成之后的阶段（校验/审核/就绪等），失败不是生成阶段的模型/网络失败 → 拒绝
_LATER_STAGE_KEYS = ("validation", "quality_check", "review", "ready_at", "ready_via", "content",
                     "publish", "published", "publisher")
DEFAULT_MAX_REQUEUES = 1

# ---- D-063b（负责人 12-04 13:19）----
# B2：payload 顶层键与 generation 子键改为封闭白名单（按「生成阶段失败」的任务实际写出的结构，从代码取证）：
#   * 采集：ttauto/collector/base.py ``TopicItem.to_payload``（title/source/adapter_key/source_url/trend_id/
#     hot_value/rank/collected_at/extra/merged_sources）；ttauto/collector/news.py ``to_payload`` 另加 news；
#   * 选题：ttauto/pipeline/__init__.py 372 行（scheduler/quota.py 514 行同）写 content_type；
#   * 生成失败：ttauto/pipeline/__init__.py 451–456 行写 generation（gen_meta）与 asset_link_ids；
#   * 本模块：requeue（重排审计）。
#: 名单外任何顶层键（fact_check/compliance/copyright/大小写变体等）即拒
PAYLOAD_TOP_KEYS = frozenset({
    "title", "source", "adapter_key", "source_url", "trend_id", "hot_value", "rank", "collected_at",
    "extra", "merged_sources", "news", "content_type", "generation", "asset_link_ids", "requeue",
})
#: ttauto/pipeline/__init__.py ``gen_meta``（424–442 行）的键；素材缺失分支（413 行）写的是其子集
GENERATION_KEYS = frozenset({
    "ok", "status", "model_status", "is_ai", "model", "provider", "model_source", "prompt_version",
    "generated_at", "latency_ms", "usage", "trend_id", "source_url", "error_type", "error", "material",
})
#: B3：重排审计结构（本模块写出的，键名精确匹配）
REQUEUE_KEYS = frozenset({"history", "count"})
#: D-063 写出的审计条目键；D-063b 起另加 clock_override（test 角色 --now 的留痕，未传为 None）
REQUEUE_ENTRY_KEYS_D063 = frozenset({
    "from_status", "to_status", "failure_error_type", "failure_category", "failure_last_error",
    "failure_generation", "operator", "at", "reason", "seq",
})
REQUEUE_ENTRY_KEYS = REQUEUE_ENTRY_KEYS_D063 | {"clock_override"}
#: B1：只有该数据库角色下才接受显式判定时钟（--now）
NOW_ALLOWED_ROLE = "test"
#: 测试注入口：写库之后、提交之前调用（默认 None）
_pre_commit_hook = None


class RequeueRefused(Exception):
    def __init__(self, code: str, reason: str):
        self.code = code
        self.reason = reason
        super().__init__(f"[{code}] {reason}")


class RequeueTxnBroken(Exception):
    """D-063b B4：事务被提前结束——写入可能已生效，不是「拒绝且库未改」。"""

    code = "TXN_ENDED_EARLY"

    def __init__(self, reason: str):
        self.reason = reason
        super().__init__(f"[{self.code}] {reason}")


def resolve_clock_override(now: Any) -> Optional[datetime]:
    """D-063b B1：显式判定时钟只在 TTAUTO_DB_ROLE=test 下可用，且必须带时区；其他角色传入即拒。
    返回值**只用于追加一道更严的新鲜度检查与审计留痕**，从不替代真实时钟。"""
    if now is None or now == "":
        return None
    role = str(os.environ.get("TTAUTO_DB_ROLE", "")).strip().lower()
    if role != NOW_ALLOWED_ROLE:
        raise RequeueRefused("NOW_NOT_ALLOWED",
                             f"--now 只在 TTAUTO_DB_ROLE=test 下可用（当前角色：{role or '未设置'}），拒绝")
    if isinstance(now, datetime):
        dt = now
    else:
        try:
            dt = datetime.fromisoformat(str(now).strip())
        except ValueError:
            raise RequeueRefused("NOW_INVALID", f"--now 无法解析：{now!r}") from None
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise RequeueRefused("NOW_INVALID", f"--now 必须带时区：{now!r}")
    return dt


def requeue_history(payload: Dict[str, Any]) -> List[Dict[str, Any]]:
    """D-063b B3：读出重排历史；结构异常一律失败关闭（不当作 0 次，不重置次数）。"""
    if "requeue" not in payload:
        return []
    rq = payload.get("requeue")
    bad = "重排审计记录结构异常（payload.requeue），失败关闭、不重置次数"
    if not isinstance(rq, dict) or set(rq.keys()) != REQUEUE_KEYS:
        raise RequeueRefused("REQUEUE_RECORD_INVALID", bad + "：须为仅含 history/count 的对象")
    history, count = rq.get("history"), rq.get("count")
    if not isinstance(history, list) or not history:
        raise RequeueRefused("REQUEUE_RECORD_INVALID", bad + "：history 须为非空列表")
    if type(count) is not int or count != len(history):
        raise RequeueRefused("REQUEUE_RECORD_INVALID", bad + "：count 须为整数且等于 history 条数")
    for i, e in enumerate(history):
        if not isinstance(e, dict) or set(e.keys()) not in (REQUEUE_ENTRY_KEYS, REQUEUE_ENTRY_KEYS_D063):
            raise RequeueRefused("REQUEUE_RECORD_INVALID", bad + f"：第 {i + 1} 条键名不符")
        if type(e.get("seq")) is not int or e.get("seq") != i + 1:
            raise RequeueRefused("REQUEUE_RECORD_INVALID", bad + f"：第 {i + 1} 条序号不符")
    return [dict(e) for e in history]


def resolve_max_requeues(config: Any = None) -> int:
    q = getattr(config, "queue", None) if config is not None else None
    raw = getattr(q, "requeue_max_per_task", None) if q is not None else None
    if raw is None and isinstance(q, dict):
        raw = q.get("requeue_max_per_task")
    try:
        n = int(raw)
    except (TypeError, ValueError):
        return DEFAULT_MAX_REQUEUES
    return n if n >= 0 else DEFAULT_MAX_REQUEUES


def classify_failure(task: Any) -> str:
    """返回白名单里的 error_type；不属于或无法确定一律抛 :class:`RequeueRefused`。"""
    payload = getattr(task, "payload", None) or {}
    if not isinstance(payload, dict):
        raise RequeueRefused("FAILURE_UNCLASSIFIABLE", "payload 不是对象，无法确定失败原因")
    later = [k for k in _LATER_STAGE_KEYS if k in payload]
    if later:
        raise RequeueRefused("FAILURE_NOT_MODEL",
                             f"任务走过生成之后的阶段（{', '.join(later)}），失败不属于模型/网络类")
    extra = sorted(str(k) for k in payload if k not in PAYLOAD_TOP_KEYS)
    if extra:
        raise RequeueRefused("FAILURE_UNCLASSIFIABLE",
                             f"payload 含封闭名单外的顶层键（{', '.join(extra[:8])}），无法确定是生成阶段失败")
    gen = payload.get("generation")
    if not isinstance(gen, dict):
        raise RequeueRefused("FAILURE_UNCLASSIFIABLE", "没有生成阶段的失败记录（payload.generation），无法确定归类")
    gextra = sorted(str(k) for k in gen if k not in GENERATION_KEYS)
    if gextra:
        raise RequeueRefused("FAILURE_UNCLASSIFIABLE",
                             f"generation 含封闭名单外的子键（{', '.join(gextra[:8])}），无法确定归类")
    raw_type, raw_err = gen.get("error_type"), gen.get("error")
    if not isinstance(raw_type, str) or not isinstance(raw_err, str) or not raw_err.strip():
        raise RequeueRefused("FAILURE_UNCLASSIFIABLE", "generation.error_type/error 须为字符串且 error 非空，无法确定归类")
    etype = raw_type
    err = raw_err
    if gen.get("ok") is not False or str(gen.get("status") or "") != "FAILED":
        raise RequeueRefused("FAILURE_UNCLASSIFIABLE", "生成记录不是 ok=false / status=FAILED，无法确定归类")
    if etype not in REQUEUE_ERROR_TYPES:
        raise RequeueRefused("FAILURE_NOT_MODEL", f"失败类型 {etype or '空'} 不在模型/网络类封闭白名单内")
    if etype == "ModelHTTPError" and not _HTTP_5XX.match(err):
        raise RequeueRefused("FAILURE_NOT_MODEL", "HTTP 失败不是 5xx（4xx 属请求/鉴权问题，不重排）")
    last = str(getattr(task, "last_error", "") or "")
    if last != (_LAST_ERROR_PREFIX + err)[:2000]:
        raise RequeueRefused("FAILURE_UNCLASSIFIABLE", "last_error 与生成失败记录不一致，无法确定归类")
    return etype


def requeue_failed(queue: Any, task_id: str, *, reason: str, operator: str,
                   now: Any = None, max_requeues: int = DEFAULT_MAX_REQUEUES) -> Dict[str, Any]:
    """受控重排。成功返回审计条目；任何拒绝抛 :class:`RequeueRefused`（库不变）。"""
    reason = str(reason or "").strip()
    operator = str(operator or "").strip()
    if not reason:
        raise RequeueRefused("REASON_REQUIRED", "必须给出重排理由（--reason）")
    if not operator:
        raise RequeueRefused("OPERATOR_REQUIRED", "必须给出操作者")
    clock_override = resolve_clock_override(now)      # D-063b B1：非 test 角色或不带时区即拒
    try:
        return _requeue_in_tx(queue, task_id, reason=reason, operator=operator,
                              clock_override=clock_override, max_requeues=max_requeues)
    except TransactionEndedEarly as exc:
        raise RequeueTxnBroken(f"{exc}；需人工核查该任务的状态与 payload") from None
    except TransactionControlRefused as exc:      # D-064 T1：编译期拒绝，事务未被结束且已整体回滚
        raise RequeueRefused("TXN_CONTROL_REFUSED", str(exc)) from None


def _requeue_in_tx(queue: Any, task_id: str, *, reason: str, operator: str,
                   clock_override: Optional[datetime], max_requeues: int) -> Dict[str, Any]:
    with queue._tx() as conn:
        row = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
        if row is None:
            raise RequeueRefused("TASK_NOT_FOUND", f"任务不存在：{task_id}")
        task = Task.from_row(row)
        if task.status != st.FAILED:
            raise RequeueRefused("NOT_FAILED", f"只处理 FAILED，当前状态为 {task.status}")
        etype = classify_failure(task)
        payload = dict(task.payload or {})
        history = requeue_history(payload)
        if len(history) >= int(max_requeues):
            raise RequeueRefused("REQUEUE_LIMIT", f"该任务已重排 {len(history)} 次，上限 {max_requeues} 次")
        # D-063b B1：新鲜度一律按真实时钟判定；test 角色给了 --now 时，**另外**再按该时钟判一次（两次都须通过，更严）
        try:
            topic_review.require_pass(queue, task, now=None)
            if clock_override is not None:
                topic_review.require_pass(queue, task, now=clock_override)
        except topic_review.TopicReviewBlocked as exc:
            raise RequeueRefused("TOPIC_NOT_FRESH", f"新鲜度/选题审核未通过：{exc.reason}") from None
        entry = {
            "from_status": task.status,
            "to_status": st.SELECTED,
            "failure_error_type": etype,
            "failure_category": REQUEUE_ERROR_TYPES[etype],
            "failure_last_error": str(task.last_error or ""),
            "failure_generation": dict(payload.get("generation") or {}),
            "operator": operator,
            "at": topic_review._stamp(None),          # D-063b B1：审计时间一律真实时钟
            "reason": reason[:500],
            "seq": len(history) + 1,
            "clock_override": topic_review._stamp(clock_override) if clock_override is not None else None,
        }
        history.append(entry)
        new_payload = merge_payload(payload, {"requeue": {"history": history, "count": len(history)}})
        conn.execute(
            "UPDATE tasks SET status = ?, payload_json = ?, updated_at = ?, claimed_at = NULL, claimed_by = NULL"
            " WHERE task_id = ? AND status = ?",
            (st.SELECTED, json.dumps(new_payload, ensure_ascii=False, sort_keys=True), entry["at"],
             task_id, st.FAILED))
        if _pre_commit_hook is not None:
            _pre_commit_hook(conn, entry)
        if not conn.in_transaction:      # D-063b B4：提交前确认事务未被提前结束（_tx 也会再查一次）
            raise TransactionEndedEarly("重排写入后发现事务已被提前结束，写入可能已经生效（不是回滚）")
        return entry


__all__ = ["REQUEUE_ERROR_TYPES", "DEFAULT_MAX_REQUEUES", "RequeueRefused", "RequeueTxnBroken", "classify_failure",
           "requeue_failed", "resolve_max_requeues", "resolve_clock_override", "requeue_history",
           "PAYLOAD_TOP_KEYS", "GENERATION_KEYS", "REQUEUE_KEYS", "REQUEUE_ENTRY_KEYS", "REQUEUE_ENTRY_KEYS_D063"]
