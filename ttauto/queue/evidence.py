"""官方证据 ↔ 内容关联（V4.1.3）。

本模块是「证据库」「审核闸门」「内容检查器」之间的**唯一桥梁**：

```
官方通报采集  ──ingest──▶  official_notices  ─┐
                                              ├─lookup──▶ verify_candidate ──▶ official_evidence
候选热点/正文 ─────────────────────────────────┘
```

一条内容要过公共事件核实关卡，必须能在 ``official_evidence`` 里找到
``verification_result = VERIFIED`` 且 ``content_fingerprint`` 与当前内容一致的记录。
**没有记录 = 不通过**（指令三）。

设计约束：

* 本模块可以读库，但**判断逻辑一律委托给** :mod:`content_quality.evidence_linkage`，
  保证"谁来判断"只有一处，不会出现库里一套、检查器里另一套。
* 任何异常都返回"未核实"的结论，不往上抛——审核链路的其它检查器还要继续跑，
  不能因为证据库坏了就整条审核崩掉；但**结论必须是失败关闭**。
"""
from __future__ import annotations

import hashlib
import logging
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from ..timeutil import now_iso, now_iso_us

logger = logging.getLogger("ttauto.queue.evidence")

#: 注入到 topic / ctx.extra 里的键名（检查器只认这个键）
EVIDENCE_KEY = "official_evidence"

#: 被可信入口拒绝的候选记录（V4.1.4 / P0-2）。不参与判定，只用于审计。
EVIDENCE_REJECTED_KEY = "official_evidence_rejected"


# ------------------------------------------------ 拒绝原因归类（V4.2-A.4.4 / R-08.2）
#
# 为什么需要归类：``_sanitize_notices`` 把指纹不符的通报**移出候选**之后，
# ``verify_candidate`` 只能看到"候选为空"，于是结论退化成 ``NO_EVIDENCE``。
# 真实原因（"记录被篡改"）虽然保留在 ``payload["rejected"]``，但闸门只读
# ``verdict["reasons"]`` —— 运维看到的是"查不到通报"，而不是"通报被人改过"。
# 这两件事的处置方式完全不同（前者去补采集，后者去查谁动了库）。
#
# 归类只用于**归因展示**，绝不参与任何通过/拒绝判定：``rejected`` 里的项
# 永远不会被当成证据，也永远不会把闸门从拒绝变成通过。
REJECT_FINGERPRINT_MISMATCH = "FINGERPRINT_MISMATCH"
REJECT_FINGERPRINT_VERSION = "FINGERPRINT_VERSION_STALE"
REJECT_FINGERPRINT_MISSING = "FINGERPRINT_MISSING"
REJECT_SEAL_INVALID = "SEAL_INVALID"
REJECT_RECORD_MISSING = "RECORD_MISSING"
REJECT_IDENTITY_MISMATCH = "IDENTITY_MISMATCH"
REJECT_SOURCE_INVALID = "SOURCE_INVALID"
REJECT_OTHER = "RECORD_INVALID"

#: 归类码 → 中文短标签（写进闸门 detail，必须一眼看懂）
REJECT_LABELS: Dict[str, str] = {
    REJECT_FINGERPRINT_MISMATCH: "内容指纹不符（疑似篡改）",
    REJECT_FINGERPRINT_VERSION: "指纹版本过期（不覆盖摘录）",
    REJECT_FINGERPRINT_MISSING: "缺少内容指纹",
    REJECT_SEAL_INVALID: "封签失效",
    REJECT_RECORD_MISSING: "证据库无此记录",
    REJECT_IDENTITY_MISMATCH: "标识与链接不自洽",
    REJECT_SOURCE_INVALID: "来源无效",
    REJECT_OTHER: "记录不可信",
}

