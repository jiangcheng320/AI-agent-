"""V4.1.3.1 审计用：内容阶段证据链在**判定层**的真实后果（FAIL_CLOSED ?）。

隔离：临时库 + 路径断言；结束核对真实库指纹。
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
from content_quality.models import ReviewContext, decide  # noqa: E402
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
tmp = pathlib.Path(tempfile.mkdtemp(prefix="v4131_decide_")) / "t.db"
assert tmp.resolve() != REAL_DB
q = TaskQueue(str(tmp))
q.init_db()
assert pathlib.Path(q.db_path).resolve() != REAL_DB
print("[隔离] 临时库 =", tmp.resolve())

NOTICE = dict(
    slug="d1.html",
    title="某省属企业原董事长张三接受纪律审查和监察调查",
    entity="张三", role="董事长",
    excerpt="某省属企业原董事长张三涉嫌严重违纪违法，目前正接受纪律审查和监察调查。",
)
q_ing = ev.ingest(q, [HotItem(
    source="ccdi_scdc", adapter_key="ccdi_notice",
    source_url=BASE + NOTICE["slug"], title=NOTICE["title"],
    collected_at="2026-11-02T01:00:00+08:00",
    extra={"official_source_url": BASE + NOTICE["slug"],
           "official_source": "中央纪委国家监委网站",
           "published_at": "2026-10-31T17:30:00+08:00",
           "collected_at": "2026-11-02T01:00:00+08:00",
           "excerpt": NOTICE["excerpt"], "source_host": "www.ccdi.gov.cn",
           "detail_status": "OK"})])


class _D:
    content_type = "micro_post"
    title = "某省属企业原董事长张三被查"
    body = "某省属企业原董事长张三涉嫌严重违纪违法，正接受纪律审查和监察调查。"
    tags: list = []
    opening = title


def show(tag: str, ctx: ReviewContext, notes: str) -> None:
    res = pec.check(ctx)
    dec = decide([res])
    print(f"\n--- {tag} ---")
    print("  说明        :", notes)
    print("  checker     :", res.status, "|", [f.code for f in res.findings])
    print("  最终判定    :", dec.decision)
    print("  判定理由    :", "；".join(dec.reasons)[:150])
    print("  => 结论     :",
          "放行" if dec.decision == "PASS" else "不通过（FAIL_CLOSED/REJECT）")


# 情形 1：只有数据库证据（真实采集路径应有的样子），没填 official_statement 字段
notices = ev.lookup_notices(q, _D.title + _D.body)
print("检索到候选通报:", len(notices), "| event_id:",
      [n["event_id"] for n in notices])
ctx1 = ReviewContext(content_id="c1", content_type="micro_post", version=1,
                     draft=_D(),
                     topic={"source_url": "", "extra": {"official_evidence": notices}},
                     extra={"official_evidence": notices})
show("情形1 只有数据库证据（内容与通报完全一致）", ctx1,
     "正规采集+入库+检索链路，正文与通报逐项一致")

# 情形 2：同上，但额外手工填了 official_statement 字段
ctx2 = ReviewContext(content_id="c2", content_type="micro_post", version=1,
                     draft=_D(),
                     topic={"source_url": "",
                            "extra": {"official_evidence": notices,
                                      "official_statement": NOTICE["excerpt"]}},
                     extra={"official_evidence": notices,
                            "official_statement": NOTICE["excerpt"]})
show("情形2 数据库证据 + 手工 official_statement 字段", ctx2,
     "同一内容，只多了一个字符串字段")

# 情形 3：完全没有任何证据，只填 official_statement
ctx3 = ReviewContext(content_id="c3", content_type="micro_post", version=1,
                     draft=_D(),
                     topic={"source_url": "",
                            "extra": {"official_statement":
                                      "中央纪委国家监委网站讯 " + NOTICE["excerpt"]}},
                     extra={"official_statement":
                            "中央纪委国家监委网站讯 " + NOTICE["excerpt"]})
show("情形3 零数据库证据，只有自称官方的字段", ctx3,
     "没有任何采集/入库记录，字段里写'中央纪委国家监委网站讯'")

# 情形 4：只有数据库证据 + 正文不写职务（"张三被查"）
class _D2(_D):
    title = "张三被查，官方已通报"
    body = "张三涉嫌严重违纪违法，正接受纪律审查和监察调查。"
    opening = title


notices2 = ev.lookup_notices(q, _D2.title + _D2.body)
ctx4 = ReviewContext(content_id="c4", content_type="micro_post", version=1,
                     draft=_D2(),
                     topic={"source_url": "", "extra": {"official_evidence": notices2}},
                     extra={"official_evidence": notices2})
show("情形4 只有数据库证据 + 正文不写职务", ctx4,
     "正文省略职务的常见写法")

AFTER = real_fp()
print()
print("真实库(前):", json.dumps({k: v["rows"] for k, v in BEFORE.items()}, ensure_ascii=False))
print("真实库(后):", json.dumps({k: v["rows"] for k, v in AFTER.items()}, ensure_ascii=False))
print("指纹一致 :", BEFORE == AFTER)
q.close()
