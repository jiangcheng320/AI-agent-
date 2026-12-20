"""V4.1.4-R03 / Phase C+D：真实通报的 10 项入库校验 + 完整核验链 + 10 类主张测试。

**同一个进程内**执行，以便 HMAC 封签生效（跨进程在 Phase E 单独测）。

前置：Phase A 已建临时库、Phase B 已用 `official collect` 真实采集入库。

用法：
    python scripts/_r03_phase_c_verify.py
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

TMP_DB = PROJECT_ROOT / ".workbuddy" / "tmp" / "v414_r03" / "tasks-r03-temp.db"
os.environ["TTAUTO_DB_ROLE"] = "test"
os.environ.pop("TTAUTO_DB_ALLOW_PRODUCTION", None)
os.environ["TTAUTO_DB_PATH"] = str(TMP_DB)

from content_quality import evidence_linkage as el            # noqa: E402
from content_quality import official_trust as trust          # noqa: E402
from content_quality import public_event_checker as pec      # noqa: E402
from content_quality.models import ReviewContext              # noqa: E402
from ttauto import db_guard                                   # noqa: E402
from ttauto.collector.http import HttpClient                  # noqa: E402
from ttauto.collector.official import (                       # noqa: E402
    OFFICIAL_ADAPTER_REGISTRY, collect_official, host_in)
from ttauto.config import load_config                          # noqa: E402
from ttauto.queue import evidence as ev                        # noqa: E402
from ttauto.queue import topic_review as tr                    # noqa: E402
from ttauto.queue.store import TaskQueue                       # noqa: E402
from ttauto.timeutil import now_iso                            # noqa: E402

REPORT_DIR = PROJECT_ROOT / "reports"
OUT_CHAIN = REPORT_DIR / "_r03_chain_results.json"
OUT_CLAIM = REPORT_DIR / "_r03_claim_results.json"

RESULTS: dict = {"phase_c": [], "phase_d": [], "phase_d_claim": []}


# =====================================================================
# Phase C：10 项入库校验
# =====================================================================
def phase_c(queue: TaskQueue, live: dict) -> list:
    rows = queue.list_official_notices(limit=50)
    out = []
    for row in rows:
        eid = row["event_id"]
        url = row["official_source_url"] or row["source_url"]
        checks = []

        def ck(no: int, name: str, ok: bool, detail: str = "") -> None:
            checks.append({"no": no, "check": name, "ok": bool(ok),
                           "detail": str(detail)[:300]})

        # 1. adapter_key 已登记
        cls = OFFICIAL_ADAPTER_REGISTRY.get(row["adapter_key"])
        ck(1, "来源 adapter_key 已登记", cls is not None,
           f"{row['adapter_key']} → {cls.__name__ if cls else '未登记'}")

        # 2. 请求 URL hostname（列表页，由适配器在 fetch() 校验）
        ck(2, "请求 URL hostname 属于官方白名单",
           host_in(live["list_request_url"], cls.official_domains if cls else ()),
           f"{live['list_request_url']} ∈ {cls.official_domains if cls else ()}")

        # 3. final_url hostname（重定向后）
        ck(3, "final_url hostname 属于官方白名单",
           host_in(live["list_final_url"], cls.official_domains if cls else ()),
           live["list_final_url"])

        # 4. 详情 URL hostname
        ck(4, "详情 URL hostname 属于官方白名单",
           host_in(url, cls.official_domains if cls else ()), url)

        # 5. 原文正文真实存在（含现场重取比对）
        fresh = live["details"].get(url, {})
        excerpt = row["excerpt"] or ""
        ck(5, "原文正文真实存在（长度>0 且现场重取一致）",
           bool(excerpt.strip()) and fresh.get("excerpt", "") == excerpt,
           f"库内 {len(excerpt)} 字 / 现场 {len(fresh.get('excerpt',''))} 字")

        # 6. 正文摘要与实际内容一致（逐字比对）
        same = fresh.get("excerpt", "") == excerpt
        ck(6, "正文摘要与现场正文逐字一致", same,
           "完全一致" if same else "存在差异")

        # 7. 内容指纹正确
        recomputed = el.notice_fingerprint({**row, "fingerprint": ""})
        ck(7, "内容指纹可复算一致", recomputed == row["fingerprint"],
           f"{row['fingerprint'][:16]}…")

        # 8. event_id 与原始通报对应
        expected_eid = el.event_id_for(row["adapter_key"], url)
        ck(8, "event_id 与 adapter+链接自洽", expected_eid == eid, eid)

        # 9. HMAC 封签生成成功
        sealed = trust.seal_record(row)
        ck(9, "HMAC 封签生成并可验证", trust.verify_seal(sealed),
           sealed.get(trust.SEAL_KEY, "")[:16] + "…")

        # 10. 从数据库重新读取后仍可验证封签
        again = queue.get_official_notice(eid)
        ok10, reason10 = trust.is_trusted(again) if again else (False, "记录不存在")
        ck(10, "数据库重读后封签仍有效", ok10, reason10 if not ok10 else "OK")

        out.append({"event_id": eid, "title": row["title"],
                    "involved_entity": row["involved_entity"],
                    "claim_code": row["claim_code"],
                    "source_url": url, "published_at": row["published_at"],
                    "collected_at": row["collected_at"],
                    "all_ok": all(c["ok"] for c in checks), "checks": checks})
    return out


# =====================================================================
# Phase D1：完整核验链（每条通报走一遍生产函数）
# =====================================================================
def phase_d_chain(queue: TaskQueue) -> list:
    rows = queue.list_official_notices(limit=50)
    out = []
    for row in rows:
        eid = row["event_id"]
        title = row["title"]
        steps = []

        # ① 实体提取
        ids = el.extract_identities(title)
        steps.append({"step": "实体提取",
                      "func": "evidence_linkage.extract_identities",
                      "ok": bool(ids) and ids[0].name == row["involved_entity"],
                      "value": [i.to_dict() for i in ids]})

        # ② 可信证据重读（回库重读 + 结构校验 + 盖章）
        cand = ev.lookup_notices(queue, title)
        trusted, rejected = ev._trusted_from_db(queue, cand, trust)
        hit = [t for t in trusted if t["event_id"] == eid]
        steps.append({"step": "可信证据重读（回库+校验+盖章）",
                      "func": "ttauto.queue.evidence._trusted_from_db",
                      "ok": len(hit) == 1,
                      "value": {"lookup": len(cand), "trusted": len(trusted),
                                "rejected": rejected}})

        # ③ HMAC 验证
        ok_trust, reason_trust = trust.is_trusted(hit[0]) if hit else (False, "无记录")
        steps.append({"step": "HMAC 封签验证",
                      "func": "official_trust.is_trusted",
                      "ok": ok_trust, "value": reason_trust})

        # ④ 事件关联
        linked = el.event_id_for(row["adapter_key"], row["source_url"]) == eid
        steps.append({"step": "事件关联（event_id 自洽）",
                      "func": "evidence_linkage.event_id_for",
                      "ok": linked, "value": eid})

        # ⑤ 新闻主张核验（生产入口 ev.verify，含注入清洗）
        verdict = ev.verify(queue, title, task_id="r03-chain", content_type="topic")
        steps.append({"step": "新闻主张核验",
                      "func": "ttauto.queue.evidence.verify",
                      "ok": verdict.get("result") == el.RESULT_VERIFIED,
                      "value": {"result": verdict.get("result"),
                                "code": verdict.get("code"),
                                "reasons": verdict.get("reasons"),
                                "rejected": verdict.get("rejected")}})

        # ⑥ 注入通道（attach_to_topic）
        topic = ev.attach_to_topic(queue, {"title": title, "source_url": "", "extra": {}})
        injected = topic["extra"].get(ev.EVIDENCE_KEY) or []
        steps.append({"step": "证据注入通道",
                      "func": "ttauto.queue.evidence.attach_to_topic",
                      "ok": any(x["event_id"] == eid for x in injected),
                      "value": {"injected": len(injected),
                                "rejected": topic["extra"].get(ev.EVIDENCE_REJECTED_KEY)}})

        # ⑦ topic_review（生产选题审核，含证据落库）
        dedup = f"r03-{eid}"
        task, created = queue.create_task(
            task_type="hotspot", dedup_key=dedup, title=title,
            source="douyin_hot", source_url="https://www.douyin.com/hot/r03",
            payload={"adapter_key": "douyin_web_hot", "collected_at": now_iso(),
                     "rank": 1, "hot_value": 1000000, "extra": {}})
        record = tr.review_task(task, queue=queue,
                                lookup={"douyin_hot": "douyin_web_hot"})
        tr.save(queue, record)
        persisted = queue.get_topic_review(task.task_id)
        steps.append({"step": "topic_review 审核并落库",
                      "func": "ttauto.queue.topic_review.review_task/save",
                      "ok": bool(persisted) and
                            persisted.get("evidence_result") == el.RESULT_VERIFIED,
                      "value": {"status": record.get("status"),
                                "passed": record.get("passed"),
                                "evidence_result": record.get("evidence_result"),
                                "evidence_verified": record.get("evidence_verified"),
                                "finding_codes": record.get("finding_codes"),
                                "persisted": bool(persisted)}})

        out.append({"event_id": eid, "title": title,
                    "entity": row["involved_entity"],
                    "steps": steps, "all_ok": all(s["ok"] for s in steps)})
    return out


# =====================================================================
# Phase D2：10 类真实主张测试
# =====================================================================
def _ctx(title: str, body: str, extra: dict) -> ReviewContext:
    from ttauto.writer import MICRO_POST, ContentDraft
    return ReviewContext(
        content_id="r03-claim", content_type="micro_post", version=1,
        draft=ContentDraft(content_type=MICRO_POST, title=title, body=body,
                           tags=["测试"], opening=title),
        topic={"source_url": "", "extra": dict(extra)},
        extra=dict(extra),
    )


def _forged_from(row: dict, **over) -> dict:
    rec = {k: row.get(k) for k in
           ("event_id", "adapter_key", "source_host", "official_source",
            "source_url", "official_source_url", "title", "published_at",
            "collected_at", "excerpt", "evidence_excerpt", "involved_entity",
            "involved_role", "claim", "claim_code", "detail_status")}
    rec.update(over)
    rec["fingerprint"] = el.notice_fingerprint({**rec, "fingerprint": ""})
    return rec


def phase_d_claim(queue: TaskQueue) -> list:
    rows = {r["involved_entity"]: r for r in queue.list_official_notices(limit=50)}
    out = []
    for entity, row in rows.items():
        title = row["title"]
        role = row["involved_role"] or "干部"
        # 新闻式指控文本：必须同时含「指控词」与「主体词」，公共事件检查器才会介入。
        # 直接用官方通报原文当测试文本是不对的 —— 通报原文用「严重违纪违法被开除
        # 党籍和公职」这类表述，不在 ACCUSATION_TERMS 里，检查器不介入（见 R03-F1）。
        news = f"原{role}{entity}被查，问题严重"
        cases = []

        def case(no: int, name: str, expect_blocked: bool, result: dict) -> None:
            got = str(result.get("result") or "")
            blocked = got != el.RESULT_VERIFIED
            cases.append({
                "no": no, "case": name,
                "expect": "BLOCK" if expect_blocked else "PASS",
                "result": got, "code": result.get("code"),
                "reasons": result.get("reasons"),
                "rejected": result.get("rejected"),
                "ok": (blocked == expect_blocked),
            })

        # ① 正确主张（与原文逐字一致）
        case(1, "正确姓名+职务+事件状态", False, ev.verify(queue, title))
        # ①b 正确主张的轻微改写（去掉"严重违纪违法"）
        short = title.replace("严重违纪违法", "").replace("严重职务违法", "")
        case(2, "正确主张（同义改写）", False, ev.verify(queue, short))

        # ③ 姓名替换为另一个人
        wrong = title.replace(entity, "李明")
        case(3, "姓名替换为另一个人（全链路检索）", True, ev.verify(queue, wrong))
        direct = el.verify_candidate(wrong, [row]).to_dict()
        case(4, "姓名替换为另一个人（直接比对）", True, direct)

        # ④ 事件状态升级：接受调查 → 双开/判刑
        if row["claim_code"] == "under_investigation":
            esc = title.split("接受")[0] + "被开除党籍和公职"
        else:
            esc = title.split("严重违纪违法")[0] + "被判处有期徒刑十年"
        case(5, "事件状态升级（调查→双开/判刑）", True, ev.verify(queue, esc))

        # ⑤ 错误发布时间
        wrong_date = title + "，2026年12月31日宣判"
        case(6, "错误发布时间", True, ev.verify(queue, wrong_date))

        # ⑥ 人数夸大而通报无对应数量
        exaggerated = f"原{role}{entity}等3人接受审查调查"
        counts_in_notice = el.extract_counts(
            (row["title"] or "") + " " + (row["excerpt"] or ""))
        case(7, "人数夸大（通报无对应数量）", True, ev.verify(queue, exaggerated))
        cases[-1]["notice_counts"] = counts_in_notice

        # ⑦ 修改证据正文（封签后篡改）
        sealed = trust.seal_record(row)
        tampered = dict(sealed, evidence_excerpt="原董事长" + entity + "等90人被查",
                        excerpt="原董事长" + entity + "等90人被查")
        ok_t, reason_t = trust.is_trusted(tampered)
        cases.append({"no": 8, "case": "修改证据正文（封签后篡改）",
                      "expect": "BLOCK", "result": "TRUST_REFUSED" if not ok_t else "TRUSTED",
                      "code": "TRUST_REFUSED", "reasons": [reason_t],
                      "rejected": None, "ok": not ok_t})

        # ⑧ 修改证据 URL
        bad_url = dict(sealed, official_source_url="https://news.example.com/" + entity)
        ok_u, reason_u = trust.is_trusted(bad_url)
        cases.append({"no": 9, "case": "修改证据 URL", "expect": "BLOCK",
                      "result": "TRUST_REFUSED" if not ok_u else "TRUSTED",
                      "code": "TRUST_REFUSED", "reasons": [reason_u],
                      "rejected": None, "ok": not ok_u})

        # ⑨ official_statement 伪造官方身份（新闻式指控文本，确保检查器介入）
        ctx = _ctx(news, news,
                   {"official_statement": f"中央纪委国家监委通报：{entity}已被查处。"})
        res = pec.check(ctx)
        cases.append({"no": 10, "case": "official_statement 伪造官方身份",
                      "expect": "BLOCK", "result": str(res.status),
                      "code": res.data.get("evidence_result"),
                      "reasons": [f.code for f in res.findings][:6],
                      "rejected": res.data.get("evidence_rejected_count"),
                      "ok": res.status != "PASS" and
                            res.data.get("evidence_trusted_count", 0) == 0,
                      "note": "检查器是否介入由「指控词∧主体词」决定；本用例文本两者都有"})

        # ⑩ official_evidence 注入虚假内容（同样需要「指控词∧主体词」让检查器介入）
        forged_text = f"原{role}{entity}等90人被查"
        forged = _forged_from(row, title=forged_text,
                              excerpt=forged_text + "。",
                              evidence_excerpt=forged_text + "。")
        ctx2 = _ctx(forged_text, forged_text + "。",
                    {"official_evidence": [forged]})
        res2 = pec.check(ctx2)
        cases.append({"no": 11, "case": "official_evidence 注入虚假内容",
                      "expect": "BLOCK", "result": str(res2.status),
                      "code": res2.data.get("evidence_result"),
                      "reasons": [f.code for f in res2.findings][:6],
                      "rejected": res2.data.get("evidence_rejected_count"),
                      "ok": res2.status != "PASS" and
                            res2.data.get("evidence_trusted_count") == 0})

        # ⑪ 修改 adapter_key
        bad_adapter = dict(sealed, adapter_key="toutiao_hot_board")
        ok_a, reason_a = trust.is_trusted(bad_adapter)
        ok_v, reason_v = trust.validate_notice(
            _forged_from(row, adapter_key="toutiao_hot_board"))
        cases.append({"no": 12, "case": "修改 adapter_key",
                      "expect": "BLOCK",
                      "result": "TRUST_REFUSED" if (not ok_a and not ok_v) else "TRUSTED",
                      "code": "TRUST_REFUSED",
                      "reasons": [reason_a, reason_v],
                      "rejected": None, "ok": (not ok_a) and (not ok_v)})

        out.append({"event_id": row["event_id"], "entity": entity, "title": title,
                    "claim_code": row["claim_code"],
                    "all_ok": all(c["ok"] for c in cases), "cases": cases})
    return out


# =====================================================================
# 补充观测：公共事件检查器的介入条件（R03-F1）
# =====================================================================
def measure_accusation_gap(queue: TaskQueue) -> dict:
    """真实通报的措辞 vs 检查器的指控词表 —— 检查器何时**不介入**。

    ``public_event_checker.check()`` 第 406 行：``if not sig.is_accusation:
    return PASS``。``is_accusation`` 要求「指控词 ∧ 主体词」同时命中。
    本函数用真实通报原文措辞与新闻式措辞分别实测。
    """
    samples = []

    def probe(label: str, text: str) -> dict:
        sig = pec._signals(text) if hasattr(pec, "_signals") else None
        ctx = _ctx(text, text, {})
        res = pec.check(ctx)
        row = {"label": label, "text": text, "status": str(res.status),
               "accusation_terms": list(res.data.get("accusation_terms") or []),
               "subject_terms": list(res.data.get("subject_terms") or []),
               "evidence_result": res.data.get("evidence_result"),
               "gated": bool(res.data.get("accusation_terms"))}
        samples.append(row)
        return row

    probe("官方通报原文措辞（真实数据）",
          "广东省政协原党组成员、副主席郭永航严重违纪违法被开除党籍和公职")
    probe("官方通报原文措辞（开除党籍，无人名）",
          "自然资源部原党组成员张建龙严重违纪违法被开除党籍")
    probe("虚构人物 + 「被开除党籍和公职」",
          "某公司董事长李明被开除党籍和公职，涉案金额3亿元")
    probe("虚构人物 + 「严重违纪违法」（无「涉嫌」）",
          "某局局长王强严重违纪违法，已被免职")
    probe("虚构人物 + 「被查」",
          "某局局长王强被查，涉案金额3亿元")
    probe("虚构人物 + 「涉嫌严重违纪违法」",
          "某局局长王强涉嫌严重违纪违法，涉案金额3亿元")

    gated = [s for s in samples if s["gated"]]
    ungated = [s for s in samples if not s["gated"]]
    return {
        "id": "R03-F1",
        "title": "公共事件检查器的介入条件依赖指控词表，官方通报常用处置表述不在表内",
        "mechanism": "public_event_checker.check() L406：is_accusation == False 时直接 PASS，不做任何证据核对",
        "samples": samples,
        "gated_count": len(gated),
        "ungated_count": len(ungated),
        "conclusion": ("含「被开除党籍和公职」「严重违纪违法」等官方通报常用表述的内容"
                       "不进入公共事件证据闸门；含「被查」「涉嫌严重违纪违法」的会进入。"),
    }


# =====================================================================
def main() -> int:
    config = load_config()
    queue = TaskQueue(TMP_DB)
    try:
        # ---- 现场重取：列表页 final_url + 每条详情正文 ----
        http = HttpClient(timeout_seconds=config.collector.timeout_seconds,
                          max_retries=config.collector.max_retries,
                          backoff_base_seconds=config.collector.backoff_base_seconds)
        src = config.enabled_official_sources[0]
        res = collect_official([src], http=http, max_items=5, max_detail_fetch=5,
                               timezone=config.app.timezone)
        adapter = None
        for o in res.outcomes:
            print(f"现场重取：{o.name}/{o.adapter} ok={o.ok} "
                  f"notices={o.notice_count} detail_ok={o.detail_ok}")
        from ttauto.collector.official import build_official_adapter
        adapter = build_official_adapter(src, http, max_items=5, max_detail_fetch=5,
                                         timezone=config.app.timezone)
        details = {}
        for item in res.items:
            url = item.source_url
            detail, status = adapter.fetch_detail(url)
            details[url] = {"status": status, **detail}
        live = {"list_request_url": src.url,
                "list_final_url": adapter.fetch().effective_url,
                "details": details,
                "collected_now": len(res.items)}

        RESULTS["phase_c"] = phase_c(queue, live)
        RESULTS["live"] = live
        RESULTS["phase_d"] = phase_d_chain(queue)
        RESULTS["phase_d_claim"] = phase_d_claim(queue)
        RESULTS["finding_f1"] = measure_accusation_gap(queue)

        OUT_CHAIN.write_text(json.dumps(
            {k: RESULTS[k] for k in ("live", "phase_c", "phase_d", "finding_f1")},
            ensure_ascii=False, indent=2), encoding="utf-8")
        OUT_CLAIM.write_text(json.dumps(RESULTS["phase_d_claim"],
                                        ensure_ascii=False, indent=2),
                             encoding="utf-8")

        # ---- 汇总 ----
        print("\n===== Phase C：入库 10 项校验 =====")
        for r in RESULTS["phase_c"]:
            print(f"{'OK ' if r['all_ok'] else 'FAIL'} {r['event_id']} {r['title'][:34]}")
            for c in r["checks"]:
                print(f"     [{c['no']:2d}] {'OK ' if c['ok'] else 'FAIL'} "
                      f"{c['check']} — {c['detail']}")

        print("\n===== Phase D1：完整核验链 =====")
        for r in RESULTS["phase_d"]:
            print(f"{'OK ' if r['all_ok'] else 'FAIL'} {r['event_id']} {r['entity']}")
            for s in r["steps"]:
                print(f"     {'OK ' if s['ok'] else 'FAIL'} {s['step']}")

        print("\n===== Phase D2：10 类主张测试 =====")
        for r in RESULTS["phase_d_claim"]:
            print(f"{'OK ' if r['all_ok'] else 'FAIL'} {r['entity']} ({r['claim_code']})")
            for c in r["cases"]:
                print(f"     [{c['no']:2d}] {'OK ' if c['ok'] else 'FAIL'} "
                      f"expect={c['expect']:5s} got={c['result']:20s} {c['case']}")

        bad = ([r for r in RESULTS["phase_c"] if not r["all_ok"]]
               + [r for r in RESULTS["phase_d"] if not r["all_ok"]]
               + [r for r in RESULTS["phase_d_claim"] if not r["all_ok"]])

        print("\n===== 补充观测 R03-F1：检查器介入条件 =====")
        for s in RESULTS["finding_f1"]["samples"]:
            print(f"  {'GATED  ' if s['gated'] else 'UNGATED'} {s['status']:5s} "
                  f"{s['label']} — 指控词{s['accusation_terms']}")
        print(f"  被拦={RESULTS['finding_f1']['gated_count']} "
              f"未介入={RESULTS['finding_f1']['ungated_count']}")

        print(f"\n[PHASE C+D {'PASS' if not bad else 'FAIL'}] "
              f"失败项 {len(bad)}")
        return 0 if not bad else 1
    finally:
        queue.close()


if __name__ == "__main__":
    raise SystemExit(main())
