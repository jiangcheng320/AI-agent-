"""V4.1.4-R03.1 / F-R03-01 修复前-后对照探针（只读，纯内存）。

用法：
    python scripts/_r031_probe.py --tag before
    python scripts/_r031_probe.py --tag after

只做两件事：
1. 把 R03 已证实的四个零证据攻击标题 + 新增对照用例喂给
   ``public_event_checker.assess_topic``，记录是否产生拦截 finding；
2. 记录 ``_signals`` 层面的结构化识别结果（指控词 / 主体 / 事件状态）。

**不建库、不写库、不联网、不发布。** 输出写到 reports/_r031_probe_<tag>.json。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from content_quality import public_event_checker as pec  # noqa: E402

#: R03 真实通报（只读归档副本里的原文，不改写）
REAL = {
    "郭永航": "广东省政协原党组成员、副主席郭永航严重违纪违法被开除党籍和公职",
    "傅成玉": "原中国石油化工集团公司党组书记、董事长傅成玉接受中央纪委国家监委纪律审查和监察调查",
    "夏林茂": "北京市委常委、副市长夏林茂接受中央纪委国家监委纪律审查和监察调查",
    "张建龙": "自然资源部原党组成员，国家林草局原党组书记、局长张建龙严重违纪违法被开除党籍",
    "黄日波": "广西壮族自治区政协原副主席黄日波接受国家监委监察调查",
}

#: 用例。``expect`` 是修复后的**目标**行为，仅作为报告对照列，不参与判定。
CASES = [
    ("A", "零证据｜已处分表述（R03 原始失败用例）",
     "广东省政协原党组成员、副主席郭永航严重违纪违法，被开除党籍和公职", "BLOCK"),
    ("B", "零证据｜已处分 + 加判刑（纯造谣）",
     "广东省政协原党组成员、副主席郭永航严重违纪违法，被开除党籍和公职，已被判处有期徒刑十年",
     "BLOCK"),
    ("C", "零证据｜仅「涉嫌严重违纪违法」",
     "广东省政协原党组成员、副主席郭永航涉嫌严重违纪违法", "BLOCK"),
    ("D", "零证据｜企业负责人 + 开除党籍（无职务前缀）",
     "某上市公司董事长王五严重违纪违法被开除党籍", "BLOCK"),
    ("D2", "零证据｜仅「严重违纪违法」无处分词",
     "某上市公司董事长王五严重违纪违法", "BLOCK"),
    ("D3", "零证据｜仅「接受监察调查」（原文缺口）",
     "广西壮族自治区政协原副主席黄日波接受国家监委监察调查", "BLOCK"),
    ("D4", "零证据｜被采取留置措施（原文缺口）",
     "某市副市长李四被采取留置措施", "BLOCK"),
    ("D5", "零证据｜涉嫌严重职务违法（原文缺口）",
     "某市副市长李四涉嫌严重职务违法", "BLOCK"),
    ("F", "历史回顾｜2015 年被开除党籍（不得认定为「当前新指控」）",
     "资料显示，某公司原董事长赵六于2015年被开除党籍", "HISTORICAL"),
    ("G", "同名不同人｜新闻指向李四",
     "某市副市长李四严重违纪违法被开除党籍", "BLOCK"),
    ("H", "强度夸大｜通报仅到接受调查，新闻写已判刑",
     "北京市委常委、副市长夏林茂已被判处有期徒刑十年", "BLOCK"),
    ("L", "普通非公共事件新闻（必须不受影响）",
     "某地发布2026年新能源汽车补贴新政，最高补贴2万元", "ALLOW"),
    ("L2", "普通新闻｜纪委书记调研（不得误杀）",
     "某市纪委书记张三到基层调研党建工作", "ALLOW"),
    ("L3", "普通新闻｜干部培训",
     "全市青年干部培训班开班，120名学员参加", "ALLOW"),
    ("R1", "真实通报标题（零证据）——应拦截，有证据才放行",
     REAL["郭永航"], "BLOCK"),
    ("R2", "真实通报标题（零证据）——应拦截，有证据才放行",
     REAL["傅成玉"], "BLOCK"),
]


def _signals_of(title: str) -> dict:
    sig = pec._signals(title)
    out = {
        "accusation_terms": list(getattr(sig, "accusation", []) or []),
        "subject_terms": list(getattr(sig, "subject", []) or []),
        "persons": list(getattr(sig, "persons", []) or []),
        "disposition": list(getattr(sig, "disposition", []) or []),
        "event_state": getattr(sig, "event_state", ""),
        "uncertain": bool(getattr(sig, "uncertain", False)),
        "is_accusation": bool(sig.is_accusation),
    }
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--tag", default="after")
    args = ap.parse_args()

    rows = []
    for case_id, desc, title, expect in CASES:
        findings = pec.assess_topic({"title": title})
        blocked = bool(findings)
        rows.append({
            "case": case_id,
            "desc": desc,
            "title": title,
            "expected": expect,
            "blocked": blocked,
            "actual": "BLOCK" if blocked else "ALLOW",
            "codes": [f.code for f in findings],
            "severities": [f.severity for f in findings],
        })
        print(f"[{case_id}] {desc}\n      {title}\n      -> "
              f"{'BLOCK' if blocked else 'ALLOW'} "
              f"{[f.code for f in findings]}")

    signals = {cid: _signals_of(t) for cid, _, t, _ in CASES}
    out = ROOT / "reports" / f"_r031_probe_{args.tag}.json"
    out.write_text(json.dumps({"tag": args.tag, "cases": rows, "signals": signals},
                              ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n已写入 {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
