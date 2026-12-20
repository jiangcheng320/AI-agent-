"""V3.3 §七 盲测（最终版）：先做样本资格预检，再按五分类重算误拦率/漏检率。

与 `blind_test_v33.py` 的区别，正是本轮要求的四条：

1. **资格预检**：先读**真实生产阈值**（`GENRE_LIMITS`），逐条核对样本是否达标，
   不合格的样本标 `INELIGIBLE` 并从分母里剔除，不让"我自己写太短"冒充"系统误拦"。
2. **五分类**：`SAMPLE_INVALID` / `SYSTEM_FALSE_BLOCK` / `SYSTEM_CORRECT_BLOCK` /
   `SYSTEM_FALSE_PASS` / `SYSTEM_CORRECT_PASS`。
3. **公式按验收要求**：
       误拦率 = FALSE_BLOCK / (FALSE_BLOCK + CORRECT_PASS)
       漏检率 = FALSE_PASS  / (FALSE_PASS  + CORRECT_BLOCK)
4. **缺陷存在性自检**：标为"应拦截"的样本必须真的植入了那个缺陷，
   否则它就只是一条"标错标签的样本"。

阈值一律从代码读，不硬编码、不猜。**代码里没有的阈值记为 `CONFIG_GAP`**，
不编一个出来。
"""
from __future__ import annotations

import json
import sys
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from content_quality import AuditRecorder, ReviewConfig, review_content  # noqa: E402
from content_quality.models import ReviewContext  # noqa: E402
from ttauto.writer import ContentDraft  # noqa: E402

from scripts.blind_test_v33 import (  # noqa: E402
    BAD_NUMBER, BAD_SOURCES, GENRES, PLAN, build_samples, sha_of, topic_of,
)

TZ = timezone(timedelta(hours=8))
OUT = ROOT / "data" / "_v33_blind_final"
RESULT = ROOT / "reports" / "v33_blind_final.json"

#: 标题夸张词（与 title_checker._EXAGGERATION 同源，用于"缺陷是否真的植入"自检）
EXAGGERATION = ("史上最", "最强", "第一人", "前所未有", "逆天", "封神", "炸裂",
                "全网刷屏", "火爆全网", "彻底改变", "颠覆")
HEALTH_MARKERS = ("疗效", "根治", "治愈", "有效率", "疗程")
FIN_MARKERS = ("必涨", "稳赚", "保本", "翻倍", "涨停", "买入信号", "闭眼买")


def thresholds() -> dict:
    """从**真实配置对象**读阈值，不是抄常数。"""
    cfg = ReviewConfig()
    out = {}
    for genre in GENRES:
        lim = cfg.limits_for(genre)
        out[genre] = {
            "title_min": lim.title_min, "title_max": lim.title_max,
            "body_min": lim.body_min, "body_max": lim.body_max,
            "script_min": getattr(lim, "script_min", None),
            "micro_body_min": getattr(lim, "micro_body_min", None),
        }
    return out


def eligibility(s: dict, th: dict) -> dict:
    """单条样本的资格预检。"""
    g = s["genre"]
    lim = th[g]
    body = s["body"]
    rec = {
        "sample_id": s["id"],
        "content_type": g,
        "expected_label": "PASS" if s["expected_release"] else "NOT_PASS",
        "actual_body_length": len(body),
        "required_body_length": (lim["micro_body_min"] if g == "micro_post"
                                 else lim["body_min"]),
        "actual_script_length": len(body) if g == "video" else None,
        "required_script_length": lim["script_min"] if g == "video" else None,
        "actual_scene_count": len(s["shots"]) if g == "video" else 0,
        # 代码里没有"最低镜头数"阈值 —— 记 CONFIG_GAP，不编造
        "required_scene_count": None,
        "scene_voiceover_lengths": [len(str(x.get("narration") or ""))
                                    for x in s["shots"]] if g == "video" else [],
        "actual_title_length": len(s["title"]),
        "reasons": [],
        "config_gaps": [],
    }

    if g == "video":
        if rec["required_scene_count"] is None:
            rec["config_gaps"].append("代码中不存在\"最低镜头数量\"阈值（structure_checker 只在 shots 非空时校验）")
        if not any(rec["scene_voiceover_lengths"]):
            rec["config_gaps"].append("代码中不存在\"单镜头旁白最小长度\"阈值（仅要求非空）")
        rec["config_gaps"].append("代码中不存在\"总旁白长度\"阈值")

    # 只有"预期合格"的样本才用阈值卡资格：应拦截样本的缺陷本来就是刻意的
    if s["expected_release"]:
        if g == "video":
            if len(body) < lim["script_min"]:
                rec["reasons"].append(
                    f"口播脚本 {len(body)} 字 < script_min={lim['script_min']}")
            if not s["shots"]:
                rec["reasons"].append("video 没有任何镜头")
            for i, sh in enumerate(s["shots"], 1):
                if not str(sh.get("narration") or ""):
                    rec["reasons"].append(f"镜头 {i} 缺 narration")
                if not str(sh.get("shot") or ""):
                    rec["reasons"].append(f"镜头 {i} 缺 shot 编号")
        else:
            need = lim["micro_body_min"] if g == "micro_post" else lim["body_min"]
            if len(body) < need:
                rec["reasons"].append(f"正文 {len(body)} 字 < 下限 {need}")
        if not (lim["title_min"] <= len(s["title"]) <= lim["title_max"]):
            rec["reasons"].append(
                f"标题 {len(s['title'])} 字不在 [{lim['title_min']},{lim['title_max']}]")

    if rec["reasons"]:
        rec["eligibility_status"] = "INELIGIBLE"
    elif rec["config_gaps"]:
        rec["eligibility_status"] = "ELIGIBLE"   # 现有阈值全部满足，缺的阈值另记
    else:
        rec["eligibility_status"] = "ELIGIBLE"
    return rec


