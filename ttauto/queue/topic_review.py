"""选题安全审核闸门（V4.1.2 / F-01）。

把 ``content_quality.hot_selector.screen_topic`` 的结论落成**可核验、可复核**的记录，
并让这条记录成为所有生产入口的共同前置条件：

```
COLLECTED --(必须有 PASS 记录)--> SELECTED --(生成)--> ...
```

为什么放在这里而不是只放在 CLI：

* CLI 只能守住 ``select`` 一条路；
* ``scheduler.runner`` 走的是 ``claim_for_processing``（不改状态），
  ``pipeline.run_for_task`` 自己也会做 ``COLLECTED → SELECTED``，
  ``quota.build_daily_plan`` 又是一条；
* 只要有一条路不查记录，就等于没有闸门。

因此本模块提供三层：

1. **执行层**（:func:`review_task` / :func:`ensure`）：真正跑选题审核并写记录；
2. **守卫层**（:func:`validate` / :func:`require_pass` / :func:`assert_enter_selected`）：
   被 ``TaskQueue.update_status``、``ContentPipeline.run_for_task``、
   ``DailyRunner`` 调用。没有有效记录 = 拒绝，**不存在"默认放行"**；
3. **证据层**（:func:`validate_evidence`）：V4.1.4-R03.1 新增。公共事件指控
   必须能**从数据库证据记录重新核出 VERIFIED** 才允许通过，不只检查
   ``status == PASS`` 这一个字符串。

记录绑定四要素（对应指令第八条）：``task_id`` + ``task_fingerprint``（内容版本）
+ ``ruleset_version``（规则版本）+ ``checked_at``（检查时间）。
任一项对不上即视为没有记录。

"""
from __future__ import annotations

import hashlib
import json
import logging
import re
from datetime import datetime
from typing import Any, Dict, List, Optional, Sequence, Tuple

from ..timeutil import get_tz, now_iso, to_iso
from . import status as st

logger = logging.getLogger("ttauto.queue.topic_review")

#: 记录状态：与 ``CheckResult.status`` 保持一致
REVIEW_PASS = "PASS"
REVIEW_FAIL = "FAIL"
REVIEW_NEEDS_REVIEW = "NEEDS_REVIEW"
REVIEW_ERROR = "ERROR"

#: 只有这个状态允许进入 SELECTED
REVIEW_ALLOWED = frozenset({REVIEW_PASS})

#: 参与指纹计算的字段（任务内容一旦变化，旧记录立即失效）
_FINGERPRINT_FIELDS = ("title", "source", "source_url", "trend_id")

#: 合法 sha256 形态
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


def _news_fingerprint_bits(news: Any) -> Dict[str, str]:
    """``news`` 块里参与指纹的字段（V4.2-B1.2 / F-04）。

    ## 为什么必须把正文哈希纳入指纹

    旧指纹只算 ``title/source/source_url/trend_id/collected_at/adapter_key``。
    一条新闻任务的正文在二次采集后被更新（同一 URL、同一标题、同一采集时间
    的情况下也完全可能），指纹一个字都不变，于是**旧 PASS 自动复用到新正文上**。
    这正是"先拿合规正文骗到 PASS，再换正文去生成"的入口。

    ## 三种取值的区别（不能压成一个）

    | ``content_sha256`` | 指纹分量 | 含义 |
    |---|---|---|
    | 缺失（空串） | ``""`` | 该任务**没有正文哈希**——旧任务或采集失败 |
    | 合法 64 位十六进制 | 原值 | 正常 |
    | 非法形态 | ``"!invalid:<12位派生>"`` | 格式异常 → 永不与任何合法哈希记录相等，强制重审 |

    第三种刻意不给"原样透传"：一个写坏的哈希如果原样进指纹，两个不同的坏值
    可能碰巧相等；派生出一个稳定但不合法的分量，既保证同值同指纹，
    又保证它**永远匹配不上**一条基于合法哈希签发的审核记录。

    ## 为什么热榜任务必须保持指纹完全不变

    ``news`` 段不存在时**一个键都不加**——不是加一个空值键。加空值键会改变
    197 条历史热榜任务的指纹，让它们已有的审核记录全部作废（当前
    ``topic_reviews`` 为 0 行，但这个结论不能靠"恰好没有数据"成立）。
    """
    if not isinstance(news, dict) or not news:
        return {}
    sha = str(news.get("content_sha256") or "").strip().lower()
    if sha and not _SHA256_RE.match(sha):
        sha = "!invalid:" + hashlib.sha256(sha.encode("utf-8")).hexdigest()[:12]
    body = str(news.get("content") or "")
    actual = hashlib.sha256(body.encode("utf-8")).hexdigest() if body else ""
    return {
        "news_content_sha256": sha,
        "news_content_sha256_actual": actual,
        "news_published_at": str(news.get("published_at") or ""),
        "news_content_status": str(news.get("content_status") or ""),
        "news_original_url": str(news.get("original_url") or ""),
        "news_source_key": str(news.get("source_key") or ""),
        # 转载/独立性标记也进指纹：它们直接决定"能不能算作独立来源"，
        # 允许事后改标等于允许把转载稿伪装成第二来源。
        "news_is_reprint": int(bool(news.get("is_reprint"))),
        "news_independent_source": int(bool(news.get("independent_source"))),
    }


def _merged_source_bits(merged: Any) -> Dict[str, str]:
    """``merged_sources`` 的身份集合（V4.2 Phase 1-S.2）。

    字段集与 ``source_registry.independent_source_count`` 的**实际消费点**
    （:473-480）逐一对齐::

        source_key | source_host | url | content_sha256 | is_reprint
                   | independent_source

    刻意不取 ``source_name``（不参与任何判据）、正文全文，以及
    ``published_at``（正文身份已由 ``content_sha256`` 覆盖；把发布时间
    加进身份集合会改变既有指纹口径，本轮不改）。

    没有 ``merged_sources``（或为空列表）时**一个键都不加**，热榜任务的
    指纹与旧算法逐字节相同。
    """
    if not isinstance(merged, (list, tuple)) or not merged:
        return {}
    rows: List[str] = []
    for entry in merged:
        if not isinstance(entry, dict):
            rows.append("!invalid")
            continue
        rows.append("|".join([
            str(entry.get("source_key") or ""),
            str(entry.get("source_host") or ""),
            str(entry.get("url") or ""),
            str(entry.get("content_sha256") or "").strip().lower(),
            "1" if entry.get("is_reprint") else "0",
            # 与 ``independent_source_count`` 的 ``is False`` 严格同一性一致
            "0" if entry.get("independent_source") is False else "1",
        ]))
    blob = json.dumps(sorted(rows), ensure_ascii=False)
    return {"merged_sources_ids": hashlib.sha256(blob.encode("utf-8")).hexdigest()}