#: 归类规则：``(关键字元组, 归类码)``，**按顺序匹配，先命中者胜**。
#:
#: 顺序不是随便排的：
#: * "event_id 与 adapter_key/链接不自洽" 同时含 ``event_id`` 与 ``adapter_key``，
#:   必须让"标识"先命中，否则会被错报成"来源无效"；
#: * "记录被篡改" 是最严重的一类，必须最先命中。
_REJECT_RULES: Tuple[Tuple[Tuple[str, ...], str], ...] = (
    (("记录被篡改", "内容指纹与"), REJECT_FINGERPRINT_MISMATCH),
    (("指纹版本过期",), REJECT_FINGERPRINT_VERSION),
    (("指纹格式非法", "缺少内容指纹"), REJECT_FINGERPRINT_MISSING),
    (("封签",), REJECT_SEAL_INVALID),
    (("不存在该记录", "不存在该官方通报"), REJECT_RECORD_MISSING),
    (("event_id", "标识被改写"), REJECT_IDENTITY_MISMATCH),
    (("adapter_key", "官方来源", "官方域名", "白名单",
      "通报链接", "主机名"), REJECT_SOURCE_INVALID),
)


def classify_reject_reason(reason: Any) -> str:
    """把一条拒绝原因归类。**只用于归因展示，不参与判定。**

    未知文案一律落到 :data:`REJECT_OTHER`，绝不因为"认不出"就当作通过。
    """
    text = str(reason or "")
    for keywords, code in _REJECT_RULES:
        if any(k in text for k in keywords):
            return code
    return REJECT_OTHER


def _reject_entry(reason: Any, *, event_id: Any = None, url: Any = None) -> Dict[str, str]:
    """构造一条 ``rejected`` 记录：``reason`` 原文 + 归类码 + 来源标识。"""
    entry: Dict[str, str] = {
        "reason": str(reason or ""),
        "code": classify_reject_reason(reason),
    }
    if event_id:
        entry["event_id"] = str(event_id)
    if url:
        entry["url"] = str(url)
    return entry


# --------------------------------------------------------------------- 入库
def notice_from_item(item: Any) -> Dict[str, Any]:
    """``HotItem``（官方适配器产出）→ ``official_notices`` 记录。"""
    from content_quality import evidence_linkage as el

    extra = getattr(item, "extra", None) or {}
    url = str(extra.get("official_source_url") or getattr(item, "source_url", "") or "")
    adapter_key = str(getattr(item, "adapter_key", "") or "")
    title = str(getattr(item, "title", "") or "")
    identities = el.extract_identities(title)
    primary = identities[0] if identities else None
    claim = el.classify_claim(title)

    record = {
        "event_id": el.event_id_for(adapter_key, url),
        "adapter_key": adapter_key,
        "source_host": str(extra.get("source_host") or ""),
        "official_source": str(extra.get("official_source") or ""),
        "source_url": url,
        "official_source_url": url,
        "title": title,
        "published_at": str(extra.get("published_at") or ""),
        "collected_at": str(extra.get("collected_at")
                            or getattr(item, "collected_at", "") or ""),
        "excerpt": str(extra.get("excerpt") or ""),
        "evidence_excerpt": str(extra.get("excerpt") or ""),
        "involved_entity": primary.name if primary else "",
        "involved_role": primary.role if primary else "",
        "claim": "、".join(claim.terms),
        "claim_code": claim.code,
        "detail_status": str(extra.get("detail_status") or ""),
        "fingerprint": "",
    }
    record["fingerprint"] = el.notice_fingerprint(record)
    return record


def official_domains_for(adapter_key: Any) -> Tuple[Tuple[str, ...], Any]:
    """取某个官方适配器的声明域名与 host 匹配函数；未知适配器返回空。"""
    try:
        from ..collector.official import OFFICIAL_ADAPTER_REGISTRY, host_in
    except Exception:      # pragma: no cover - 采集包不可用时按"未知来源"处理
        return (), None
    cls = OFFICIAL_ADAPTER_REGISTRY.get(str(adapter_key or ""))
    if cls is None:
        return (), host_in
    return tuple(cls.official_domains), host_in


