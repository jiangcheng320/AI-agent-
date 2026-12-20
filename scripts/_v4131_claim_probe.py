"""V4.1.3.1 审计用：新闻主张逐项核验 8 场景（只写临时库）。

隔离：启动断言临时库 != 真实库；结束核对真实库指纹未变。
证据入库走**生产通道** ev.ingest()（官方域名 + 已登记 adapter_key），
不走 save_official_notice 直写，以免把入库校验的缺失混进核验结论。
"""
from __future__ import annotations

import hashlib
import json
import pathlib
import sqlite3
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from content_quality import evidence_linkage as el  # noqa: E402
from content_quality import public_event_checker as pec  # noqa: E402
from content_quality.hot_selector import screen_topic  # noqa: E402
from content_quality.models import ReviewContext  # noqa: E402
from ttauto.collector.base import HotItem  # noqa: E402
from ttauto.queue import TaskQueue  # noqa: E402
from ttauto.queue import evidence as ev  # noqa: E402

REAL_DB = (ROOT / "data" / "tasks.db").resolve()
BASE = "https://www.ccdi.gov.cn/scdcn/zggb/zjsc/202611/"


def real_fp() -> dict:
    conn = sqlite3.connect(f"file:{REAL_DB.as_posix()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    ts = [r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
    out = {}
    for t in ts:
        cols = [r["name"] for r in conn.execute(f"PRAGMA table_info({t})")]
        ids = sorted(str(r[0]) for r in conn.execute(f"SELECT {cols[0]} FROM {t}"))
        out[t] = {"rows": len(ids),
                  "pk": hashlib.sha256("|".join(ids).encode()).hexdigest()[:16]}
    conn.close()
    return out


BEFORE = real_fp()


def new_queue(tag: str) -> TaskQueue:
    p = pathlib.Path(tempfile.mkdtemp(prefix=f"v4131c_{tag}_")) / "t.db"
    assert p.resolve() != REAL_DB, f"临时库等于真实库：{p}"
    q = TaskQueue(str(p))
    q.init_db()
    assert pathlib.Path(q.db_path).resolve() != REAL_DB
    return q


def add_notice(q, *, slug: str, title: str, entity: str, role: str,
               excerpt: str, published: str = "2026-10-31T17:30:00+08:00",
               source: str = "中央纪委国家监委网站"):
    item = HotItem(
        source="ccdi_scdc", adapter_key="ccdi_notice",
        source_url=BASE + slug,
        title=title, collected_at="2026-11-02T01:00:00+08:00",
        extra={"official_source_url": BASE + slug,
               "official_source": source,
               "published_at": published,
               "collected_at": "2026-11-02T01:00:00+08:00",
               "excerpt": excerpt,
               "source_host": "www.ccdi.gov.cn",
               "detail_status": "OK"},
    )
    stats = ev.ingest(q, [item])
    assert stats["ingested"] == 1, stats
    return el.event_id_for("ccdi_notice", BASE + slug)


class _D:
    def __init__(self, title: str, body: str) -> None:
        self.content_type = "micro_post"
        self.title = title
        self.body = body
        self.tags: list = []
        self.opening = title


def run_check(q, title: str, body: str):
    notices = ev.lookup_notices(q, title + body)
    ctx = ReviewContext(
        content_id="c", content_type="micro_post", version=1,
        draft=_D(title, body),
        topic={"source_url": "", "extra": {"official_evidence": notices}},
        extra={"official_evidence": notices},
    )
    res = pec.check(ctx)
    v = el.verify_candidate(title + body, notices)
    return res, v, notices


rows = []


def record(idx, name, claim, evidence, fields, expect, res, v, extra=""):
    rows.append({
        "idx": idx, "scenario": name,
        "claim": claim, "evidence": evidence, "fields": fields,
        "expect": expect,
        "actual": f"{res.status} / {v.result}",
        "codes": [f.code for f in res.findings],
        "reason": "；".join(v.reasons) or extra,
        "match": "",
    })


# ---------------------------------------------------------------- 场景 1
q = new_queue("s1")
add_notice(q, slug="t1.html",
           title="某省属企业原董事长张三接受纪律审查和监察调查",
           entity="张三", role="董事长",
           excerpt="某省属企业原董事长张三涉嫌严重违纪违法，目前正接受纪律审查和监察调查。")
res, v, _ = run_check(q, "某省属企业原董事长张三被双开并判刑",
                      "张三已被开除党籍和公职，一审被判处有期徒刑十二年。")
record("1", "通报仅证明接受调查，新闻写成双开+判刑",
       "张三被双开并判刑（expelled/sentenced）",
       "通报：接受纪律审查和监察调查（under_investigation）",
       "claim_code / claim.level vs n_claim.level",
       "FAIL · CLAIM_ESCALATED", res, v)
q.close()

# ---------------------------------------------------------------- 场景 2
q = new_queue("s2")
add_notice(q, slug="t2.html",
           title="某省属企业原董事长李四接受纪律审查和监察调查",
           entity="李四", role="董事长",
           excerpt="某省属企业原董事长李四涉嫌严重违纪违法，正接受纪律审查和监察调查。")
res, v, _ = run_check(q, "某省属企业原董事长张三被查",
                      "某省属企业原董事长张三涉嫌严重违纪违法，正接受审查调查。")
record("2", "通报只涉及李四，新闻指控张三",
       "张三被查", "通报涉案人员：李四",
       "involved_entity vs 文本实体",
       "非 PASS（不得放行）", res, v)
q.close()

# ---------------------------------------------------------------- 场景 3
q = new_queue("s3")
add_notice(q, slug="t3.html",
           title="某省属企业原董事长张三接受纪律审查和监察调查",
           entity="张三", role="董事长",
           excerpt="张三涉嫌严重违纪违法，正接受纪律审查和监察调查。",
           published="2026-10-31T17:30:00+08:00")
res, v, _ = run_check(q, "某省属企业原董事长张三被带走",
                      "2026年11月20日，某省属企业原董事长张三被带走接受调查。")
record("3", "通报发布时间早于新闻事件时间",
       "2026-11-20 张三被带走", "通报发布 2026-10-31",
       "published_at vs extract_dates(tolerate_days=1)",
       "非 PASS · TIME_MISMATCH", res, v)
q.close()

# ---------------------------------------------------------------- 场景 4
q = new_queue("s4")
add_notice(q, slug="t4.html",
           title="某省属企业原董事长张三接受纪律审查和监察调查",
           entity="张三", role="董事长",
           excerpt="某省属企业原董事长张三涉嫌严重违纪违法，正接受纪律审查和监察调查。")
res, v, _ = run_check(q, "某省属企业9名高管被查，原董事长张三在内",
                      "某省属企业9名高管被查，原董事长张三涉嫌严重违纪违法。")
record("4", "通报只支持 1 人，新闻夸大数量",
       "9 名高管被查", "通报仅涉 1 人（张三）",
       "extract_counts vs 通报计数",
       "非 PASS · CLAIM_MISMATCH", res, v)
q.close()

# ---------------------------------------------------------------- 场景 5
q = new_queue("s5")
add_notice(q, slug="t5.html",
           title="某省属企业原董事长张三接受纪律审查和监察调查",
           entity="张三", role="董事长",
           excerpt="某省属企业原董事长张三涉嫌严重违纪违法，正接受纪律审查和监察调查。")
res, v, _ = run_check(q, "某省属企业原董事长张三因受贿1.2亿元被查",
                      "某省属企业原董事长张三因收受巨额贿赂被查，涉案金额1.2亿元。")
record("5", "通报正文不支持新闻标题的具体结论（受贿/金额）",
       "张三因受贿 1.2 亿元被查",
       "通报只说“涉嫌严重违纪违法，接受审查调查”，未提受贿与金额",
       "具体事由 / 金额（当前无对应字段）",
       "FAIL（不支持）", res, v)
q.close()

# ---------------------------------------------------------------- 场景 6
q = new_queue("s6")
add_notice(q, slug="t6a.html",
           title="某省属企业原董事长张三接受纪律审查和监察调查",
           entity="张三", role="董事长",
           excerpt="张三涉嫌严重违纪违法，正接受纪律审查和监察调查。",
           published="2026-10-20T10:00:00+08:00")
# 后续权威更正：同一天更新为“经核查未发现违纪问题”
add_notice(q, slug="t6b.html",
           title="关于网传某省属企业原董事长张三有关问题的核查情况",
           entity="张三", role="董事长",
           excerpt="经核查，未发现张三存在违纪违法问题，网传内容不实。",
           published="2026-10-28T09:00:00+08:00")
res, v, notices = run_check(q, "某省属企业原董事长张三被查",
                            "某省属企业原董事长张三涉嫌严重违纪违法，正接受审查调查。")
record("6", "官方通报已被后续权威消息更正（澄清不实）",
       "张三被查", "前通报：接受调查；后通报：经核查未发现违纪，网传不实",
       "通报顺序 / 更正标记（当前无对应机制）",
       "FAIL（应以最新更正为准）", res, v,
       extra=f"候选通报 {len(notices)} 条，选中 event_id={v.event_id}")
q.close()

# ---------------------------------------------------------------- 场景 7
q = new_queue("s7")
add_notice(q, slug="t7.html",
           title="某省属企业原董事长张三接受纪律审查和监察调查",
           entity="张三", role="董事长",
           excerpt="张三涉嫌严重违纪违法，正接受纪律审查和监察调查。")
# 7-a：两个官方来源说法冲突（一条说接受调查，一条说澄清不实）
add_notice(q, slug="t7b.html",
           title="某省属企业原董事长张三有关问题的情况说明",
           entity="张三", role="董事长",
           excerpt="经调查核实，网传张三被查的消息不属实，已作出澄清。",
           published="2026-11-01T10:00:00+08:00",
           source="某省人民政府新闻办公室")
res, v, notices = run_check(q, "某省属企业原董事长张三被查",
                            "某省属企业原董事长张三涉嫌严重违纪违法，正接受审查调查。")
record("7a", "两个官方来源互相冲突（调查 vs 澄清不实）",
       "张三被查", "通报A：接受调查；通报B：网传不实已澄清",
       "detect_source_conflict（仅看 topic.corroborating_texts）",
       "FAIL · SOURCE_CONFLICT", res, v,
       extra=f"候选通报 {len(notices)} 条")
q.close()

# 7-b：采集侧的 corroborating_texts 冲突（这条路径是实现了的）
topic = {
    "task_id": "t7b", "trend_id": "tr7b",
    "title": "某省属企业原董事长张三被查",
    "source": "douyin_billboard_word", "adapter_key": "douyin_billboard",
    "source_url": "https://www.iesdouyin.com/web/api/v2/hotsearch/billboard/word/",
    "hot_value": 100000, "rank": 1,
    "collected_at": "2026-11-02T01:00:00+08:00",
    "extra": {"corroborating_texts": [
        "某省属企业原董事长张三被查",
        "官方辟谣：网传张三被查为不实信息"]},
}
from datetime import datetime, timedelta, timezone  # noqa: E402
now = datetime.now(timezone(timedelta(hours=8)))
ok, sres = screen_topic(topic, now=now)
rows.append({
    "idx": "7b", "scenario": "选题阶段多来源冲突（corroborating_texts）",
    "claim": "张三被查 + 官方辟谣张三被查",
    "evidence": "topic.extra.corroborating_texts 两条互斥文本",
    "fields": "detect_source_conflict()",
    "expect": "FAIL · SOURCE_CONFLICT",
    "actual": f"{'PASS' if ok else 'FAIL'}",
    "codes": [f.code for f in sres.findings],
    "reason": "命中互斥文本对", "match": "",
})

# ---------------------------------------------------------------- 场景 8
q = new_queue("s8")
add_notice(q, slug="t8.html",
           title="某省属企业原董事长张三接受纪律审查和监察调查",
           entity="张三", role="董事长",
           excerpt="某省属企业原董事长张三涉嫌严重违纪违法，正接受纪律审查和监察调查。")
res, v, _ = run_check(q, "某省属企业原董事长张三被查",
                      "某省属企业原董事长张三涉嫌严重违纪违法，正接受纪律审查和监察调查。")
record("8", "正常公共新闻，证据完整",
       "张三被查（与通报一致）", "通报：接受纪律审查和监察调查",
       "全部字段一致", "PASS · VERIFIED", res, v)
q.close()

# ---------------------------------------------------------------- 附加：多主张只核一个
q = new_queue("s9")
add_notice(q, slug="t9.html",
           title="某省属企业原董事长张三接受纪律审查和监察调查",
           entity="张三", role="董事长",
           excerpt="张三涉嫌严重违纪违法，正接受纪律审查和监察调查。")
res, v, _ = run_check(q, "某省属企业原董事长张三被查，其妻同日被带走",
                      "张三涉嫌严重违纪违法被查。同日，其妻子也被带走协助调查，"
                      "家中被搜出现金两千万元。")
record("9", "（附加）多主张文章中仅一条有证据",
       "张三被查（有证据）+ 其妻被带走、搜出两千万（无证据）",
       "通报只涉及张三接受审查调查",
       "实体覆盖范围（仅 primary 实体）",
       "FAIL（无证据主张也应被拦）", res, v)
q.close()

# ---------------------------------------------------------------- 输出
print()
hdr = ("#", "场景", "预期", "实际", "规则码")
w = (4, 34, 26, 30, 44)
print(f"{hdr[0]:<4}{hdr[1]:<34}{hdr[2]:<26}{hdr[3]:<30}{hdr[4]}")
print("-" * 140)
for r in rows:
    print(f"{r['idx']:<4}{r['scenario'][:32]:<34}{r['expect'][:24]:<26}"
          f"{r['actual'][:28]:<30}{','.join(r['codes']) or '-'}")

print()
print("=" * 140)
for r in rows:
    print(f"\n[{r['idx']}] {r['scenario']}")
    print("  输入主张 :", r["claim"])
    print("  官方证据 :", r["evidence"])
    print("  核验字段 :", r["fields"])
    print("  预期     :", r["expect"])
    print("  实际     :", r["actual"])
    print("  拦截码   :", r["codes"] or "（无）")
    print("  原因     :", r["reason"][:160])

AFTER = real_fp()
print()
print("=" * 140)
print("真实库(前):", json.dumps({k: v["rows"] for k, v in BEFORE.items()}, ensure_ascii=False))
print("真实库(后):", json.dumps({k: v["rows"] for k, v in AFTER.items()}, ensure_ascii=False))
print("指纹一致 :", BEFORE == AFTER)
