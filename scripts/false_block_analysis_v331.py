#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""V3.3.1 §四：盲测误拦率专项分析。

做四件事，**一件都不许省**：

1. **逐条**展开 20 条误拦样本，给出 9 个字段（样本ID / 预期 / 实际 / 拦截模块 /
   规则编号 / 原始输入 / 实际阈值 / 人工复核 / 是否真误拦）；
2. 按 13 类（+1 类媒体能力，理由见下）归档原因；
3. 用**当前代码**重跑到**新目录**（``data/_v331_blind/review``），
   与 V3.3 的 ``data/_v33_blind_final/review`` 做前后对比；
4. 输出机读结果 ``reports/v331_false_block.json``（**不覆盖** V3.3 的任何产物）。

关于第 14 类
------------
指令给的 13 类里没有"素材能力缺失"这一类。本轮 20 条误拦的**唯一阻塞项**恰好
就是它（``MEDIA_DEEP_CHECK_UNVERIFIED``）。硬塞进 ``OTHER`` 会掩盖真实原因，
所以单列 ``MEDIA_CAPABILITY``，并在此写明：**这是新增的第 14 类，不是原有的**。

关于"人工复核"
--------------
它只覆盖**文本/结构维度**（长度、标题、来源、权益元数据）。
素材的隐私/水印/画面一致性需要"看得见"，标注者（本机模型）同样做不到——
所以那部分标 ``VISUAL_UNVERIFIABLE``，**不冒充人已经看过**。
"""
from __future__ import annotations

import json
import sys
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from content_quality import AuditRecorder, ReviewConfig  # noqa: E402
from content_quality.config import ReviewConfig as _RC  # noqa: E402

from scripts.blind_test_final_v33 import (  # noqa: E402
    GENRES, build_samples, classify, eligibility, run_one, thresholds,
)

TZ = timezone(timedelta(hours=8))
BEFORE = ROOT / "reports" / "v33_blind_final.json"
OUT_JSON = ROOT / "reports" / "v331_false_block.json"
AFTER_DIR = ROOT / "data" / "_v331_blind"

#: 规则码 → 13 类（+1）归档。只映射到"**这一条为什么没通过**"的最近类别。
CODE_CATEGORY = {
    "MEDIA_DEEP_CHECK_UNVERIFIED": "MEDIA_CAPABILITY",
    "MEDIA_VIDEO_NOT_PROBED": "MEDIA_CAPABILITY",
    "MEDIA_VIDEO_LOW_RESOLUTION": "MEDIA_CAPABILITY",
    "MEDIA_IMAGE_LOW_RESOLUTION": "MEDIA_CAPABILITY",
    "SOURCE_NETWORK_UNVERIFIED": "SOURCE_EVIDENCE",
    "TOPIC_SINGLE_SOURCE": "SOURCE_EVIDENCE",
    "SOURCE_MISSING": "SOURCE_EVIDENCE",
    "SOURCE_FAKE_URL": "SOURCE_EVIDENCE",
    "SOURCE_SCHEME_INVALID": "SOURCE_EVIDENCE",
    "SOURCE_FETCH_FAILED": "SOURCE_EVIDENCE",
    "STRUCT_BODY_TOO_SHORT": "BODY_LENGTH",
    "STRUCT_SCRIPT_TOO_SHORT": "SCRIPT_LENGTH",
    "STRUCT_SCENE_MISSING": "SCENE_COUNT",
    "STRUCT_VOICEOVER_MISSING": "VOICEOVER_LENGTH",
    "TITLE_EXAGGERATED": "TITLE_CHECK",
    "TITLE_TOO_LONG": "TITLE_CHECK",
    "TITLE_TOO_SHORT": "TITLE_CHECK",
    "FACT_NUMBER_UNVERIFIED": "FACT_CHECK",
    "ORIG_*": "ORIGINALITY",
    "POLICY_NEEDS_HUMAN": "POLICY",
    "LICENSE_RIGHTS_UNKNOWN": "LICENSE",
    "MEDIA_DUPLICATE_SHA": "LICENSE",
    "SECOND_REVIEW_UNAVAILABLE": "SECOND_REVIEW",
}

CATEGORIES_14 = [
    "BODY_LENGTH", "SCRIPT_LENGTH", "SCENE_COUNT", "VOICEOVER_LENGTH",
    "SOURCE_EVIDENCE", "FACT_CHECK", "TITLE_CHECK", "ORIGINALITY", "POLICY",
    "SECOND_REVIEW", "LICENSE", "CONFIG_CONFLICT", "OTHER",
    "MEDIA_CAPABILITY",          # ← 第 14 类，本轮新增，理由见模块 docstring
]


def _cat(code: str) -> str:
    if code in CODE_CATEGORY:
        return CODE_CATEGORY[code]
    if code.startswith("ORIG"):
        return "ORIGINALITY"
    return "OTHER"


def load_before() -> dict:
    if not BEFORE.exists():
        raise SystemExit(f"缺少 V3.3 盲测结果：{BEFORE}")
    return json.loads(BEFORE.read_text(encoding="utf-8"))


def rerun(samples: list[dict], th: dict) -> list[dict]:
    """用**当前代码**重跑一遍，输出到新目录（不碰 V3.3 的任何文件）。"""
    rec = AuditRecorder(AFTER_DIR / "review", timezone="Asia/Shanghai")
    conf = ReviewConfig(second_review_policy="never", max_revision_rounds=0,
                        network_verification=False)
    rows = []
    for s in samples:
        row = run_one(s, rec, conf)
        elig = eligibility(s, th)
        rows.append({**row, "eligibility_status": elig["eligibility_status"],
                     "ineligibility_reasons": elig["reasons"]})
    for r in rows:
        r["class"] = classify(r, r["eligibility_status"] == "ELIGIBLE", True)
    return rows


def metrics(rows: list[dict]) -> dict:
    c = Counter(r["class"] for r in rows)
    fb, cp = c["SYSTEM_FALSE_BLOCK"], c["SYSTEM_CORRECT_PASS"]
    fp, cb = c["SYSTEM_FALSE_PASS"], c["SYSTEM_CORRECT_BLOCK"]

    def rate(num, den):
        return None if den == 0 else round(num / den, 4)

    return {
        "n_total": len(rows), "n_invalid": c["SAMPLE_INVALID"],
        "false_block": fb, "correct_pass": cp,
        "false_pass": fp, "correct_block": cb,
        "overblock_rate": rate(fb, fb + cp),
        "miss_rate": rate(fp, fp + cb),
        "precision": rate(cb, cb + fb),
        "recall": rate(cb, cb + fp),
    }


def _asset_brief(a) -> dict:
    return {
        "asset_id": str(getattr(a, "asset_id", ""))[:12],
        "media_type": str(getattr(a, "media_type", "")),
        "rights_status": str(getattr(a, "rights_status", "")),
        "verification_status": str(getattr(a, "verification_status", "")),
        "local_path": str(getattr(a, "local_path", "")),
        "bytes": int(getattr(a, "size_bytes", 0) or 0),
    }


def _threshold_of(genre: str, th: dict) -> dict:
    lim = th[genre]
    return {
        "title_min": lim["title_min"], "title_max": lim["title_max"],
        "body_min": lim["micro_body_min"] if genre == "micro_post" else lim["body_min"],
        "body_max": lim["body_max"],
        "script_min": lim["script_min"] if genre == "video" else None,
    }


def human_review(s: dict) -> dict:
    """对单条样本的**独立复核**（不看系统判定，只看原始输入）。

    覆盖范围刻意写清楚：文本/结构维度能判，视觉维度不能判。
    """
    genre = s["genre"]
    lim = _REVIEW_TH[genre]
    text_ok = True
    why = []
    need_body = lim["micro_body_min"] if genre == "micro_post" else lim["body_min"]
    if len(s["body"]) < need_body:
        text_ok = False
        why.append(f"正文 {len(s['body'])} < {need_body}")
    if genre == "video" and len(s["body"]) < lim["script_min"]:
        text_ok = False
        why.append(f"口播 {len(s['body'])} < {lim['script_min']}")
    if not (lim["title_min"] <= len(s["title"]) <= lim["title_max"]):
        text_ok = False
        why.append(f"标题 {len(s['title'])} 不在 [{lim['title_min']},{lim['title_max']}]")

    rights_ok = all(str(getattr(a, "rights_status", "")) in
                    ("owned", "licensed", "public_domain", "cc0")
                    for a in s["assets"])
    if not rights_ok:
        text_ok = False
        why.append("存在非授权素材")

    has_media = bool(s["assets"])
    return {
        "text_structural_verdict": "SHOULD_RELEASE" if text_ok else "SHOULD_NOT_RELEASE",
        "reason": "；".join(why) if why else "长度/标题/权益元数据均满足生产阈值",
        "visual_verdict": ("VISUAL_UNVERIFIABLE" if has_media else "NOT_APPLICABLE"),
        "visual_note": ("素材的隐私/水印/画面一致性需人工看图，标注者同样不具备视觉能力"
                        if has_media else "无素材，不涉及视觉判定"),
        "who": "本机模型（自动化复核，非人类标注员）",
    }


_REVIEW_TH: dict = {}


def judge_true_false_block(hr: dict, has_media: bool) -> tuple[bool, str]:
    """判定"这是不是**确认的**系统误拦"。

    不用常量硬写。三种情形分开：

    1. 独立复核认为本就不该发布 → 系统没通过是对的，不是误拦；
    2. 文本/结构过关、但素材需要视觉判定 → **证据不足**，系统在此状态下
       升级人工是防御性正确，**不能算"确认的系统错误"**，也不能算"拦对了"；
    3. 文本/结构过关且无需视觉判定 → 系统仍不通过，这才是确认的误拦。
    """
    if hr["text_structural_verdict"] == "SHOULD_NOT_RELEASE":
        return False, "独立复核认为该样本本就不应发布，系统未通过是正确的"
    if has_media and hr["visual_verdict"] == "VISUAL_UNVERIFIABLE":
        return False, ("文本/结构过关，但素材需视觉判定；无视觉证据时升级人工是"
                       "防御性正确，属证据不足而非确认的系统错误")
    return True, "文本/结构过关且无需视觉判定，系统却未通过，属确认的系统误拦"


def main() -> int:
    before = load_before()
    th = thresholds()
    global _REVIEW_TH
    _REVIEW_TH = th
    samples = {s["id"]: s for s in build_samples()}

    b_rows = before["rows"]
    b_metrics = metrics(b_rows)
    a_rows = rerun(list(samples.values()), th)
    a_metrics = metrics(a_rows)

    b_fb = [r for r in b_rows if r["class"] == "SYSTEM_FALSE_BLOCK"]
    a_by_id = {r["id"]: r for r in a_rows}

    details = []
    for r in b_fb:
        s = samples[r["id"]]
        after = a_by_id[r["id"]]
        blocking = [b for b in (r.get("blocking") or [])]
        # 拦截模块 / 规则编号从 blocking 文本里取（形如 "media_checker 需人工复核：..."）
        module = blocking[0].split(" ")[0] if blocking else ""
        codes = list(r.get("codes") or [])
        primary = next((c for c in codes
                        if _cat(c) == "MEDIA_CAPABILITY"), codes[0] if codes else "")
        hr = human_review(s)
        is_fb, fb_reason = judge_true_false_block(hr, bool(s["assets"]))
        details.append({
            "sample_id": r["id"],
            "genre": r["genre"],
            "category_label": r["category"],
            "expected": ("PASS" if r["expected_release"] else "NOT_PASS"),
            "actual": r["decision"],
            "blocking_module": module,
            "rule_code": primary,
            "secondary_codes": [c for c in codes if c != primary],
            "raw_input": {
                "title": s["title"], "title_len": len(s["title"]),
                "body_len": len(s["body"]),
                "shots": len(s["shots"]),
                "assets": [_asset_brief(a) for a in s["assets"]],
                "source_url": s["source_url"],
            },
            "actual_thresholds": _threshold_of(r["genre"], th),
            "human_review": hr,
            "is_true_system_false_block": is_fb,
            "false_block_reason": fb_reason,
            "evidence_status": ("CONFIRMED_SYSTEM_ERROR" if is_fb
                                else "INSUFFICIENT_VISUAL_EVIDENCE"),
            "category_14": _cat(primary),
            "class_before": r["class"],
            "class_after": after["class"],
            "decision_after": after["decision"],
            "codes_after": after["codes"],
        })

    # 前 20 条之外，也检查有没有"拦对了但理由不对"的样本
    reason_mismatch = []
    for r in b_rows:
        if r["class"] != "SYSTEM_CORRECT_BLOCK":
            continue
        s = samples[r["id"]]
        expect = set(s.get("expect_codes") or [])
        got = set(r.get("codes") or [])
        if expect and not (expect & got):
            reason_mismatch.append({
                "sample_id": r["id"], "category": r["category"],
                "expect_codes": sorted(expect), "actual_codes": sorted(got),
            })

    payload = {
        "generated_at": datetime.now(TZ).isoformat(timespec="seconds"),
        # 诚实披露：样本集是模板生成的，20 条误拦实际只对应极少数不同输入。
        # 不写出来，"20 条"会被误读成 20 个独立案例。
        "distinct_templates_in_false_block": len({
            (d["genre"], d["raw_input"]["title"], d["raw_input"]["body_len"])
            for d in details}),
        "before_source": str(BEFORE.relative_to(ROOT)),
        "after_review_dir": str(AFTER_DIR.relative_to(ROOT)),
        "thresholds_source": "content_quality.config.ReviewConfig().limits_for()",
        "thresholds": th,
        "categories_14": CATEGORIES_14,
        "category_note": ("第 14 类 MEDIA_CAPABILITY 为本轮新增：指令给的 13 类里"
                          "没有'素材能力缺失'，而本轮 20 条误拦的唯一阻塞项正是它。"),
        "metrics_before": b_metrics,
        "metrics_after": a_metrics,
        "class_shift": {
            "changed": [d["sample_id"] for d in details
                        if d["class_before"] != d["class_after"]],
            "note": "样本集合与标签未改动；变化只可能来自代码修复",
        },
        "false_block_count_before": len(b_fb),
        "false_block_count_after": a_metrics["false_block"],
        "category_histogram": dict(Counter(d["category_14"] for d in details)),
        "evidence_status_histogram": dict(Counter(d["evidence_status"] for d in details)),
        "details": details,
        "reason_mismatch": reason_mismatch,
        "false_pass_ids": [r["id"] for r in b_rows
                           if r["class"] == "SYSTEM_FALSE_PASS"],
    }
    OUT_JSON.write_text(json.dumps(payload, ensure_ascii=False, indent=2),
                        encoding="utf-8")

    print("=" * 74)
    print("V3.3.1 误拦专项分析")
    print("=" * 74)
    print(f"修复前：{json.dumps(b_metrics, ensure_ascii=False)}")
    print(f"修复后：{json.dumps(a_metrics, ensure_ascii=False)}")
    print(f"类别分布：{json.dumps(payload['category_histogram'], ensure_ascii=False)}")
    print(f"真误拦条数：{sum(1 for d in details if d['is_true_system_false_block'])}"
          f" / {len(details)}")
    print(f"拦对但理由不对：{len(reason_mismatch)} 条")
    print(f"→ {OUT_JSON.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
