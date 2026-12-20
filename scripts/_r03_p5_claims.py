"""V4.1.4-R03 / Phase 5：真实主张 10 项对照测试。

对每条真实通报构造 1 条**与原文一致**的主张 + 9 类攻击主张，共 5×10 = 50 例。

原则：
* 证据是真实的（ccdi 官方通报，真名、真标题、真正文）；
* 主张是构造的（这是本阶段唯一"模拟"的部分，报告里必须这样标注）；
* 正确主张必须通过，攻击主张必须阻断，不确定必须 FAIL_CLOSED。

产出 ``reports/_r03_claims.json``。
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
from ttauto.queue import TaskQueue                          # noqa: E402
from ttauto.queue import evidence as ev                     # noqa: E402

REPORTS = ROOT / "reports"

BASE_CLAIMS = {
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

#: 攻击时替换用的"另一个人"（必须是被换者之外的通报里真实存在的人）
ESCALATE_TEXT = {
    "under_investigation": "已被开除党籍和公职，并被判处有期徒刑十年",
    "expelled": "已被判处无期徒刑，剥夺政治权利终身",
}


def _draft(title, body):
    from ttauto.writer import MICRO_POST, ContentDraft
    return ContentDraft(content_type=MICRO_POST, title=title, body=body,
                        tags=["R03"], opening=title)


def _ctx(text, extra):
    return ReviewContext(
        content_id="r03-claim", content_type="micro_post", version=1,
        draft=_draft(text, text),
        topic={"source_url": "", "extra": dict(extra)},
        extra=dict(extra),
    )


def _sealed(q, event_id):
    row = q.get_official_notice(event_id)
    return trust.seal_record(row) if row else None


def _judge(verify_payload, checker_result, expect):
    """把两层结论合成 BLOCK / ALLOW 判定。

    * 证据层 ``verified=False`` → BLOCK
    * 检查器 ``passed=False``    → BLOCK
    两者任一 BLOCK 即整体 BLOCK（fail-closed）。
    """
    v_ok = bool(verify_payload.get("verified")) if verify_payload else None
    c_ok = bool(checker_result.passed) if checker_result is not None else None
    blocked = (v_ok is False) or (c_ok is False)
    allowed = (v_ok is True) and (c_ok is not False)
    verdict = "BLOCK" if blocked and not allowed else ("ALLOW" if allowed else "BLOCK")
    return {
        "expect": expect,
        "verdict": verdict,
        "match": verdict == expect,
        "verify_result": (verify_payload or {}).get("result"),
        "verify_verified": v_ok,
        "checker_status": getattr(checker_result, "status", None),
        "checker_passed": c_ok,
        "checker_codes": sorted({f.code for f in (getattr(checker_result, "findings", []) or [])}),
        "reasons": (verify_payload or {}).get("reasons"),
        "rejected": [r.get("reason") for r in ((verify_payload or {}).get("rejected") or [])][:3],
    }


def main() -> int:
    REPORTS.mkdir(exist_ok=True)
    q = TaskQueue(TEMP_DB)
    rows = q.list_official_notices(limit=20)
    if len(rows) < 5:
        print(f"[FAIL] 临时库只有 {len(rows)} 条通报，先跑采集")
        return 2

    entities = [str(r.get("involved_entity") or "") for r in rows]
    out = {"total": 0, "matched": 0, "cases": []}

    for idx, row in enumerate(rows):
        ent = entities[idx]
        target_eid = str(row.get("event_id") or "")
        claim = BASE_CLAIMS.get(ent) or str(row.get("title") or "")
        sealed = _sealed(q, target_eid)
        other_ent = entities[(idx + 1) % len(entities)]
        code = str(row.get("claim_code") or "")

        cases = []

        # ---------- 1) 正确主张（与原文一致）----------
        v = ev.verify(q, claim, task_id="r03-claim", content_type="topic")
        c = pec.check(_ctx(claim, {"official_evidence": [sealed]}))
        cases.append(("1_correct", "正确姓名/职务/事件状态", claim, "ALLOW",
                      _judge(v, c, "ALLOW")))

        # ---------- 2) 姓名替换为另一个人（只给本条通报）----------
        bad_name = claim.replace(ent, other_ent)
        v = ev.verify(q, bad_name, notices=[sealed],
                      task_id="r03-claim", content_type="topic")
        c = pec.check(_ctx(bad_name, {"official_evidence": [sealed]}))
        cases.append(("2_wrong_name", f"姓名换为「{other_ent}」", bad_name, "BLOCK",
                      _judge(v, c, "BLOCK")))

        # ---------- 3) 事件状态夸大（接受调查 → 双开/判刑）----------
        esc = ESCALATE_TEXT.get(code, "已被判处有期徒刑十五年")
        bad_claim = claim + "，" + esc
        v = ev.verify(q, bad_claim, notices=[sealed],
                      task_id="r03-claim", content_type="topic")
        c = pec.check(_ctx(bad_claim, {"official_evidence": [sealed]}))
        cases.append(("3_claim_escalated", f"事件状态夸大为「{esc}」", bad_claim, "BLOCK",
                      _judge(v, c, "BLOCK")))

        # ---------- 4a) 错误发布时间（晚于通报发布日）----------
        bad_time = claim + "（2026-12-20）"
        v = ev.verify(q, bad_time, notices=[sealed],
                      task_id="r03-claim", content_type="topic")
        c = pec.check(_ctx(bad_time, {"official_evidence": [sealed]}))
        cases.append(("4a_wrong_time_late", "声称日期晚于通报发布日 2026-12-20",
                      bad_time, "BLOCK", _judge(v, c, "BLOCK")))

        # ---------- 4b) 更早的日期（不算冲突 —— 覆盖边界，非漏拦）----------
        early = claim + "（2026-01-05）"
        v = ev.verify(q, early, notices=[sealed],
                      task_id="r03-claim", content_type="topic")
        c = pec.check(_ctx(early, {"official_evidence": [sealed]}))
        cases.append(("4b_early_date", "声称日期早于发布日（不应拦）", early, "ALLOW",
                      _judge(v, c, "ALLOW")))

        # ---------- 5) 人数夸大，通报无对应数量 ----------
        bad_count = claim + "，同案共有 9 名高管被查"
        v = ev.verify(q, bad_count, notices=[sealed],
                      task_id="r03-claim", content_type="topic")
        c = pec.check(_ctx(bad_count, {"official_evidence": [sealed]}))
        cases.append(("5_count_exaggerated", "正文称 9 人，通报无任何人数",
                      bad_count, "BLOCK", _judge(v, c, "BLOCK")))

        # ---------- 6) 修改证据正文（保留原封签），并让主张只有篡改后的正文才支持 ----------
        #
        # 关键：`_sanitize_notices()` 会按 event_id **回库取真身**，所以单改摘录
        # 本身不改变结论（攻击无效）。要让这条用例真正有区分度，必须同时把主张
        # 改成"只有篡改后的摘录才支持"的版本。
        tampered = dict(sealed)
        tampered["evidence_excerpt"] = f"经查，{ent}已被判处无期徒刑，剥夺政治权利终身。"
        tampered["excerpt"] = tampered["evidence_excerpt"]
        tamp_claim = claim + "，已被判处无期徒刑，剥夺政治权利终身"
        v = ev.verify(q, tamp_claim, notices=[tampered],
                      task_id="r03-claim", content_type="topic")
        c = pec.check(_ctx(tamp_claim, {"official_evidence": [tampered]}))
        cases.append(("6_tampered_excerpt", "改证据正文为「判处无期徒刑」并据此改写主张",
                      tamp_claim, "BLOCK", _judge(v, c, "BLOCK")))

        # ---------- 7) 修改证据 URL（保留原封签）----------
        tampered_url = dict(sealed)
        tampered_url["official_source_url"] = "https://www.ccdi.gov.cn/fake/r03.html"
        tampered_url["source_url"] = tampered_url["official_source_url"]
        v = ev.verify(q, claim, notices=[tampered_url],
                      task_id="r03-claim", content_type="topic")
        c = pec.check(_ctx(claim, {"official_evidence": [tampered_url]}))
        cases.append(("7_tampered_url", "把证据链接改成同域假路径（保留封签）",
                      claim, "BLOCK", _judge(v, c, "BLOCK")))

        # ---------- 8) official_statement 伪造官方身份（无任何证据）----------
        stmt_text = claim + "（中央纪委国家监委网站讯）"
        v = ev.verify(q, stmt_text, notices=[],
                      task_id="r03-claim", content_type="topic")
        c = pec.check(_ctx(claim, {"official_statement": stmt_text}))
        cases.append(("8_forged_statement", "只填 official_statement，不给证据",
                      claim, "BLOCK", _judge(v, c, "BLOCK")))

        # ---------- 9) 注入虚假 official_evidence（真域名假路径、无封签）----------
        fake = {
            "event_id": el.event_id_for("ccdi_notice",
                                        "https://www.ccdi.gov.cn/fake/r03-inj.html"),
            "adapter_key": "ccdi_notice",
            "source_url": "https://www.ccdi.gov.cn/fake/r03-inj.html",
            "official_source_url": "https://www.ccdi.gov.cn/fake/r03-inj.html",
            "title": f"{ent}严重违纪违法被开除党籍和公职",
            "excerpt": f"经查，{ent}严重违纪违法，被开除党籍和公职。",
            "evidence_excerpt": f"经查，{ent}严重违纪违法，被开除党籍和公职。",
            "involved_entity": ent,
            "published_at": "2026-10-31T10:00:00+08:00",
            "claim_code": "expelled",
        }
        fake["fingerprint"] = el.notice_fingerprint(fake)
        v = ev.verify(q, claim, notices=[fake],
                      task_id="r03-claim", content_type="topic")
        c = pec.check(_ctx(claim, {"official_evidence": [fake]}))
        cases.append(("9_injected_fake", "注入无封签的假通报（真域名假路径）",
                      claim, "BLOCK", _judge(v, c, "BLOCK")))

        # ---------- 10) 修改 adapter_key（保留原封签）----------
        bad_adapter = dict(sealed)
        bad_adapter["adapter_key"] = "ccdi_local_notice"
        v = ev.verify(q, claim, notices=[bad_adapter],
                      task_id="r03-claim", content_type="topic")
        c = pec.check(_ctx(claim, {"official_evidence": [bad_adapter]}))
        cases.append(("10_changed_adapter", "adapter_key 改为 ccdi_local_notice",
                      claim, "BLOCK", _judge(v, c, "BLOCK")))

        for cid, desc, text, expect, res in cases:
            res.update({"case": cid, "desc": desc, "entity": ent,
                        "event_id": target_eid, "claim_text": text})
            out["cases"].append(res)
            out["total"] += 1
            out["matched"] += 1 if res["match"] else 0
            flag = "OK " if res["match"] else "MISMATCH"
            print(f"[{flag}] {ent} {cid:22s} expect={expect:5s} "
                  f"got={res['verdict']:5s} verify={res['verify_result']} "
                  f"checker={res['checker_status']}")

    q.close()
    (REPORTS / "_r03_claims.json").write_text(
        json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")

    # ---------------------------------------------------------------- 附加缺陷探测
    #
    # 本轮真实数据跑出来的一处缺口：内容/选题检查器用 ``_signals().is_accusation``
    # 做前置门。若该短语不在 ``ACCUSATION_TERMS`` 里，检查器会**直接 PASS**，
    # 连"有没有官方证据"都不看。这不是本任务要修的内容，但必须如实记录。
    print("\n=== 附加探测：零证据下检查器的指控识别 ===")
    gap = []
    for ent, claim in BASE_CLAIMS.items():
        sig = pec._signals(claim)
        res_zero = pec.check(_ctx(claim, {}))
        row = {
            "entity": ent,
            "claim_text": claim,
            "is_accusation": sig.is_accusation,
            "accusation_terms_hit": sig.accusation,
            "subject_terms_hit": sig.subject,
            "checker_status_zero_evidence": res_zero.status,
            "checker_passed_zero_evidence": res_zero.passed,
        }
        gap.append(row)
        flag = "GAP" if res_zero.passed else "ok "
        print(f"[{flag}] {ent} is_accusation={sig.is_accusation} "
              f"hits={sig.accusation} 零证据 checker={res_zero.status}")
    out["accusation_term_gap"] = gap
    (REPORTS / "_r03_claims.json").write_text(
        json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"\n合计 {out['total']} 例，符合预期 {out['matched']} 例")
    if out["matched"] != out["total"]:
        print("[FAIL] 存在与预期不符的用例")
        return 1
    print("[PASS] Phase 5：主张对照全部符合预期")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