def ingest(queue: Any, items: Iterable[Any]) -> Dict[str, Any]:
    """把官方适配器采集到的条目写进证据库，返回统计。

    **入库前再做一次来源校验。** 适配器自己也校验，但这里必须再校验一遍：
    入库是唯一写证据库的入口，只有在这一层拦住，"抖音/头条转载伪装成官方通报"
    才在结构上不可能——不管调用方是官方适配器、脚本还是别的东西。
    """
    from content_quality import official_trust as trust

    created = 0
    skipped = 0
    no_entity = 0
    rejected: List[Dict[str, str]] = []
    rows: List[Dict[str, Any]] = []
    for item in items or ():
        record = notice_from_item(item)
        if not record["title"] or not record["source_url"]:
            skipped += 1
            continue

        domains, host_in = official_domains_for(record["adapter_key"])
        if host_in is None or not domains:
            rejected.append({"url": record["source_url"],
                             "reason": f"适配器 {record['adapter_key']!r} 不是已登记的官方来源"})
            continue
        if not host_in(record["source_url"], domains):
            rejected.append({"url": record["source_url"],
                             "reason": f"链接主机名不属于 {record['adapter_key']} 的官方域名 {domains}"})
            continue

        # V4.1.4 / P0-2：来源身份之外，还要校验"标识与内容指纹自洽"。
        # event_id 必须由 adapter_key + 链接唯一决定，不能由调用方自己写一个。
        ok, reason = trust.validate_notice(record)
        if not ok:
            rejected.append({"url": record["source_url"], "reason": reason})
            continue

        if not record["involved_entity"]:
            # 没有具体人员的通报（如"某某单位被巡视"）仍然入库，
            # 但它无法用于核实人员指控——这一点必须如实统计，不能静默丢弃。
            no_entity += 1
        queue.save_official_notice(record)
        rows.append(record)
        created += 1
    return {
        "ingested": created,
        "skipped": skipped,
        "rejected": rejected,
        "without_entity": no_entity,
        "event_ids": [r["event_id"] for r in rows],
    }


# --------------------------------------------------------------------- 检索
#: 兜底检索时最多扫描的通报条数（避免全表扫描；证据库是近期通报，量级很小）
_LITERAL_SCAN_LIMIT = 300


def lookup_notices(queue: Any, text: Any, *, limit: int = 20) -> List[Dict[str, Any]]:
    """按文本去证据库找候选通报。

    两条召回路径：

    1. 文本里有「职务+姓名」（"原董事长张三被查"）→ 直接按姓名查；
    2. 文本里只有姓名（"张三被查，官方通报来了"）→ 扫一遍近期通报，
       保留"涉案姓名原样出现在文本里"的那些。

    第 2 条路径**只负责召回候选**，不负责判定。是否唯一、是否对得上、指控有没有
    被夸大，全部交给 :func:`content_quality.evidence_linkage.verify_candidate`：
    候选里出现多个不同姓名 → 歧义 → 判"无法定位具体人员"失败关闭。

    没有这一层兜底会怎样？正文省略职务是很常见的写法，缺了它，一条本来有官方
    通报支撑的内容会被误判成"查不到证据"——这不是安全，是误杀。
    """
    from content_quality import evidence_linkage as el

    raw = str(text or "")
    out: Dict[str, Dict[str, Any]] = {}

    for name in el.entity_names(raw):
        for notice in queue.list_official_notices(entity=name, limit=limit):
            out[notice["event_id"]] = notice
    if out or not raw.strip():
        return list(out.values())

    for notice in queue.list_official_notices(limit=_LITERAL_SCAN_LIMIT):
        name = str(notice.get("involved_entity") or "")
        if name and name in raw:
            out[notice["event_id"]] = notice
    return list(out.values())


