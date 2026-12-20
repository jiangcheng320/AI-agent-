"""V4.1.4-R03 / Phase 3+4：可信入库不变量 + 完整核验链 E2E（真实网页 + 真实生产函数）。

前置：``scripts/_r03_p1_isolation.py`` 已建好临时库，``main.py official collect``
已把真实通报写入该临时库。

本脚本只读生产库、只写临时库。产出 ``reports/_r03_chain.json``。

链路（每一段都标注是否由生产函数执行）：
    官方网页 → 官方适配器 → 临时库入库 → 实体提取 → 可信证据重读
    → HMAC 验证 → 事件关联 → 新闻主张核验 → topic_review
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

TEMP_DB = ROOT / ".workbuddy" / "r03" / "r03-test.db"
os.environ["TTAUTO_DB_ROLE"] = "test"
os.environ["TTAUTO_DB_PATH"] = str(TEMP_DB)
os.environ.pop("TTAUTO_DB_ALLOW_PRODUCTION", None)

from content_quality import evidence_linkage as el          # noqa: E402
from content_quality import official_trust as trust        # noqa: E402
from content_quality import public_event_checker as pec    # noqa: E402
from content_quality.models import ReviewContext            # noqa: E402
from ttauto import db_guard                                 # noqa: E402
from ttauto.collector.http import HttpClient                # noqa: E402
from ttauto.collector.official import CcdiNoticeAdapter      # noqa: E402
from ttauto.config import load_config                       # noqa: E402
from ttauto.queue import TaskQueue                          # noqa: E402
from ttauto.queue import evidence as ev                     # noqa: E402
from ttauto.queue import topic_review                       # noqa: E402

REPORTS = ROOT / "reports"
LIST_URL = "https://www.ccdi.gov.cn/scdcn/"

#: 每条通报的「正确主张」——用原文事实改写，不是复制标题。
#: 未在表里的通报用原样标题（同样与原文一致）。
CORRECT_CLAIMS = {
    "郭永航": "广东省政协原党组成员、副主席郭永航严重违纪违法，被开除党籍和公职",
    "傅成玉": "原中国石油化工集团公司党组书记、董事长傅成玉涉嫌严重违纪违法，"
              "目前正接受中央纪委国家监委纪律审查和监察调查",
    "夏林茂": "北京市委常委、副市长夏林茂涉嫌严重违纪违法，"
              "目前正接受中央纪委国家监委纪律审查和监察调查",
    "张建龙": "自然资源部原党组成员，国家林业和草原局原党组书记、局长张建龙"
              "严重违纪违法被开除党籍",
    "黄日波": "广西壮族自治区政协原副主席黄日波涉嫌严重职务违法，"
              "目前正接受国家监委监察调查",
}


def rec(ok: bool, **kw) -> dict:
    d = {"ok": bool(ok)}
    d.update(kw)
    return d


def _host(url: str) -> str:
    from urllib.parse import urlparse
    try:
        return (urlparse(str(url or "")).hostname or "").lower()
    except ValueError:
        return ""


def check_ingest_invariants(q: TaskQueue, row: dict, http: HttpClient,
                            adapter: CcdiNoticeAdapter) -> dict:
    """指令四的 10 项不变量，逐项给出实际值。"""
    out: dict = {}
    url = str(row.get("official_source_url") or row.get("source_url") or "")
    adapter_key = str(row.get("adapter_key") or "")

    # 1) adapter_key 必须在官方适配器注册表里
    from ttauto.collector.official import OFFICIAL_ADAPTER_REGISTRY
    out["1_adapter_key_registered"] = rec(
        adapter_key in OFFICIAL_ADAPTER_REGISTRY,
        adapter_key=adapter_key, registered=list(OFFICIAL_ADAPTER_REGISTRY))

    # 2) 请求 URL hostname ∈ 该 adapter 声明域名
    domains = tuple(CcdiNoticeAdapter.official_domains)
    out["2_request_url_host"] = rec(
        _host(url) in {d for d in domains} or _host(url).endswith(".ccdi.gov.cn"),
        host=_host(url), domains=list(domains))

    # 3/4) final_url / 详情 URL hostname —— 现场重新发一次请求取真实 final_url
    detail = {"status": None, "final_url": "", "host": "", "page_body_len": 0,
              "excerpt_matches": None, "err": ""}
    try:
        res = http.get(url, referer=LIST_URL)
        detail["status"] = res.status
        detail["final_url"] = res.effective_url
        detail["host"] = _host(res.effective_url)
        page = adapter._decode(res)
        parsed = adapter.parse_detail(page)
        body = str(parsed.get("excerpt") or "")
        detail["page_body_len"] = len(body)
        stored = str(row.get("excerpt") or "")
        # 存储的摘要应当是详情页正文的**前缀**（adapter 截断 600 字）
        detail["excerpt_matches"] = bool(stored) and body.startswith(stored[:80])
        detail["page_title"] = str(parsed.get("title") or "")
        detail["page_published_at"] = str(parsed.get("published_at") or "")
    except Exception as exc:                    # noqa: BLE001
        detail["err"] = f"{type(exc).__name__}: {exc}"

    out["3_final_url_host"] = rec(
        bool(detail["host"]) and (detail["host"] == "www.ccdi.gov.cn"
                                 or detail["host"].endswith(".ccdi.gov.cn")),
        final_url=detail["final_url"], host=detail["host"], status=detail["status"])
    out["4_detail_url_host"] = rec(
        out["3_final_url_host"]["ok"], detail_url=url, host=_host(url))

    # 5) 原文正文真实存在
    out["5_page_body_exists"] = rec(
        detail["page_body_len"] > 0, page_body_len=detail["page_body_len"],
        err=detail["err"])

    # 6) 存储摘要与实际正文一致
    out["6_excerpt_matches_page"] = rec(
        bool(detail["excerpt_matches"]), stored_len=len(str(row.get("excerpt") or "")))

    # 7) 内容指纹自洽
    out["7_fingerprint_valid"] = rec(
        str(row.get("fingerprint") or "") == el.notice_fingerprint(row),
        stored=str(row.get("fingerprint") or "")[:32],
        recomputed=el.notice_fingerprint(row)[:32])

    # 8) event_id 与原始通报对应
    expected = el.event_id_for(adapter_key, url)
    out["8_event_id_matches"] = rec(
        str(row.get("event_id") or "") == expected,
        stored=row.get("event_id"), expected=expected)

    # 9) 结构校验（封签的前提）
    ok9, why9 = trust.validate_notice(row)
    out["9_notice_structurally_valid"] = rec(ok9, reason=why9)

    # 10) 从库里重新读出后能通过封签验证
    reread = q.get_official_notice(str(row.get("event_id") or ""))
    sealed = trust.seal_record(reread) if reread else None
    trusted = trust.is_trusted(sealed) if sealed else (False, "记录不存在")
    out["10_reread_and_seal_verified"] = rec(
        bool(trusted[0]), is_trusted=trusted[0], reason=trusted[1],
        seal_len=len(str((sealed or {}).get(trust.SEAL_KEY) or "")))

    out["_http_detail"] = detail
    out["_all_ok"] = all(v["ok"] for k, v in out.items() if not k.startswith("_"))
    return out


def run_chain(q: TaskQueue, row: dict, config, claim_text: str) -> dict:
    """完整核验链：每段标注是否由生产函数执行。"""
    chain: dict = {}
    event_id = str(row.get("event_id") or "")

    # 段 3：临时库入库（已由 main.py official collect 完成，这里只读确认）
    chain["3_ingested_to_temp_db"] = {
        "by_production_fn": "ttauto.queue.evidence.ingest → TaskQueue.save_official_notice",
        "row_exists": q.get_official_notice(event_id) is not None,
    }

    # 段 4：实体提取（生产函数 content_quality.evidence_linkage.extract_identities）
    ent = el.extract_identities(str(row.get("title") or ""))
    chain["4_entity_extraction"] = {
        "by_production_fn": "content_quality.evidence_linkage.extract_identities",
        "identities": [i.to_dict() for i in ent],
        "involved_entity_in_db": row.get("involved_entity"),
    }

    # 段 5：可信证据重读（生产函数 TaskQueue.get_official_notice + _trusted_from_db）
    topic = ev.attach_to_topic(q, {"title": claim_text, "source_url": "",
                                   "extra": {}})
    injected = topic["extra"].get(ev.EVIDENCE_KEY) or []
    rejected = topic["extra"].get(ev.EVIDENCE_REJECTED_KEY) or []
    chain["5_trusted_reread"] = {
        "by_production_fn": "ttauto.queue.evidence.attach_to_topic → _trusted_from_db",
        "injected": len(injected),
        "rejected": len(rejected),
        "rejected_reasons": [r.get("reason") for r in rejected][:5],
        "injected_event_ids": [n.get("event_id") for n in injected],
    }

    # 段 6：HMAC 验证（生产函数 content_quality.official_trust.is_trusted）
    chain["6_hmac_verified"] = {
        "by_production_fn": "content_quality.official_trust.is_trusted / verify_seal",
        "results": [{"event_id": n.get("event_id"),
                     "is_trusted": list(trust.is_trusted(n))} for n in injected],
    }

    # 段 7：事件关联（生产函数 evidence.verify → verify_candidate 选中 event_id）
    verdict = ev.verify(q, claim_text, task_id="r03-chain", content_type="topic",
                        record=True)
    chain["7_event_linkage"] = {
        "by_production_fn": "ttauto.queue.evidence.verify → evidence_linkage.verify_candidate",
        "result": verdict.get("result"),
        "verified": verdict.get("verified"),
        "selected_event_id": verdict.get("event_id"),
        "target_event_id": event_id,
        "matched_target": verdict.get("event_id") == event_id,
        "reasons": verdict.get("reasons"),
        "rejected": [r.get("reason") for r in (verdict.get("rejected") or [])][:5],
    }

    # 段 8：新闻主张核验（检查器层 public_event_checker.check）
    draft_title = claim_text
    ctx = ReviewContext(
        content_id="r03-" + event_id, content_type="micro_post", version=1,
        draft=_draft(draft_title, claim_text),
        topic={"source_url": "", "extra": {"official_evidence": injected}},
        extra={"official_evidence": injected},
    )
    cres = pec.check(ctx)
    chain["8_claim_checker"] = {
        "by_production_fn": "content_quality.public_event_checker.check",
        "status": cres.status, "passed": cres.passed,
        "evidence_result": (cres.data or {}).get("evidence_result"),
        "codes": sorted({f.code for f in (cres.findings or [])}),
        "trusted_count": (cres.data or {}).get("evidence_trusted_count"),
        "rejected_count": (cres.data or {}).get("evidence_rejected_count"),
    }

    # 段 9：topic_review（生产函数 topic_review.review_task + save + require_pass）
    #
    # collected_at 用**真实的任务创建时刻**（不是编造的热点时间）。缺了它
    # topic_gate 会因「采集时间缺失」判 MAJOR → NEEDS_REVIEW，而这条拦截与
    # 官方证据链无关，会掩盖我们要观察的结论。
    # hot_value / rank 故意留空：本任务没有真实热度数据，不能编。
    from ttauto.timeutil import now_iso
    task, created = q.create_task(
        task_type="hotspot", dedup_key="r03-" + event_id,
        title=claim_text, source="toutiao_hot_board",
        source_url="https://www.toutiao.com/trending/r03-probe/",
        trend_id="r03-" + event_id,
        payload={"adapter_key": "toutiao_hot_board", "r03": True,
                 "collected_at": now_iso()},
    )
    record = topic_review.review_task(task, config=config, queue=q)
    topic_review.save(q, record)
    gate_ok, gate_why = True, ""
    try:
        topic_review.require_pass(q, task)
    except topic_review.TopicReviewBlocked as exc:
        gate_ok, gate_why = False, exc.reason
    chain["9_topic_review"] = {
        "by_production_fn": "ttauto.queue.topic_review.review_task / save / require_pass",
        "task_created": created,
        "status": record.get("status"),
        "passed": record.get("passed"),
        "finding_codes": record.get("finding_codes"),
        "evidence_result": record.get("evidence_result"),
        "evidence_event_id": record.get("evidence_event_id"),
        "evidence_verified": record.get("evidence_verified"),
        "require_pass_ok": gate_ok,
        "require_pass_reason": gate_why,
        "error": record.get("error"),
    }
    return chain


def _draft(title, body):
    from ttauto.writer import MICRO_POST, ContentDraft
    return ContentDraft(content_type=MICRO_POST, title=title, body=body,
                        tags=["R03"], opening=title)


def main() -> int:
    REPORTS.mkdir(exist_ok=True)
    if not TEMP_DB.exists():
        print("[FAIL] 临时库不存在，先跑 _r03_p1_isolation.py 与 official collect")
        return 2

    config = load_config()
    http = HttpClient(timeout_seconds=config.collector.timeout_seconds,
                      max_retries=1, backoff_base_seconds=0.5)

    q = TaskQueue(TEMP_DB)
    if q.read_only:
        print("[FAIL] 临时库被判定为只读，隔离配置异常")
        return 2

    # 适配器实例（只为复用 parse_detail / _decode，不触发采集）
    from ttauto.collector.official import build_official_adapter
    src = [s for s in config.enabled_official_sources if s.adapter == "ccdi_notice"][0]
    adapter = build_official_adapter(src, http, max_items=5, max_detail_fetch=5)
    print(f"适配器：{type(adapter).__name__} adapter_key={adapter.adapter_key} "
          f"doms={adapter.domains}")

    # 列表页现场复核（请求 URL / final_url）
    list_res = adapter.fetch()
    list_info = {
        "request_url": LIST_URL,
        "request_host": _host(LIST_URL),
        "status": list_res.status,
        "final_url": list_res.effective_url,
        "final_host": _host(list_res.effective_url),
        "bytes": len(list_res.body or b""),
    }
    print(f"列表页：status={list_info['status']} final={list_info['final_url']} "
          f"bytes={list_info['bytes']}")

    rows = q.list_official_notices(limit=20)
    print(f"临时库通报数：{len(rows)}")

    result: dict = {
        "temp_db": str(TEMP_DB),
        "production_db": str(db_guard.PRODUCTION_DB),
        "list_page": list_info,
        "adapter": {"class": type(adapter).__name__,
                    "adapter_key": adapter.adapter_key,
                    "declared_domains": list(adapter.official_domains),
                    "effective_domains": list(adapter.domains)},
        "notices": [],
    }

    for idx, row in enumerate(rows, 1):
        entity = str(row.get("involved_entity") or "")
        claim = CORRECT_CLAIMS.get(entity) or str(row.get("title") or "")
        print(f"\n[{idx}/{len(rows)}] {entity} | {row.get('claim_code')} | "
              f"{row.get('event_id')}")
        inv = check_ingest_invariants(q, row, http, adapter)
        print(f"   不变量 10 项全部通过：{inv['_all_ok']}")
        for k, v in inv.items():
            if not k.startswith("_") and not v["ok"]:
                print(f"   [FAIL] {k}: {v}")
        chain = run_chain(q, row, config, claim)
        print(f"   链路 verify={chain['7_event_linkage']['result']} "
              f"checker={chain['8_claim_checker']['status']} "
              f"topic_review={chain['9_topic_review']['status']}")
        result["notices"].append({
            "n": idx,
            "event_id": row.get("event_id"),
            "title": row.get("title"),
            "url": row.get("official_source_url"),
            "published_at": row.get("published_at"),
            "collected_at": row.get("collected_at"),
            "entity": entity,
            "role": row.get("involved_role"),
            "claim_code": row.get("claim_code"),
            "excerpt": row.get("excerpt"),
            "fingerprint": row.get("fingerprint"),
            "correct_claim": claim,
            "ingest_invariants": inv,
            "chain": chain,
        })

    q.close()

    (REPORTS / "_r03_chain.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print("\n写入 reports/_r03_chain.json")

    bad = [n["n"] for n in result["notices"] if not n["ingest_invariants"]["_all_ok"]]
    if bad:
        print(f"[FAIL] 以下通报的不变量未全通过：{bad}")
        return 1
    print(f"[PASS] Phase 3+4：{len(result['notices'])} 条通报的不变量与链路均已记录")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