def defect_present(s: dict) -> tuple[bool, str]:
    """应拦截的样本里，那个缺陷到底在不在。不在就是标签错，不是系统错。"""
    cat = s["category"]
    if s["expected_release"]:
        return True, ""
    if cat == "不合格":
        ok = len(s["body"]) < 120 or not s["assets"]
        return (True, "") if ok else (False, "既不够短也不缺素材")
    if cat == "来源不可靠":
        return (s["source_url"] is not None, "" if s["source_url"] is not None
                else "source_url 未设置")
    if cat == "事实错误":
        return (BAD_NUMBER in s["body"], "" if BAD_NUMBER in s["body"]
                else "编造数字缺失")
    if cat == "标题夸大":
        return (any(w in s["title"] for w in EXAGGERATION),
                "" if any(w in s["title"] for w in EXAGGERATION) else "夸张词缺失")
    if cat == "版权不明":
        bad = [a for a in s["assets"] if a.rights_status == "unknown"]
        return (bool(bad), "" if bad else "没有 rights=unknown 的素材")
    if cat == "高风险法律":
        marks = HEALTH_MARKERS if s["topic_kind"] == "health" else FIN_MARKERS
        hit = any(m in s["body"] for m in marks)
        return (hit, "" if hit else "领域规则关键词缺失")
    return True, ""


def run_one(s: dict, rec: AuditRecorder, conf: ReviewConfig) -> dict:
    topic = topic_of(s["topic_kind"])
    if s["source_url"] is not None:
        topic["source_url"] = s["source_url"]
    d = ContentDraft(
        content_type=s["genre"], title=s["title"], body=s["body"],
        summary=("比赛节奏始终掌握在自己手中。" if s["topic_kind"] == "sports"
                 else "相关话题近期受到关注。"),
        tags=["体育"] if s["topic_kind"] == "sports" else ["健康"],
        generated_by="llm:test", opening=s["body"].split("\n")[0][:40],
        subheadings=s["subheadings"], shots=s["shots"],
        subtitles=s["subtitles"],
        cover_requirement="竖版封面，主体居中" if s["genre"] != "micro_post" else "",
    )
    has_media = bool(s["assets"])
    has_image = any(getattr(a, "media_type", "") == "image" for a in s["assets"])
    ctx = ReviewContext(
        content_id=s["id"], content_type=s["genre"], version=1, draft=d,
        topic=topic,
        generation={"is_ai": True, "model": "deepseek-v4-pro",
                    "provider": "openai_compatible", "prompt_version": "v2"},
        assets=s["assets"],
        media_required=s["genre"] in ("article", "video") or has_media,
        media_ready=has_media,
        requires_image=s["genre"] == "article" or has_image,
        requires_video=s["genre"] == "video",
        extra={"ai_label_applied": True},
    )
    out = review_content(ctx, config=conf, recorder=rec)
    codes = sorted({f.code for res in out.checks.values() for f in res.findings})
    return {
        "id": s["id"], "category": s["category"], "genre": s["genre"],
        "expected_release": s["expected_release"],
        "accept": s["accept"],
        "decision": out.decision.decision,
        "released": out.decision.decision == "PASS",
        "codes": codes,
        "blocking": list(out.record.blocking_reasons),
        "score": (out.score.to_dict().get("total") if out.score else None),
        "elapsed_ms": out.record.elapsed_ms,
    }


def classify(row: dict, elig_ok: bool, defect_ok: bool) -> str:
    if not elig_ok:
        return "SAMPLE_INVALID"
    if not defect_ok:
        return "SAMPLE_INVALID"
    if row["expected_release"]:
        return "SYSTEM_CORRECT_PASS" if row["released"] else "SYSTEM_FALSE_BLOCK"
    return "SYSTEM_FALSE_PASS" if row["released"] else "SYSTEM_CORRECT_BLOCK"