def attach_to_topic(queue: Any, topic: Dict[str, Any]) -> Dict[str, Any]:
    """把相关官方通报注入 topic，供审查检查器读取。

    ## V4.1.4 / P0-2 改造要点：这是**唯一**的可信证据注入通道

    旧实现把 ``lookup_notices()`` 的结果原样写进 ``topic["extra"]``，于是
    "从库里查出来的"与"payload 里塞进来的"在下游完全无法区分。现在改成：

    1. 按文本检索候选 ``event_id``；
    2. **逐条按 event_id 回库里重读**，以库里的记录为准（放弃候选 dict 的内容）；
    3. 结构校验（来源已注册 / 主机名 / 链接自洽 / 指纹），不合格的丢进
       ``official_evidence_rejected`` 供审计；
    4. 合格的打上进程内 HMAC 封签后注入。

    检查器只认带有效封签的记录，所以"往 payload 里塞一段假通报"这条路
    在结构上被堵死。

    **异常路径也必须清空注入键**：否则 topic 里原本就存在的伪造列表会留下来，
    正是旧实现"注入失败就原样返回"的漏洞。
    """
    if not isinstance(topic, dict):
        return topic

    # 先无条件清空：无论后面成功还是失败，都不允许沿用 topic 里已有的“证据”。
    extra = dict(topic.get("extra") or {})
    extra[EVIDENCE_KEY] = []
    extra[EVIDENCE_REJECTED_KEY] = []
    topic = dict(topic)
    topic["extra"] = extra

    try:
        from content_quality import official_trust as trust

        text = str(topic.get("title") or "")
        candidates = lookup_notices(queue, text)
        trusted, rejected = _trusted_from_db(queue, candidates, trust)
        extra[EVIDENCE_KEY] = trusted
        extra[EVIDENCE_REJECTED_KEY] = rejected
        if rejected:
            logger.warning("官方证据注入时有 %d 条被可信入口拒绝：%s",
                           len(rejected), [r.get("reason") for r in rejected][:3])
    except Exception:  # pragma: no cover - 证据库异常不得让审核崩溃
        logger.exception("注入官方证据失败，按无证据处理")
        extra[EVIDENCE_KEY] = []
        extra[EVIDENCE_REJECTED_KEY] = [_reject_entry("证据注入过程异常")]
    return topic


def _trusted_from_db(queue: Any, candidates: Sequence[Dict[str, Any]],
                     trust: Any) -> Tuple[List[Dict[str, Any]], List[Dict[str, str]]]:
    """把候选记录换成"库里那一份 + 封签"，不合格的带原因返回。

    为什么要按 ``event_id`` 重读而不是直接用候选：候选可能来自调用方拼装的
    dict（手工入队、外部脚本、第三方 payload）。重读之后，下游看到的
    ``title`` / ``excerpt`` / ``published_at`` 一定是数据库里的值，
    调用方写什么都不会生效。
    """
    trusted: List[Dict[str, Any]] = []
    rejected: List[Dict[str, str]] = []
    seen: set = set()

    for cand in candidates or ():
        event_id = str((cand or {}).get("event_id") or "")
        row = queue.get_official_notice(event_id) if event_id else None
        if row is None:
            rejected.append(_reject_entry(
                f"证据库中不存在该记录：{event_id or '(空 event_id)'}",
                event_id=event_id,
                url=str((cand or {}).get("official_source_url") or "")))
            continue
        if event_id in seen:
            continue
        ok, reason = trust.validate_notice(row)
        if not ok:
            rejected.append(_reject_entry(reason, event_id=event_id,
                                         url=trust.notice_url(row)))
            continue
        seen.add(event_id)
        trusted.append(trust.seal_record(row))

    return trusted, rejected


# --------------------------------------------------------------------- 核实
def _evidence_id(content_fp: str, event_id: str, result: str) -> str:
    blob = f"{content_fp}|{event_id}|{result}"
    return "oe-" + hashlib.sha256(blob.encode("utf-8")).hexdigest()[:20]


def _sanitize_notices(queue: Any, notices: Sequence[Dict[str, Any]],
                      trust: Any) -> Tuple[List[Dict[str, Any]], List[Dict[str, str]]]:
    """核实前的最后一道清洗：结构不合规的候选一律不参与判定。

    V4.1.4 / P0-2：``verify()`` 允许调用方传入候选（CLI、报告、测试会用到），
    因此这里不能假设候选一定来自数据库。做法是**结构校验 + 有库时按 event_id
    回库取真身**：候选内容被改写也不生效，库里没有的候选直接丢弃。
    """
    out: List[Dict[str, Any]] = []
    rejected: List[Dict[str, str]] = []
    seen: set = set()

    for cand in notices or ():
        ok, reason = trust.validate_notice(cand)
        if not ok:
            # V4.2-A.4.4 / R-08.2：这一分支最容易丢关联线索 —— 候选还没通过校验，
            # 但它的 ``event_id`` / 链接仍然是"这条原因对应哪条通报"的唯一把手。
            # 有就带上，没有就留空；两个都不影响判定。
            rejected.append(_reject_entry(
                reason,
                event_id=(cand.get("event_id") if isinstance(cand, dict) else None),
                url=(trust.notice_url(cand) if isinstance(cand, dict) else "")))
            continue
        event_id = str(cand.get("event_id") or "")
        row = None
        if queue is not None and event_id:
            row = queue.get_official_notice(event_id)
            if row is None:
                rejected.append(_reject_entry(
                    f"证据库中不存在该记录：{event_id}", event_id=event_id))
                continue
            ok, reason = trust.validate_notice(row)
            if not ok:
                rejected.append(_reject_entry(reason, event_id=event_id))
                continue
        else:
            row = dict(cand)
        if event_id in seen:
            continue
        seen.add(event_id)
        out.append(row)
    return out, rejected