def topic_fingerprint(task: Any) -> str:
    """任务内容指纹：标题/来源/链接/平台ID + 采集时间 + 适配器类型 (+ 正文身份)。

    这些字段任意一个变了（尤其是标题被改、链接被换、**正文被换**），旧审核结论
    就作废——否则可以先拿一条合规标题骗到 PASS，再把标题/正文换成别的内容去生成。

    V4.2-B1.2 / F-04 起纳入 ``news`` 块的正文身份（哈希/发布时间/完整性/原始链接/
    来源键）。热榜任务没有 ``news`` 段，指纹与旧版**逐字节相同**。
    """
    payload = _payload(task)
    material = {field: str(getattr(task, field, "") or "") for field in _FINGERPRINT_FIELDS}
    material["collected_at"] = str(payload.get("collected_at") or "")
    material["adapter_key"] = str(payload.get("adapter_key") or "")
    material.update(_news_fingerprint_bits(payload.get("news")))
    material.update(_merged_source_bits(payload.get("merged_sources")))
    blob = json.dumps(material, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()
class TopicReviewBlocked(Exception):
    """选题未通过安全审核（或没有可核验的审核记录），禁止进入生产。"""

    def __init__(self, task_id: str, reason: str, record: Optional[Dict[str, Any]] = None):
        self.task_id = str(task_id)
        self.reason = str(reason)
        self.record = record or {}
        super().__init__(f"选题审核未通过（{self.task_id}）：{self.reason}")


# --------------------------------------------------------------------- 基础
def current_ruleset_version() -> str:
    """当前规则库版本。取不到时返回空串 —— 空串永远不等于已存版本，即失败关闭。"""
    try:
        from content_quality.ruleset import RULESET_VERSION
        return str(RULESET_VERSION)
    except Exception:      # pragma: no cover - 规则库损坏时按"无版本"处理
        return ""


def adapter_lookup(config: Any) -> Optional[Dict[str, str]]:
    """「实例名 → 适配器类型」映射；config 缺失时返回 None。"""
    if config is None:
        return None
    try:
        from ..config import adapter_key_by_name
        return adapter_key_by_name(config)
    except Exception:      # pragma: no cover
        return None


def _payload(task: Any) -> Dict[str, Any]:
    payload = getattr(task, "payload", None)
    return payload if isinstance(payload, dict) else {}


def topic_dict(task: Any, *, config: Any = None,
               lookup: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    """任务 → ``screen_topic`` 需要的 topic 字典。

    复用 ``ttauto.pipeline.topic_from_task``（含 adapter_key 回填），不重复实现。
    """
    if lookup is None:
        lookup = adapter_lookup(config)
    from ..pipeline import topic_from_task
    return topic_from_task(task, adapter_lookup=lookup)


# --------------------------------------------------------------------- 执行
def _finding_rows(res: Any) -> List[Dict[str, str]]:
    rows: List[Dict[str, str]] = []
    for f in getattr(res, "findings", ()) or ():
        rows.append({
            "code": str(getattr(f, "code", "") or ""),
            "severity": str(getattr(f, "severity", "") or ""),
            "message": str(getattr(f, "message", "") or "")[:300],
        })
    return rows


def review_task(task: Any, *, config: Any = None,
                lookup: Optional[Dict[str, str]] = None,
                now: Any = None,
                queue: Any = None) -> Dict[str, Any]:
    """执行一次选题审核，返回**未持久化**的记录。

    ``queue`` 传入时会顺带做两件事（V4.1.3）：

    1. 从官方证据库查出与该选题相关的通报，注入 ``topic["extra"]["official_evidence"]``；
    2. 把核实结论写进 ``official_evidence`` 表，留下"为什么过/为什么不过"的依据。

    不传 ``queue`` 时退化为纯规则计算（不查库、不落库），行为与 V4.1.2 一致。
    任何异常都落成 ``status=ERROR``（失败关闭），绝不返回 PASS。
    """
    task_id = str(getattr(task, "task_id", "") or "")
    record: Dict[str, Any] = {
        "task_id": task_id,
        "status": REVIEW_ERROR,
        "passed": False,
        "findings": [],
        "finding_codes": [],
        "high_risk": False,
        "high_risk_categories": [],
        "source_status": "",
        "ruleset_version": current_ruleset_version(),
        "task_fingerprint": topic_fingerprint(task),
        "checked_at": _stamp(now),
        "adapter_key": str(_payload(task).get("adapter_key") or ""),
        "checker": "topic_gate",
        "error": "",
        "evidence_result": "",
        "evidence_event_id": "",
    }
    # ---- 时钟归一（Phase 1-S.2 / PoC 实测补丁）----
    # ``now`` 在入口层既可能是 datetime（orchestrator 用 ``now_iso()`` 之前
    # 已经转成 datetime）也可能是 ISO 字符串（``update_status(now=...)``、
    # pipeline、CLI 混用）。而 ``topic_gate.evaluate_freshness`` 只接受
    # datetime —— 不归一会在 ``now - published_at`` 处抛 TypeError，
    # 被下面 except 落成 ``status=ERROR``，表现为"重审直接报错、永远拿不到
    # 结论"（PoC 实测 poc_probe T02 的 E2 复现）。
    # 给了却解析不出来的时钟一律**失败关闭**，不回退到系统时间。
    if now is not None and not isinstance(now, datetime):
        parsed_now = _as_datetime(now)
        if parsed_now is None:
            record["error"] = (f"判定时钟无法解析（now={now!r}），"
                               "无法确认审核结论的有效期，按失败关闭处理")
            return record
        now = parsed_now
    try:
        from content_quality.hot_selector import screen_topic

        topic = topic_dict(task, config=config, lookup=lookup)
        record["adapter_key"] = str(topic.get("adapter_key") or "")

        # ---- V4.1.3：把官方证据挂上去，再做选题审核 ----
        # 顺序不能反：检查器只读注入进 topic 的证据，自己不去查库。
        if queue is not None:
            try:
                from . import evidence as evidence_store
                topic = evidence_store.attach_to_topic(queue, topic)
            except Exception:   # pragma: no cover - 证据库异常不影响主判定
                logger.exception("注入官方证据失败，按无证据处理")

        ok, res = screen_topic(topic, now=now)
        record["status"] = REVIEW_PASS if ok else str(res.status or REVIEW_FAIL)
        record["passed"] = bool(ok)
        record["findings"] = _finding_rows(res)
        record["finding_codes"] = sorted({f["code"] for f in record["findings"]})
        data = getattr(res, "data", None) or {}
        record["high_risk"] = bool(data.get("high_risk"))
        record["high_risk_categories"] = list(data.get("high_risk_categories") or [])
        record["source_status"] = str(data.get("source_status") or res.status or "")
        record["checker"] = str(getattr(res, "checker", "") or "topic_gate")

        # ---- V4.1.3：把核实结论落进 official_evidence ----
        if queue is not None:
            try:
                from . import evidence as evidence_store
                verdict = evidence_store.verify(
                    queue, str(topic.get("title") or ""),
                    task_id=task_id, content_type="topic", record=True)
                record["evidence_result"] = str(verdict.get("result") or "")
                record["evidence_event_id"] = str(verdict.get("event_id") or "")
                record["evidence_verified"] = bool(verdict.get("verified"))
            except Exception:   # pragma: no cover
                logger.exception("记录官方证据结论失败")
    except Exception as exc:      # noqa: BLE001 - 任何异常都不得放行
        record["status"] = REVIEW_ERROR
        record["passed"] = False
        record["error"] = f"{type(exc).__name__}: {exc}"
    return record


# --------------------------------------------------------------------- 持久化
def save(queue: Any, record: Dict[str, Any]) -> Dict[str, Any]:
    """把记录写入 ``topic_reviews``（同一 task_id 覆盖为最新一次）。"""
    queue.save_topic_review(record)
    return record


def get(queue: Any, task_id: str) -> Optional[Dict[str, Any]]:
    return queue.get_topic_review(task_id)


def _applicable(record: Optional[Dict[str, Any]], task: Any,
                *, now: Any = None) -> bool:
    """记录是否"仍然对应这条任务的当前内容、当前规则库与当前时间窗口"。

    必须与 :func:`validate` 用同一套时间口径：否则 ``ensure`` 会在
    "validate 因过期判否"之后从这条分支把旧记录原样返回。
    """
    if not record:
        return False
    # PASS 记录**不走**本分支：PASS 是否仍可复用由 pass_is_current 判定
    # （含内容时效复算）。否则 A7（记录 2 天、原文 8 天）这类
    # "记录年龄合格但内容已过期"的旧 PASS 会从这里被原样返回 ——
    # 实测（poc_probe T01-E2）证明不加这一条时 ensure 仍返回 status=PASS。
    # 非 PASS 结论（NEEDS_REVIEW / FAIL / ERROR）继续复用：负结论不会因
    # 时间推移变得安全，重跑规则只会重复计算。
    if str(record.get("status") or "").upper() in REVIEW_ALLOWED:
        return False
    expected_version = current_ruleset_version()
    if not expected_version:
        return False
    if str(record.get("ruleset_version") or "") != expected_version:
        return False
    if str(record.get("task_id") or "") != str(getattr(task, "task_id", "") or ""):
        return False
    if _record_age_error(record, now=now):
        return False
    return str(record.get("task_fingerprint") or "") == topic_fingerprint(task)


def validate(record: Optional[Dict[str, Any]], task: Any, *,
             now: Any = None) -> Tuple[bool, str]:
    """记录是否可作为"进入生产"的依据。**只有 PASS 且四要素全对才算。**"""
    if not record:
        return False, "没有选题审核记录（历史任务不因缺记录而默认为通过）"

    status = str(record.get("status") or "").upper()
    if status not in REVIEW_ALLOWED:
        codes = record.get("finding_codes") or []
        detail = f"判定 {status}"
        if codes:
            detail += f"，拦截项 {'/'.join(str(c) for c in codes[:5])}"
        if record.get("error"):
            detail += f"，错误 {record['error']}"
        return False, detail

    expected_version = current_ruleset_version()
    stored_version = str(record.get("ruleset_version") or "")
    if not expected_version or stored_version != expected_version:
        return False, (f"规则库版本不一致（记录 {stored_version or '空'} / "
                       f"当前 {expected_version or '空'}），需重新审核")

    stored_fp = str(record.get("task_fingerprint") or "")
    actual_fp = topic_fingerprint(task)
    if stored_fp != actual_fp:
        return False, "任务内容已变化（标题/链接/采集时间/来源），旧审核记录作废"

    # ---- ⑤ 记录必须绑定到**这一条**任务 ----
    record_task_id = str(record.get("task_id") or "")
    current_task_id = str(getattr(task, "task_id", "") or "")
    if not current_task_id:
        return False, "任务缺少 task_id，无法把审核记录绑定到具体任务"
    if record_task_id != current_task_id:
        return False, (f"审核记录属于另一条任务（记录 {record_task_id or '空'} / "
                       f"当前 {current_task_id}），不得复用")

    # ---- ⑥ 结论必须在复用窗口内 ----
    age_error = _record_age_error(record, now=now)
    if age_error:
        return False, age_error

    return True, "PASS"


#: 证据复核原因之间的分隔符。唯一权威定义 —— 测试按它切分核对完整性。
EVIDENCE_REASON_SEP = "；"


def join_evidence_reasons(reasons: Any) -> str:
    """把 ``evidence.verify`` 给出的原因拼成**完整**文本（V4.2-A.4.2 / P2-1）。

    ## 为什么这里不能截断

    这段文本的终点是放行闸门的 ``evidence_chain_valid.detail``，属于**内部审核
    证据**，不是界面摘要：它既要解释"这条内容为什么被拦"，也是事后追溯
    "当时到底是证据链的哪一层断了"的唯一线索。旧实现写的是

    ```python
    "；".join(verdict.get("reasons") or [])[:160]
    ```

    按**字符**截到 160 —— 超长时最后一条原因会被切掉半句，而且**没有任何省略
    标记**。读的人无法区分"原因只有这些"和"原因被砍过"，排障时会把半句话当成
    完整结论。这与 V4.2-A.4 / N-2 修掉的 ``result.reasons[:5]`` 是同一类问题，
    只是发生在证据层，位置更靠近"发布拒绝原因"。

    ## 本函数给出的保证

    * **不截断**：不设任何长度上限（存储层是 SQLite ``TEXT`` + JSON，无限长）；
    * **不合并**：每条原因原样保留，顺序与 ``verdict["reasons"]`` 完全一致；
    * **不改写**：不做大小写、标点、空白归一化，逐字返回；
    * 只丢弃 ``str(item).strip()`` 为空的**零信息项**（空字符串保留下来只会产生
      ``"；；"`` 这样的空段落），任何非空原因一律保留。

    界面若需要短版本，由展示层自己调
    :func:`content_quality.release_gate.format_reasons` 并显式标注省略条数；
    不要在这里砍。
    """
    if reasons is None:
        return ""
    if isinstance(reasons, str):
        # 上游异常分支可能直接给字符串；它本身就是要表达的全部原因
        return reasons if reasons.strip() else ""
    out: List[str] = []
    for item in reasons:            # 保持原始顺序：不排序、不去重
        text = str(item)
        if text.strip():
            out.append(text)
    return EVIDENCE_REASON_SEP.join(out)


def format_rejected_reasons(rejected: Any) -> List[str]:
    """把 ``evidence.verify`` 的 ``rejected`` 转成**保留真实原因**的条目列表。

    ## 为什么需要它（V4.2-A.4.4 / R-08.2 修复3）

    ``evidence._sanitize_notices()`` 会在核对之前把不合格的候选**移出候选集**。
    于是一条"摘录被改写、指纹对不上"的通报，到 ``verify_candidate`` 眼里就是
    "候选为空"，结论退化成 ``NO_EVIDENCE``。

    真实原因并没有丢 —— 它一直躺在 ``payload["rejected"]`` 里 —— 但闸门只读
    ``verdict["reasons"]``，所以运维看到的是

        「证据库中没有与该实体匹配的官方通报」

    而事实上是「通报被篡改」。这两件事的处置方式完全相反：前者要补采集，
    后者要查谁动了库。归因错误会把排查引到反方向。

    ## 保证

    * **原文保留**：``reason`` 一个字都不改写，只加"分类标签"与"来源标识"前缀/后缀；
    * **可区分**：标签来自 :data:`ttauto.queue.evidence.REJECT_LABELS`，
      指纹不符 / 封签失效 / 来源无效 / 记录缺失 各自不同；
    * **带来源标识**：有 ``event_id`` / ``url`` 就附在后面，便于回查是哪条通报；
    * **只做归因**：返回值只会被拼进**拒绝原因**，绝不参与通过判定 ——
      ```rejected``` 里的项永远不是证据，也永远不会把结论从拒绝变成通过。
    """
    from . import evidence as evidence_store

    out: List[str] = []
    for entry in rejected or ():
        if not isinstance(entry, dict):
            out.append(f"候选通报被拒：{entry}")
            continue
        reason = str(entry.get("reason") or "").strip()
        if not reason:
            # 零信息项不产生空段落（与 join_evidence_reasons 同一口径）
            continue
        code = str(entry.get("code") or "") or evidence_store.classify_reject_reason(reason)
        label = evidence_store.REJECT_LABELS.get(code, "记录不可信")
        where: List[str] = []
        if entry.get("event_id"):
            where.append(f"event_id={entry['event_id']}")
        if entry.get("url"):
            where.append(f"url={entry['url']}")
        suffix = f"[{' '.join(where)}]" if where else ""
        out.append(f"候选通报被拒〔{label}〕：{reason}{suffix}")
    return out


def validate_evidence(queue: Any, record: Optional[Dict[str, Any]],
                      task: Any) -> Tuple[bool, str]:
    """公共事件指控的**证据闸门**（V4.1.4-R03.1 / 修复点 C）。

    ## 为什么 ``validate()`` 不够

    ``validate()`` 只回答"这条任务的审核结论是不是 PASS、四要素对不对"。
    R03 用它跑真实通报时暴露了一个更根本的问题：**PASS 本身没有被追问依据**。
    ``review_task()`` 写了 ``evidence_verified`` 字段，但全仓没有任何一处读它 ——
    于是 ``status=PASS`` 且 ``evidence_verified=False`` 这种自相矛盾的记录可以
    一路走到 SELECTED，甚至走到发布。

    本函数补的就是这一半：**PASS 到底凭什么**。七项判据全部从可信数据库证据
    记录重新推导，**不信任记录里的任何单个布尔字段**：

    1. ``status`` 必须已是 PASS（由 :func:`validate` 负责，本函数不再重复）；
    2. 属于需要证据核验的公共事件 → ``evidence_verified`` 必须为 ``True``；
    3. ``evidence_event_id`` 必须非空，且能指回一条**仍在库里**的官方通报；
    4. 那条通报必须通过结构校验，内容指纹与记录一致（未被改写）；
    5. 用当前内容重新跑一遍核实（``evidence.verify``），结论必须是 ``VERIFIED``，
       且指向的通报与记录一致；
    6. 落库的证据关联记录必须存在、指向同一通报、最新结论仍是 ``VERIFIED``
       （被更正/失效即拒绝）；
    7. 证据关联记录里的原文摘录必须与通报当前的一致（通报被替换即拒绝）。

    ## V4.2-A：再加两条（R-08 的直接修复）

    8. **长期封签**：证据行 ``detail["notice_attestation"]`` 必须存在，且用当前
       通报内容验签通过。它记录的是"**核实当时**那条通报长什么样"，所以即使
       有人把 ``official_notices.excerpt`` 与 ``official_evidence.evidence_excerpt``
       **同时**改掉并重算指纹，封签也对不上。封签无有效期（持久密钥），跨进程、
       重启后仍可验证 —— 这是 R-02 必须先修的原因。
    9. **两侧摘录必须非空且逐字一致**：旧实现只要证据行摘录为空就**跳过**比对，
       等于留了个"改完通报再把证据摘录抹掉"的后门。

    指纹本身也升到 ``n2``（覆盖正文摘录），旧版 ``n1`` 指纹一律拒绝，
    不自动获得新验证资格。

    **普通非公共事件内容不受影响**：第 0 步就早退，不要求任何官方通报。
    否则等于要求所有新闻都必须有部委通报，那是误杀，不是安全。
    """
    title = str(getattr(task, "title", "") or "")
    task_id = str(getattr(task, "task_id", "") or "")

    # ---- 第 0 步：这段内容到底要不要证据 ----
    try:
        from content_quality import public_event_checker as pec
        assess = pec.assess_public_event(title)
    except Exception as exc:            # noqa: BLE001 - 判不了就按需要证据处理
        return False, f"公共事件识别不可用（{type(exc).__name__}），按失败关闭处理"

    if not assess.requires_evidence:
        return True, "非公共事件指控，不要求官方证据核验"

    if record is None:
        return False, "缺少选题审核记录，无法确认证据"
    if queue is None:
        return False, "无法访问证据库，不能确认证据仍然有效"

    # ---- 第 2 步：记录必须声称"已核实"，且指得出具体通报 ----
    if record.get("evidence_verified") is not True:
        return False, ("公共事件指控必须有已核实证据，"
                       f"当前 evidence_verified={record.get('evidence_verified')!r}")
    claimed_event = str(record.get("evidence_event_id") or "")
    if not claimed_event:
        return False, "公共事件指控缺少 evidence_event_id，无法指回具体官方通报"
    if str(record.get("evidence_result") or "").upper() != "VERIFIED":
        return False, f"证据核实结论不是 VERIFIED（{record.get('evidence_result')!r}）"

    # ---- 第 5 步：从数据库重新核实（不信任已存结论）----
    try:
        from content_quality import evidence_linkage as el
        from content_quality import official_trust as trust
        from . import evidence as evidence_store
        verdict = evidence_store.verify(queue, title, task_id=task_id,
                                        content_type="topic", record=False)
    except Exception as exc:            # noqa: BLE001
        return False, f"证据复核异常（{type(exc).__name__}），按失败关闭处理"

    if not verdict.get("verified"):
        # V4.2-A.4.2 / P2-1：原因**全量**返回。
        #
        # 旧写法 ``"；".join(verdict.get("reasons") or [])[:160]`` 会按字符砍到
        # 160，而这段文本的去处是闸门 ``evidence_chain_valid.detail`` ——
        # 那是内部审核证据，不是给人扫一眼的摘要。截断后既看不出"是不是还有
        # 别的原因"，也看不出最后一条被砍了半句，等于把排障线索丢掉。
        #
        # V4.2-A.4.4 / R-08.2 / 修复3：再把 ``rejected`` 里的**真实原因**接上。
        # 候选被 ``_sanitize_notices`` 剔除后，``reasons`` 只剩一句笼统的
        # ``NO_EVIDENCE``；真实原因（指纹不符 / 封签失效 / 来源无效…）一直存在
        # ``rejected`` 里却没被读。这里按"先结论、后候选"的顺序**并入同一个
        # 原因列表**，保持 ``证据复核未通过：<result>（r1；r2；…）`` 的外层结构
        # 与 ``EVIDENCE_REASON_SEP`` 切分口径不变。
        #
        # **判定一行未动**：仍然 ``return False``。``rejected`` 只是解释，不是证据。
        reasons_list = list(verdict.get("reasons") or [])
        reasons_list.extend(format_rejected_reasons(verdict.get("rejected")))
        reasons = join_evidence_reasons(reasons_list)
        return False, (f"证据复核未通过：{verdict.get('result') or '未知结论'}"
                       + (f"（{reasons}）" if reasons else ""))

    actual_event = str(verdict.get("event_id") or "")
    if actual_event != claimed_event:
        return False, (f"证据复核指向的通报（{actual_event or '空'}）与审核记录"
                       f"（{claimed_event}）不一致")

    # ---- 第 3/4 步：通报仍在库里、结构合法、内容未被改写 ----
    notice = queue.get_official_notice(actual_event)
    if notice is None:
        return False, f"证据库中已不存在该官方通报：{actual_event}"
    ok, reason = trust.validate_notice(notice)
    if not ok:
        return False, f"官方通报记录校验失败：{reason}"

    # V4.2-A / R-08：指纹必须覆盖正文摘录，且必须是当前版本。
    # ``validate_notice`` 已经拦了旧版本，这里再显式写一次是为了让拒绝原因
    # 落到"指纹代际"这一层，运维看到就知道要跑迁移，而不是去查"谁改了标题"。
    stored_fp = str(notice.get("fingerprint") or "")
    version = el.fingerprint_version(stored_fp)
    if version != el.FINGERPRINT_VERSION:
        return False, (f"官方通报指纹版本为 {version or '未知'}，"
                       f"当前要求 {el.FINGERPRINT_VERSION}（旧指纹不覆盖正文摘录）")
    if stored_fp != el.notice_fingerprint(notice):
        return False, "官方通报内容指纹与记录不一致（疑似被篡改）"

    # ---- 第 6/7 步：落库的证据关联记录 ----
    fp = el.content_fingerprint(title)
    rows = [r for r in queue.list_official_evidence(task_id=task_id, limit=200)
            if str(r.get("content_type") or "") == "topic"
            and str(r.get("content_fingerprint") or "") == fp]
    if not rows:
        return False, "证据库中没有与该内容指纹对应的核实记录"
    same_event = [r for r in rows if str(r.get("event_id") or "") == actual_event]
    if not same_event:
        return False, "证据关联记录未指向当前官方通报"

    # V4.2-A：指纹迁移会把旧结论标成 ``FINGERPRINT_STALE``（撤销）。
    # 撤销是"直到重新核实为止"的状态，不能靠"谁的时间戳大"含糊过去：
    # 只有**晚于撤销时刻**的新 VERIFIED 才能恢复资格。
    revoked = [r for r in same_event
               if str(r.get("verification_result") or "") == evidence_store.RESULT_FINGERPRINT_STALE]
    if revoked:
        newest_revoke = _newest_time(revoked)
        recovered = [r for r in same_event
                     if str(r.get("verification_result") or "") == "VERIFIED"
                     and _time_gt(r.get("checked_at"), newest_revoke)]
        if not recovered:
            return False, ("该证据已被指纹迁移标记为作废（FINGERPRINT_STALE），"
                           "须按新指纹重新核实后才能放行")

    live = [r for r in same_event
            if str(r.get("verification_result") or "") != evidence_store.RESULT_FINGERPRINT_STALE]
    latest = max(live, key=lambda r: str(r.get("checked_at") or ""))
    if str(latest.get("verification_result") or "") != "VERIFIED":
        return False, (f"该证据的最新结论为 {latest.get('verification_result')!r}，"
                       "存在被更正、失效或待重新核实的记录")
    ev_id = str(latest.get("evidence_id") or "")
    if not (ev_id.startswith("oe-") and len(ev_id) == 23):
        return False, f"证据关联记录 ID 非法：{ev_id!r}"

    # ---- 第 8 步（V4.2-A / R-08）：核实当时那条通报的长期封签 ----
    #
    # 这一步是"两侧摘录同时被改"的唯一可靠拦法：
    #
    # * 只改 ``official_notices.excerpt`` → 指纹（第 4 步）先炸；
    # * 改 excerpt 并重算指纹 → ``official_evidence.evidence_excerpt`` 与之不一致
    #   （第 9 步）；若两边一起改 → 第 9 步失效，靠本步的**核实当时**封签快照；
    # * 两边一起改并伪造 detail → 伪造不出 HMAC（密钥由 OS 托管）。
    #
    # 封签无有效期，所以隔天、换进程、重启之后仍然验得出同一个结论。
    detail = latest.get("detail") or {}
    if not isinstance(detail, dict):
        return False, "证据关联记录的 detail 结构非法"
    attestation = str(detail.get("notice_attestation") or "")
    if not attestation:
        return False, ("证据关联记录缺少长期封签（notice_attestation），"
                       "无法证明通报自核实以来未被改写；须重新核实")
    attested = dict(notice)
    attested[trust.SEAL_KEY] = attestation
    ok, reason = trust.verify_attestation(attested)
    if not ok:
        return False, f"通报在核实之后被改写（长期封签校验失败：{reason}）"
    snapshot_fp = str(detail.get("notice_fingerprint") or "")
    if snapshot_fp and snapshot_fp != stored_fp:
        return False, ("通报指纹与核实当时的快照不一致"
                       f"（快照 {snapshot_fp[:16]}… / 当前 {stored_fp[:16]}…）")

    # ---- 第 9 步：两侧摘录必须一致，且都必须存在 ----
    #
    # 旧实现 ``if row_excerpt and notice_excerpt and ...`` —— 只要把证据行里的
    # 摘录清空，比对就被**整段跳过**，等于给出一个"改完通报再把证据摘录抹掉"
    # 的后门。现在两侧都必须非空且逐字一致。
    #
    # ## V4.2-A.4.4 / R-08.2 修复1：去掉 ``[:200]``
    #
    # 旧实现在比较**之前**各切 200 字符，于是第 201 字符起的任何差异都看不见。
    # R-08.1 实测（场景 C/D/E/I）：改动落在 200 之后时本步一律不报警；对
    # "改通报"一侧还有 L1 指纹兜底，但对"只改证据行副本"一侧则是**唯一**防线，
    # 于是它形同虚设。现在两侧都是完整摘录直接全等比较 ——
    # 判据的数量、顺序、通过条件一概未变，只是不再自废一半视野。
    #
    # ## 修复4：副本自证哈希（在比较之前先验）
    #
    # 第 9 步本身既能发现"副本被改"（副本≠通报），也能发现"通报被改"（通报≠副本）。
    # 加哈希的目的不是替代它，而是给**它到不了的地方**补一道：
    #   * 非 ``latest`` 的证据行（``NOT_SELECTED``、历史行）本步根本不看；
    #   * 通报已被删除时本步跑不起来。
    # 这些行只有"自己和自己比"才发现得了改动，那正是哈希的职责。
    #
    # 哈希字段缺失（旧记录）时**不自动补写、不自动认定可信**：只记一条警告，
    # 继续走后面的既有判据 —— 安全策略与升级前完全一致，不会因为"没哈希"就放行，
    # 也不会因为"没哈希"就拒绝（那会把所有历史记录一次性打成不可用）。
    row_excerpt = str(latest.get("evidence_excerpt") or "")
    notice_excerpt = el.notice_excerpt(notice)

    recorded_hash = detail.get(el.EXCERPT_HASH_KEY)
    if recorded_hash is not None:
        recorded_hash = str(recorded_hash)
        if not el.is_excerpt_hash(recorded_hash):
            return False, ("证据关联记录的正文摘录哈希格式非法"
                           f"（{recorded_hash[:16]!r}…，记录被改写）")
        if recorded_hash != el.evidence_excerpt_sha256(row_excerpt):
            return False, ("证据关联记录的正文摘录被改写"
                           "（摘录哈希与写入时不一致）")
    else:
        logger.warning(
            "证据行 %s 缺少摘录哈希（旧记录），按既有判据继续核对：event_id=%s",
            str(latest.get("evidence_id") or ""), str(latest.get("event_id") or ""))

    if not row_excerpt or not notice_excerpt:
        return False, "证据关联记录或官方通报缺少正文摘录，无法核对一致性"
    if row_excerpt != notice_excerpt:
        return False, "官方通报正文与证据关联记录不一致（通报被改写或替换）"

    return True, "证据链完整且复核通过"


def _parse_ts(value: Any) -> Optional[datetime]:
    """宽松解析 ISO 时间戳；解析不了返回 ``None``（由调用方按"不确定"处理）。"""
    text = str(value or "").strip()
    if not text:
        return None
    try:
        from ttauto.timeutil import parse_iso
        return parse_iso(text)
    except Exception:                       # noqa: BLE001 - 脏数据不得让闸门崩
        return None


def _newest_time(rows: Sequence[Dict[str, Any]]) -> Optional[datetime]:
    stamps = [t for t in (_parse_ts(r.get("checked_at")) for r in rows) if t]
    return max(stamps) if stamps else None


def _time_gt(value: Any, other: Optional[datetime]) -> bool:
    """``value`` 是否严格晚于 ``other``；``other`` 为空时视为"无从比较 → 不算更晚"。"""
    if other is None:
        return False
    stamp = _parse_ts(value)
    return stamp is not None and stamp > other


# ------------------------------------------------- 复用窗口（Phase 1-S.2）
#: 时钟容差：记录时间比"现在"还晚超过这个分钟数，视为时钟异常/记录被伪造。
_CLOCK_TOLERANCE_MINUTES = 30


def _as_datetime(value: Any) -> Optional[datetime]:
    """``datetime`` / ISO 字符串 → aware datetime；拿不到返回 ``None``。"""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=get_tz())
    return _parse_ts(value)


def _review_clock(now: Any = None) -> Optional[datetime]:
    """本次判定的参照时钟。

    显式注入优先；未注入退回系统时间；**注入值解析不了时返回 ``None``** ——
    由调用方按"无法判定"失败关闭，绝不静默退回系统时间。
    """
    if now is None or now == "":
        return datetime.now(get_tz())
    return _as_datetime(now)


def _reuse_window_days() -> int:
    """审核结论可被复用的最长天数（复用 ``collection_max_age_days``）。"""
    try:
        from content_quality.config import ReviewConfig
        return int(getattr(ReviewConfig(), "collection_max_age_days", 7) or 7)
    except Exception:                       # pragma: no cover - 配置坏了按最严
        return 7


def _record_age_error(record: Dict[str, Any], *, now: Any = None) -> str:
    """记录时间是否允许复用。允许 → ``""``；不允许 → 原因（失败关闭）。"""
    raw = str(record.get("checked_at") or "").strip()
    if not raw:
        return ("审核记录缺少检查时间（checked_at），无法判定结论是否仍然有效，"
                "按失败关闭处理")
    stamp = _as_datetime(raw)
    if stamp is None:
        return (f"审核记录的检查时间无法解析（{raw[:40]!r}），"
                "无法判定结论是否仍然有效，按失败关闭处理")
    clock = _review_clock(now)
    if clock is None:
        return "本次判定的参照时钟不可用，无法判定审核记录是否过期，按失败关闭处理"
    age_days = (clock - stamp).total_seconds() / 86400.0
    if age_days < -(_CLOCK_TOLERANCE_MINUTES / 1440.0):
        return (f"审核记录的检查时间晚于当前时间 {-age_days:.1f} 天，"
                "时钟异常或记录被伪造，按失败关闭处理")
    window = _reuse_window_days()
    if age_days > window:
        return (f"审核结论已过去 {age_days:.1f} 天，超过 {window} 天复用窗口，"
                "旧结论不得继续复用，必须重新核验")
    return ""


def topic_still_fresh(task: Any, *, now: Any = None) -> bool:
    """PASS 所依据的**时效结论**在当前时钟下是否仍然成立。

    复用 ``content_quality.topic_gate.evaluate_freshness``（Phase 1-R 的
    唯一时效实现），不在这里写第二条时间规则。判定器异常、时钟不可用
    一律返回 ``False``（不能证明仍然有效 = 不得复用）。
    """
    try:
        from content_quality import topic_gate as tg
        clock = _review_clock(now)
        if clock is None:
            return False
        topic = topic_dict(task)
        verdict = tg.evaluate_freshness(topic, now=clock)
        return not verdict.blocked
    except Exception:                       # noqa: BLE001 - 判不了就不复用
        logger.exception("复用前的时效复算失败，按不可复用处理")
        return False


def _stamp(now: Any = None) -> str:
    """把判定时钟写成 ``checked_at``：注入了什么时钟，就记什么时间。"""
    if now is None or now == "":
        return now_iso()
    dt = _as_datetime(now)
    return to_iso(dt) if dt is not None else now_iso()


def pass_is_current(record: Optional[Dict[str, Any]], task: Any,
                    *, now: Any = None) -> Tuple[bool, str]:
    """这条审核记录在**当前时钟**下是否仍可作为生产依据。

    三条件一次判完（条件 1+2 由 :func:`validate`、条件 3 由
    :func:`topic_still_fresh`）。**纯函数**：不查库、不落库、无副作用 ——
    所以 ``ReleaseGate``（已自行 ``get``）与 ``ensure``（已自行 ``get``）
    都可以直接复用，不会重复读库。

    与 :func:`require_pass` 的差别：本函数**不做** ``validate_evidence``
    （官方证据链复核）。证据链是独立判据：在 ``require_pass`` 里串联，
    在 ``ReleaseGate`` 里是单独的 ``evidence_chain_valid`` 项。
    """
    ok, why = validate(record, task, now=now)
    if not ok:
        return False, why
    if not topic_still_fresh(task, now=now):
        return False, ("审核记录本身仍有效，但其依据的内容时效已不成立"
                       "（原文/采集已超出时效窗口），旧结论不得继续使用，必须重新审核")
    return True, "PASS"


def require_pass(queue: Any, task: Any, *, now: Any = None) -> Dict[str, Any]:
    """没有有效 PASS 记录、或公共事件指控没有可复核证据 → 抛异常。

    ## V4.1.4-R03.1：这道闸门不再只看一个 ``PASS`` 字符串

    旧实现只有一句 ``validate(record, task)``，它检查的是
    「status 是不是 PASS + 规则库版本 + 任务指纹」。
    于是 ``status=PASS`` 但 ``evidence_verified=False``（零证据通过）的记录
    照样放行 —— R03 已用真实数据复现。

    现在多一道 :func:`validate_evidence`：公共事件指控必须能**从数据库里**
    重新核出 ``VERIFIED``，否则一律拒绝。普通内容仍然只看四要素，不受影响。
    """
    task_id = str(getattr(task, "task_id", "") or "")
    record = get(queue, task_id)
    ok, reason = pass_is_current(record, task, now=now)
    if not ok:
        raise TopicReviewBlocked(task_id, reason, record)

    ok, reason = validate_evidence(queue, record, task)
    if not ok:
        raise TopicReviewBlocked(task_id, reason, record)
    return record or {}


def ensure(queue: Any, task: Any, *, config: Any = None,
           lookup: Optional[Dict[str, str]] = None,
           now: Any = None, refresh: bool = False) -> Dict[str, Any]:
    """保证有一条与当前任务匹配的记录。

    - 已有有效 PASS 记录且不要求刷新 → 直接复用（不重复跑规则）；
    - 记录无效 / 缺失 / 内容变了 / 规则版本变了 → 重新审核并覆盖写入。

    返回写入后的记录。**不做放行判断**，放行由 :func:`validate` 决定。
    """
    if not refresh:
        existing = get(queue, str(getattr(task, "task_id", "") or ""))
        ok, _ = pass_is_current(existing, task, now=now)
        if ok:
            return existing  # type: ignore[return-value]
        # 记录存在、内容未变、规则版本未变、时间仍可复用 → 结论依然成立
        # （包括"不通过"），直接复用，不重复跑规则。
        # **必须是 elif**：写成 if 会让"过期判否"的记录从这里被原样返回。
        elif _applicable(existing, task, now=now):
            return existing  # type: ignore[return-value]
    record = review_task(task, config=config, lookup=lookup, now=now, queue=queue)
    return save(queue, record)


def ensure_pass(queue: Any, task: Any, *, config: Any = None,
                lookup: Optional[Dict[str, str]] = None,
                now: Any = None) -> Dict[str, Any]:
    """审核（必要时）并断言通过；未通过抛 :class:`TopicReviewBlocked`。

    V4.1.4-R03.1：``ensure`` 之后**必须再过一次** :func:`require_pass`，
    而不是只跑 :func:`validate`。否则"审核记录是 PASS"就等于"可以生产"，
    证据闸门在这一条路径上被跳过 —— 而这是 ``pipeline.run_for_task``
    与 ``DailyRunner`` 走的正是这条路径。
    """
    ensure(queue, task, config=config, lookup=lookup, now=now)
    record = require_pass(queue, task, now=now)
    # D-068 第 1 项：同事件去重，只在入队前（COLLECTED/SELECTED）判定，任何模型调用之前。
    if str(getattr(task, "status", "") or "") in (st.COLLECTED, st.SELECTED):
        _assert_not_duplicate_event(queue, task, record, now=now)
    return record


def _assert_not_duplicate_event(queue: Any, task: Any, record: Dict[str, Any], *,
                                now: Any = None) -> None:
    """D-068：与当天已入选/已入队、跨天已发布的任务同一事件 → 跳过（不入队）；比对集合读不到 → 失败关闭。"""
    from . import event_dedup
    task_id = str(getattr(task, "task_id", "") or "")
    try:
        hit = event_dedup.check(queue, task, now=now)
    except event_dedup.DedupUnavailable as exc:
        logger.warning("同事件去重比对集合读取失败，失败关闭：%s %s", task_id[:8], exc)
        raise TopicReviewBlocked(task_id, f"{event_dedup.CODE_UNAVAILABLE}：{exc}", {
            **dict(record or {}), "status": "FAIL",
            "finding_codes": [event_dedup.CODE_UNAVAILABLE],
            "event_dedup": {"error": str(exc), "rule_version": event_dedup.RULE_VERSION},
        }) from exc
    if hit is None:
        return
    reason = event_dedup.reason_text(hit)
    logger.warning("同事件去重跳过：%s %s", task_id[:8], reason)
    raise TopicReviewBlocked(task_id, reason, {
        **dict(record or {}), "status": "FAIL",
        "finding_codes": [event_dedup.CODE_DUPLICATE],
        "event_dedup": hit,
    })


# --------------------------------------------------------------------- 守卫
def assert_enter_selected(queue: Any, task: Any, *,
                          now: Any = None) -> Dict[str, Any]:
    """``COLLECTED → SELECTED`` 的唯一守卫，供 ``TaskQueue.update_status`` 调用。"""
    return require_pass(queue, task, now=now)


def summary_line(record: Dict[str, Any]) -> str:
    """一行摘要，供 CLI / 报告使用。"""
    status = str(record.get("status") or "")
    codes = record.get("finding_codes") or []
    text = status
    if codes:
        text += "｜" + "/".join(str(c) for c in codes[:6])
    if record.get("error"):
        text += f"｜{record['error'][:80]}"
    return text


def status_is_production_ready(record: Optional[Dict[str, Any]], task: Any,
                               *, now: Any = None) -> bool:
    """这条记录现在能否作为生产依据。**必须与其余入口同一口径。**

    本函数名就是"能上生产吗"，所以它必须覆盖**全部三个条件**，而不是只跑
    :func:`validate`（条件 1+2）就返回 —— 否则"记录年龄合格、但原文已过时效
    窗口"（A7）会在这里被判成可生产，与 ``require_pass`` / ``ReleaseGate``
    的结论相反。PoC 实测（``poc_probe`` T01/T09/T10/T11 的 E10 列）复现了
    这个分叉：其余直读入口全部阻断，只有这里返回 ``True``。

    回归面：本函数在补丁前**没有任何生产调用者**，测试里也零引用，
    因此把判定收紧到 :func:`pass_is_current` 不改变任何既有行为。
    """
    return pass_is_current(record, task, now=now)[0]


__all__ = [
    "TopicReviewBlocked",
    "REVIEW_PASS", "REVIEW_FAIL", "REVIEW_NEEDS_REVIEW", "REVIEW_ERROR",
    "REVIEW_ALLOWED",
    "EVIDENCE_REASON_SEP", "join_evidence_reasons", "format_rejected_reasons",
    "current_ruleset_version", "topic_fingerprint", "topic_dict", "adapter_lookup",
    "review_task", "save", "get", "validate", "validate_evidence",
    "require_pass", "ensure",
    "ensure_pass", "assert_enter_selected", "summary_line", "status_is_production_ready",
    "pass_is_current", "topic_still_fresh",
]