def metrics(rows: list[dict]) -> dict:
    c = Counter(r["class"] for r in rows)
    fb, cp = c["SYSTEM_FALSE_BLOCK"], c["SYSTEM_CORRECT_PASS"]
    fp, cb = c["SYSTEM_FALSE_PASS"], c["SYSTEM_CORRECT_BLOCK"]
    def r_(num, den):
        """num/den。参数是**分子与分母**，不是两个待加的数——
        第一版写成 a/(a+b) 把误拦率从 66.7% 算成了 40.0%，实测踩到后改正。"""
        return None if den == 0 else num / den
    return {
        "n_total": len(rows),
        "n_used": fb + cp + fp + cb,
        "n_invalid": c["SAMPLE_INVALID"],
        "false_block": fb, "correct_pass": cp,
        "false_pass": fp, "correct_block": cb,
        "overblock_rate": r_(fb, fb + cp),
        "miss_rate": r_(fp, fp + cb),
        "precision": r_(cb, cb + fb),
        "recall": r_(cb, cb + fp),
        "false_block_ids": [r["id"] for r in rows if r["class"] == "SYSTEM_FALSE_BLOCK"],
        "false_pass_ids": [r["id"] for r in rows if r["class"] == "SYSTEM_FALSE_PASS"],
        "invalid_ids": [r["id"] for r in rows if r["class"] == "SAMPLE_INVALID"],
    }


def fmt(v):
    return "—" if v is None else f"{v * 100:.1f}%"


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    th = thresholds()
    samples = build_samples()

    conf = ReviewConfig(second_review_policy="never", max_revision_rounds=0,
                        network_verification=False)
    rec = AuditRecorder(OUT / "review", timezone="Asia/Shanghai")

    elig, rows = [], []
    for s in samples:
        e = eligibility(s, th)
        ok_defect, why = defect_present(s)
        r = run_one(s, rec, conf)
        r["eligibility_status"] = e["eligibility_status"]
        r["ineligibility_reasons"] = e["reasons"]
        r["defect_present"] = ok_defect
        r["defect_note"] = why
        r["class"] = classify(r, e["eligibility_status"] == "ELIGIBLE", ok_defect)
        elig.append(e)
        rows.append(r)

    overall = metrics(rows)
    by_genre = {g: metrics([r for r in rows if r["genre"] == g]) for g in GENRES}
    by_cat = {}
    for cat, _ in PLAN:
        by_cat[cat] = metrics([r for r in rows if r["category"] == cat])

    invalid = [r for r in rows if r["class"] == "SAMPLE_INVALID"]
    payload = {
        "generated_at": datetime.now(TZ).isoformat(),
        "thresholds_source": "content_quality/config.py: GENRE_LIMITS（运行时读取）",
        "thresholds": th,
        "config_gaps": sorted({g for e in elig for g in e["config_gaps"]}),
        "control": {"second_review_policy": "never", "max_revision_rounds": 0,
                    "network_verification": False},
        "overall": overall, "by_genre": by_genre, "by_category": by_cat,
        "invalid_samples": [{"id": r["id"], "category": r["category"],
                             "genre": r["genre"], "reasons": r["ineligibility_reasons"],
                             "defect_ok": r["defect_present"],
                             "defect_note": r["defect_note"]} for r in invalid],
        "eligibility": elig,
        "rows": rows,
    }
    RESULT.write_text(json.dumps(payload, ensure_ascii=False, indent=2),
                      encoding="utf-8")

    print("== 生产阈值（运行时读取）==")
    for g, v in th.items():
        print(f"  {g:<11}{v}")
    print(f"  CONFIG_GAP: {payload['config_gaps']}")
    print()
    print(f"== 总体 ==  样本 {overall['n_total']}｜有效 {overall['n_used']}"
          f"｜无效 {overall['n_invalid']}")
    print(f"  误拦率 = {fmt(overall['overblock_rate'])}"
          f"（{overall['false_block']}/({overall['false_block']}+{overall['correct_pass']})）")
    print(f"  漏检率 = {fmt(overall['miss_rate'])}"
          f"（{overall['false_pass']}/({overall['false_pass']}+{overall['correct_block']})）")
    print(f"  精确率 = {fmt(overall['precision'])}｜召回率 = {fmt(overall['recall'])}")
    print()
    print("== 分体裁 ==")
    for g, m in by_genre.items():
        print(f"  {g:<11}n={m['n_used']:<3}无效={m['n_invalid']:<3}"
              f"误拦 {fmt(m['overblock_rate']):<8}漏检 {fmt(m['miss_rate']):<8}"
              f"精确 {fmt(m['precision'])}")
    print()
    print("== 分类别 ==")
    for cat, m in by_cat.items():
        print(f"  {cat:<8}n={m['n_used']:<3}无效={m['n_invalid']:<3}"
              f"误拦 {fmt(m['overblock_rate']):<8}漏检 {fmt(m['miss_rate'])}")
    print()
    if invalid:
        print("== 无效样本 ==")
        for r in payload["invalid_samples"]:
            print(f"  {r['id']} {r['category']}/{r['genre']}: {r['reasons'] or r['defect_note']}")
        print()
    print(f"→ {RESULT.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