def verify(queue: Any, text: Any, *, task_id: str = "", content_type: str = "",
           notices: Optional[Sequence[Dict[str, Any]]] = None,
           record: bool = False) -> Dict[str, Any]:
    """对文本做官方证据核实。

    ``record=True`` 时把结论写入 ``official_evidence``（每个考虑过的通报一行；
    完全没有通报时也写一行 ``NO_EVIDENCE``，保证"没证据"同样可审计）。
    """
    from content_quality import evidence_linkage as el
    from content_quality import official_trust as trust

    content = str(text or "")
    content_fp = el.content_fingerprint(content)
    rejected: List[Dict[str, str]] = []
    try:
        if notices is None:
            notices = lookup_notices(queue, content)
        # V4.1.4 / P0-2：所有候选先过统一可信入口，不合格的不参与判定
        notices, rejected = _sanitize_notices(queue, notices, trust)
        verdict = el.verify_candidate(content, list(notices or ()))
    except Exception:  # pragma: no cover
        logger.exception("官方证据核实异常，按未核实处理")
        return {
            "result": el.RESULT_NO_EVIDENCE,
            "verified": False,
            "code": el.RESULT_CODES[el.RESULT_NO_EVIDENCE],
            "reasons": ["证据核实过程异常，按未通过处理"],
            "content_fingerprint": content_fp,
            "event_id": "",
            "rejected": rejected,
        }

    payload = verdict.to_dict()
    payload["verified"] = verdict.verified
    payload["code"] = verdict.code
    payload["label"] = verdict.label()
    payload["content_fingerprint"] = content_fp
    # V4.2-A：证据行的"最新结论"判定依赖 ``checked_at`` 的先后，
    # 秒级精度会在同一秒内产生并列 —— 这里统一用微秒精度。
    payload["checked_at"] = now_iso_us()
    payload["rejected"] = rejected

    if record and queue is not None:
        try:
            _persist(queue, payload, verdict, task_id=task_id,
                     content_type=content_type, notices=notices or ())
        except Exception:  # pragma: no cover - 落库失败不影响本次判断
            logger.exception("官方证据记录写入失败")
    return payload


def _persist(queue: Any, payload: Dict[str, Any], verdict: Any, *,
             task_id: str, content_type: str,
             notices: Sequence[Dict[str, Any]]) -> None:
    """写 ``official_evidence``。

    * 有匹配通报：为**每条**通报写一行，这样"为什么选这条不选那条"可追溯；
    * 完全没有通报：写一行 ``NO_EVIDENCE``，``event_id`` 为空 —— 让"今天有多少条
      因为查不到官方通报被拦"成为可统计的数字，而不是消失在日志里。
    """
    fp = payload["content_fingerprint"]
    result = payload["result"]
    rows: List[Dict[str, Any]] = []

    from content_quality import official_trust as trust

    if notices:
        for notice in notices:
            event_id = str(notice.get("event_id") or "")
            # 只有结论里指认的那条通报才带"选中"标记，其余如实记为"未采用"
            chosen = (event_id and event_id == payload.get("event_id"))
            # V4.2-A.4.4 / R-08.2：**不再截到 400**。
            #
            # 旧实现在落库时砍到 400，于是证据行副本永远比通报原文短，第 9 步
            # "两侧一致"只能在 400 以内成立 —— 这正是 R-08.1 登记的
            # 「写入侧截断造成长度不对称」缺陷。现在抄全文，两侧可直接全等比较。
            excerpt_text = str(notice.get("evidence_excerpt")
                               or notice.get("excerpt") or "")
            rows.append({
                "evidence_id": _evidence_id(fp, event_id, result if chosen else "NOT_SELECTED"),
                "event_id": event_id,
                "task_id": task_id,
                "content_type": content_type,
                "involved_entity": payload.get("entity") or notice.get("involved_entity") or "",
                "claim": payload.get("claim") or notice.get("claim") or "",
                "official_source": notice.get("official_source") or "",
                "official_source_url": notice.get("official_source_url")
                                        or notice.get("source_url") or "",
                "evidence_excerpt": excerpt_text,
                "verification_result": result if chosen else "NOT_SELECTED",
                "detail": _detail(payload, notice, chosen, trust, excerpt=excerpt_text),
                "checked_at": payload["checked_at"],
                "content_fingerprint": fp,
            })
        if not any(r["verification_result"] == result for r in rows):
            # 结论指认的通报不在候选里（理论上不会发生），补一行"结论"记录，
            # 保证每次核实都至少有一条以真实结论落库的记录。
            rows.append(_bare_row(payload, task_id, content_type))
    else:
        rows.append(_bare_row(payload, task_id, content_type))

    for row in rows:
        queue.save_official_evidence(row)


