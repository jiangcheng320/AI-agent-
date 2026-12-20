"""V4.1.3.1 审计用：泛域 gov.cn 的影响面 + 注入伪造的完整通过路径。

只写临时库；启动即断言 != 真实库；结束核对真实库指纹。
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
from content_quality.models import ReviewContext  # noqa: E402
from content_quality.topic_gate import host_matches  # noqa: E402
from ttauto.collector.official import OFFICIAL_DOMAINS, host_in  # noqa: E402
from ttauto.queue import TaskQueue  # noqa: E402
from ttauto.queue import evidence as ev  # noqa: E402

REAL_DB = (ROOT / "data" / "tasks.db").resolve()


def real_fp() -> dict:
    conn = sqlite3.connect(f"file:{REAL_DB.as_posix()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    ts = [r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
    out = {}
    for t in ts:
        cols = [r["name"] for r in conn.execute(f"PRAGMA table_info({t})")]
        n = conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
        ids = sorted(str(r[0]) for r in conn.execute(f"SELECT {cols[0]} FROM {t}"))
        out[t] = {"rows": n,
                  "pk": hashlib.sha256("|".join(ids).encode()).hexdigest()[:16]}
    conn.close()
    return out


BEFORE = real_fp()

print("=" * 78)
print("A-4b  审核层 OFFICIAL_DOMAINS 与采集层官方域名的范围对比")
print("=" * 78)
print("审核层 pecur.OFFICIAL_DOMAINS :", pec.OFFICIAL_DOMAINS)
print("采集层 official.OFFICIAL_DOMAINS:", OFFICIAL_DOMAINS)
print()
print(f"{'host':34s} {'审核层':6s} {'采集层':6s}")
for h in ("www.ccdi.gov.cn", "notccdi.gov.cn", "abc.gov.cn", "foo.bar.gov.cn",
          "www.mps.gov.cn", "www.toutiao.com", "weibo.com"):
    print(f"{h:34s} {str(host_matches(h, pec.OFFICIAL_DOMAINS)):6s} "
          f"{str(host_in('https://'+h+'/', OFFICIAL_DOMAINS)):6s}")

print()
print("=> 结论：审核层含泛域 'gov.cn'，任意 *.gov.cn 都被当成官方域名；")
print("   采集层只有 'ccdi.gov.cn'。两层范围不对称，且审核层更宽。")

print()
print("=" * 78)
print("A-2b  注入伪造通报 + 正文不含「职务+姓名」→ 是否能完整 PASS")
print("=" * 78)
forged = {
    "event_id": "ev-forged-0002",
    "adapter_key": "ccdi_notice",
    "official_source": "中央纪委国家监委网站",
    "official_source_url": "https://evil.example/fake.html",
    "title": "张三接受纪律审查和监察调查",
    "published_at": "2026-10-31T17:30:00+08:00",
    "excerpt": "张三涉嫌严重违纪违法，目前正接受纪律审查和监察调查。",
    "evidence_excerpt": "张三涉嫌严重违纪违法，目前正接受纪律审查和监察调查。",
    "involved_entity": "张三",
    "involved_role": "",
}


class _D:
    content_type = "micro_post"
    title = "张三被查，官方已通报"
    body = "张三涉嫌严重违纪违法，正接受纪律审查和监察调查。"
    tags = []
    opening = ""


ctx = ReviewContext(
    content_id="a2b", content_type="micro_post", version=1, draft=_D(),
    topic={"source_url": "", "extra": {"official_evidence": [forged]}},
    extra={"official_evidence": [forged]},
)
v = el.verify_candidate(_D.title + _D.body, [forged])
res = pec.check(ctx)
print("注入链接 :", forged["official_source_url"])
print("verify  :", v.result, "verified =", v.verified, "| entity =", v.entity)
print("check() :", res.status, "| findings =",
      [(f.code, f.severity) for f in res.findings])
print("=> 判定 :", "★ 注入即完整放行" if res.status == "PASS" else "被拦/降级")

print()
print("=" * 78)
print("A-2c  同样注入，但链接换成 *.gov.cn 泛域（审核层视为官方）")
print("=" * 78)
forged2 = dict(forged, official_source_url="https://fake.abc.gov.cn/notice.html")
ctx3 = ReviewContext(
    content_id="a2c", content_type="micro_post", version=1, draft=_D(),
    topic={"source_url": "https://fake.abc.gov.cn/notice.html",
           "extra": {"official_evidence": [forged2]}},
    extra={"official_evidence": [forged2]},
)
res3 = pec.check(ctx3)
print("注入链接 :", forged2["official_source_url"],
      "| is_official_url =", pec.is_official_url(forged2["official_source_url"]))
print("check() :", res3.status, "| findings =",
      [(f.code, f.severity) for f in res3.findings])

print()
print("=" * 78)
print("A-3b  直写库伪造 + 生产入口 topic_review.ensure 是否接受")
print("=" * 78)
tmp = pathlib.Path(tempfile.mkdtemp(prefix="v4131_a3b_")) / "audit.db"
assert tmp.resolve() != REAL_DB
q = TaskQueue(str(tmp))
q.init_db()
assert pathlib.Path(q.db_path).resolve() != REAL_DB
print("[隔离] 临时库 =", tmp.resolve())

from ttauto.collector import make_dedup_key  # noqa: E402
from ttauto.queue import COLLECTED, topic_review  # noqa: E402
from ttauto.timeutil import now_iso  # noqa: E402

# 伪造：直接写库，链接是转载站
q.save_official_notice({
    "event_id": el.event_id_for("ccdi_notice", "https://weibo.com/p/1"),
    "adapter_key": "ccdi_notice", "source_host": "ccdi.gov.cn",
    "official_source": "中央纪委国家监委网站",
    "source_url": "https://weibo.com/p/1",
    "official_source_url": "https://weibo.com/p/1",
    "title": "某省属企业原董事长张三接受纪律审查和监察调查",
    "published_at": "2026-10-31T17:30:00+08:00",
    "collected_at": "2026-11-02T00:00:00+08:00",
    "excerpt": "张三涉嫌严重违纪违法，正接受纪律审查和监察调查。",
    "evidence_excerpt": "张三涉嫌严重违纪违法，正接受纪律审查和监察调查。",
    "involved_entity": "张三", "involved_role": "董事长",
    "claim": "接受纪律审查", "claim_code": "under_investigation",
    "detail_status": "OK", "fingerprint": "forged",
})

title = "某省属企业原董事长张三被查"
task, _ = q.create_task(
    task_type="hotspot", dedup_key=make_dedup_key(title), title=title,
    source="douyin_billboard_word",
    source_url="https://www.iesdouyin.com/web/api/v2/hotsearch/billboard/word/",
    trend_id="tr-a3b", status=COLLECTED,
    payload={"title": title, "source": "douyin_billboard_word",
             "adapter_key": "douyin_billboard",
             "source_url": "https://www.iesdouyin.com/web/api/v2/hotsearch/billboard/word/",
             "collected_at": now_iso("Asia/Shanghai"), "hot_value": 1, "rank": 1,
             "extra": {}},
)
rec = topic_review.ensure(q, task)
print("选题审核 status      :", rec["status"])
print("evidence_result      :", rec.get("evidence_result"))
print("evidence_verified    :", rec.get("evidence_verified"))
print("finding_codes        :", rec.get("finding_codes"))
print("=> 判定 :", "★ 直写库的转载链接成功放行生产入口" if rec["status"] == "PASS"
      else "被拦")
q.close()

AFTER = real_fp()
print()
print("=" * 78)
print("真实库收尾核对")
print("=" * 78)
print("前:", json.dumps({k: v["rows"] for k, v in BEFORE.items()}, ensure_ascii=False))
print("后:", json.dumps({k: v["rows"] for k, v in AFTER.items()}, ensure_ascii=False))
print("指纹一致:", BEFORE == AFTER)