def _detail(payload: Dict[str, Any], notice: Dict[str, Any], chosen: bool,
            trust: Any, *, excerpt: Optional[str] = None) -> Dict[str, Any]:
    """证据行的 ``detail_json``。

    ## V4.2-A / R-08：把"核实当时那条通报长什么样"钉死

    旧 ``detail`` 只有 ``reasons`` / ``claim_code`` / ``selected``。于是一条
    ``official_notices`` 记录在核实**之后**被改写，``official_evidence`` 这边
    看不到任何异常 —— 除非改写者忘了同步 ``official_evidence.evidence_excerpt``
    （而那一项为空时旧闸门根本跳过比对）。

    这里补两样东西：

    * ``notice_fingerprint`` —— 核实当时通报指纹的**快照**；
    * ``notice_attestation`` —— 对当时那条通报的**长期 HMAC 封签**。

    两者叠加的效果：核实之后只要通报正文有任何改动，指纹与封签都会对不上，
    最终闸门直接拒绝。封签用持久密钥（R-02），所以**跨进程/重启后仍可验证** ——
    这正是 R-02 必须先修的原因：旧的进程内密钥根本验不了历史行。

    密钥不可用时**不伪造**：如实写 ``attestation_error``，闸门会因此拒绝。

    ## V4.2-A.4.4 / R-08.2：再补一份"副本自证"

    ``notice_fingerprint`` 与 ``notice_attestation`` 钉的都是**通报**。证据行自己
    抄的那份 ``evidence_excerpt`` 没有任何自证手段 —— 只改这一列（且改在旧实现
    的 200 字之后）时，前三层全部通过。因此这里同时记录：

    * ``evidence_excerpt_sha256`` —— 写入时副本摘录的哈希（不截断、不归一）；
    * ``evidence_excerpt_length`` —— 写入时的字符数，便于人工核对。

    闸门读取时会重算并比对。**它不替代 L2 封签**：哈希只证明"这一行没被单独改过"，
    证明不了"这条通报是官方原话" —— 后者仍然只能靠 HMAC。
    """
    from content_quality import evidence_linkage as el

    if excerpt is None:
        excerpt = str(notice.get("evidence_excerpt") or notice.get("excerpt") or "")

    detail: Dict[str, Any] = {
        "reasons": payload.get("reasons") or [],
        "claim_code": payload.get("claim_code") or "",
        "selected": chosen,
        "verdict_result": payload.get("result") or "",
        "notice_fingerprint": str(notice.get("fingerprint") or ""),
        "notice_fingerprint_version": el.FINGERPRINT_VERSION,
        el.EXCERPT_HASH_KEY: el.evidence_excerpt_sha256(excerpt),
        el.EXCERPT_LEN_KEY: len(excerpt),
    }
    try:
        attested = trust.attest_record(notice)
        detail["notice_attestation"] = str(attested.get(trust.SEAL_KEY) or "")
        detail["seal_kid"] = str(detail["notice_attestation"]).split(":")[2:3][0] \
            if detail["notice_attestation"] else ""
    except Exception as exc:              # noqa: BLE001 - 拿不到密钥也必须继续落库
        detail["notice_attestation"] = ""
        detail["seal_kid"] = ""
        detail["attestation_error"] = f"{type(exc).__name__}: {exc}"
    return detail


def _bare_row(payload: Dict[str, Any], task_id: str, content_type: str) -> Dict[str, Any]:
    from content_quality import evidence_linkage as el

    fp = payload["content_fingerprint"]
    result = payload["result"]
    # V4.2-A.4.4 / R-08.2：同理不再截到 400，并在 detail 里留下副本自证哈希。
    excerpt_text = str(payload.get("evidence_excerpt") or "")
    return {
        "evidence_id": _evidence_id(fp, payload.get("event_id") or "no-event", result),
        "event_id": payload.get("event_id") or "",
        "task_id": task_id,
        "content_type": content_type,
        "involved_entity": payload.get("entity") or "",
        "claim": payload.get("claim") or "",
        "official_source": payload.get("official_source") or "",
        "official_source_url": payload.get("official_source_url") or "",
        "evidence_excerpt": excerpt_text,
        "verification_result": result,
        "detail": {
            "reasons": payload.get("reasons") or [],
            # 没有通报可核实 —— 长期封签必然为空，闸门会据此拒绝，
            # 这是"没有证据"的正确表达，不是缺字段。
            "notice_fingerprint": "",
            "notice_attestation": "",
            "seal_kid": "",
            el.EXCERPT_HASH_KEY: el.evidence_excerpt_sha256(excerpt_text),
            el.EXCERPT_LEN_KEY: len(excerpt_text),
        },
        "checked_at": payload["checked_at"],
        "content_fingerprint": fp,
    }


# --------------------------------------------------------------- 指纹迁移
#: 指纹迁移后给依赖证据打上的结论。它**不是** VERIFIED，因此最终闸门会拒绝，
#: 直到这条内容按新指纹重新核实过 —— 这就是"旧指纹不自动获得新验证资格"。
RESULT_FINGERPRINT_STALE = "FINGERPRINT_STALE"


def plan_notice_migration(queue: Any, *, limit: int = 2000) -> Dict[str, Any]:
    """**只读**计划：哪些通报指纹是旧版本、它们牵动哪些证据行。

    ## 为什么需要迁移

    R-08 修完之后指纹覆盖正文摘录，但库里已有的记录是旧指纹（不含摘录）。
    直接把"重算出来的新值"覆盖上去是错的：那等于用**当前**的摘录去追认
    **过去**的核实结论 —— 如果摘录在这期间被改过，旧结论就被"洗白"了。

    因此迁移分两步且语义明确：

    1. 重算指纹（旧值留档在返回值里，便于审计）；
    2. 把所有依赖这些通报的证据行标记为 :data:`RESULT_FINGERPRINT_STALE`，
       **强制重新核实**。

    本函数只读，不做任何写入，可在生产库上安全运行。
    """
    from content_quality import evidence_linkage as el

    notices = queue.list_official_notices(limit=limit) if queue is not None else []
    stale: List[Dict[str, Any]] = []
    current = 0
    for n in notices:
        version = el.fingerprint_version(n.get("fingerprint"))
        if version == el.FINGERPRINT_VERSION:
            current += 1
            continue
        stale.append({
            "event_id": str(n.get("event_id") or ""),
            "title": str(n.get("title") or "")[:60],
            "old_version": version or "unknown",
            "old_fingerprint": str(n.get("fingerprint") or "")[:24],
            "new_fingerprint": el.notice_fingerprint(n)[:24],
        })

    stale_ids = {s["event_id"] for s in stale}
    affected: List[Dict[str, Any]] = []
    evidence = queue.list_official_evidence(limit=5000) if queue is not None else []
    for row in evidence:
        if str(row.get("event_id") or "") in stale_ids \
                and str(row.get("verification_result") or "") == "VERIFIED":
            affected.append({
                "evidence_id": str(row.get("evidence_id") or ""),
                "event_id": str(row.get("event_id") or ""),
                "task_id": str(row.get("task_id") or ""),
                "checked_at": str(row.get("checked_at") or ""),
            })
    return {
        "notices_total": len(notices),
        "notices_current": current,
        "notices_stale": len(stale),
        "stale": stale,
        "evidence_to_invalidate": affected,
        "writes_performed": 0,
    }


def apply_notice_migration(queue: Any, *, limit: int = 2000) -> Dict[str, Any]:
    """执行迁移：重算指纹 + 把依赖证据标为 ``FINGERPRINT_STALE``。

    只在**可写**库上执行；生产库默认只读，需要运维显式声明角色。

    返回实际写入统计。任何一步失败都抛出 —— 迁移不是"尽力而为"的操作。
    """
    from content_quality import evidence_linkage as el

    if queue is None:
        raise ValueError("apply_notice_migration 需要可写队列")
    if getattr(queue, "read_only", False):
        raise RuntimeError("当前数据库为只读，拒绝执行指纹迁移")

    plan = plan_notice_migration(queue, limit=limit)
    rewritten = 0
    for item in plan["stale"]:
        event_id = item["event_id"]
        row = queue.get_official_notice(event_id)
        if row is None:
            continue
        fresh = dict(row)
        fresh["fingerprint"] = el.notice_fingerprint(fresh)
        queue.save_official_notice(fresh)   # 内部会再校验一遍结构不变量
        rewritten += 1

    marked = 0
    for item in plan["evidence_to_invalidate"]:
        rows = [r for r in queue.list_official_evidence(task_id=item["task_id"], limit=200)
                if str(r.get("evidence_id") or "") == item["evidence_id"]]
        if not rows:
            continue
        row = dict(rows[0])
        fp = str(row.get("content_fingerprint") or "")
        row["verification_result"] = RESULT_FINGERPRINT_STALE
        row["evidence_id"] = _evidence_id(fp, str(row.get("event_id") or ""),
                                          RESULT_FINGERPRINT_STALE)
        detail = dict(row.get("detail") or {})
        detail["stale_reason"] = ("通报指纹已迁移到 n2（覆盖正文摘录），"
                                 "原核实结论作废，须重新核实")
        detail["notice_attestation"] = ""
        row["detail"] = detail
        # 作废标记必须**晚于**它所撤销的那条结论，否则闸门按时间取最新会取到旧的
        row["checked_at"] = now_iso_us()
        queue.save_official_evidence(row)
        marked += 1
    return {"notices_rewritten": rewritten, "evidence_marked_stale": marked,
            "plan": plan}


# --------------------------------------------------------------------- 读取
def has_verified_record(queue: Any, content_fp: str) -> bool:
    """该内容指纹是否已有一条 VERIFIED 证据记录。"""
    rows = queue.list_official_evidence(result="VERIFIED", limit=500)
    return any(r.get("content_fingerprint") == content_fp for r in rows)


def summary(queue: Any) -> Dict[str, Any]:
    """证据库概况（供 CLI / 报告）。"""
    notices = queue.list_official_notices(limit=1000)
    evidence = queue.list_official_evidence(limit=1000)
    by_result: Dict[str, int] = {}
    for row in evidence:
        key = row.get("verification_result") or "UNKNOWN"
        by_result[key] = by_result.get(key, 0) + 1
    by_entity = sorted({n.get("involved_entity") for n in notices
                        if n.get("involved_entity")})
    return {
        "notices": len(notices),
        "evidence": len(evidence),
        "evidence_by_result": by_result,
        "entities": len(by_entity),
        "sample_entities": by_entity[:10],
    }


__all__ = [
    "EVIDENCE_KEY", "EVIDENCE_REJECTED_KEY", "notice_from_item", "ingest",
    "lookup_notices", "attach_to_topic", "verify", "has_verified_record", "summary",
    "official_domains_for", "plan_notice_migration", "apply_notice_migration",
    "RESULT_FINGERPRINT_STALE",
    # V4.2-A.4.4 / R-08.2：拒绝原因归类（只用于归因展示，不参与判定）
    "classify_reject_reason", "REJECT_LABELS",
    "REJECT_FINGERPRINT_MISMATCH", "REJECT_FINGERPRINT_VERSION",
    "REJECT_FINGERPRINT_MISSING", "REJECT_SEAL_INVALID", "REJECT_RECORD_MISSING",
    "REJECT_IDENTITY_MISMATCH", "REJECT_SOURCE_INVALID", "REJECT_OTHER",
]
