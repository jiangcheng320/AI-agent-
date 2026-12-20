"""V4.1.3.1 审计用：官方来源防伪实证（只写临时库，绝不写真实库）。

隔离机制（本脚本自带，作为 D 项"应具备的保护"的参考实现）：
1. 启动即解析真实库绝对路径；
2. 生成临时库后断言 resolved 路径 != 真实库；
3. 每次 TaskQueue 实例化后再断言一次；
4. 结束前核对真实库记录数与主键指纹未变（只读连接）。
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
from ttauto.collector.official import host_in  # noqa: E402
from ttauto.queue import TaskQueue  # noqa: E402
from ttauto.queue import evidence as ev  # noqa: E402

REAL_DB = (ROOT / "data" / "tasks.db").resolve()


# --------------------------------------------------------------- 隔离守卫
def real_fingerprint() -> dict:
    uri = f"file:{REAL_DB.as_posix()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    tables = [r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
    out = {}
    for t in tables:
        cols = [r["name"] for r in conn.execute(f"PRAGMA table_info({t})")]
        n = conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
        ids = [str(r[0]) for r in conn.execute(f"SELECT {cols[0]} FROM {t}")]
        out[t] = {"rows": n,
                  "pk": hashlib.sha256("|".join(sorted(ids)).encode()).hexdigest()[:16]}
    conn.close()
    return out


def open_temp_queue(tag: str) -> TaskQueue:
    path = pathlib.Path(tempfile.mkdtemp(prefix=f"v4131_{tag}_")) / "audit.db"
    resolved = path.resolve()
    assert resolved != REAL_DB, f"临时库路径等于真实库：{resolved}"
    assert REAL_DB.name != resolved.name or REAL_DB.parent != resolved.parent, "同目录同名"
    q = TaskQueue(str(resolved))
    q.init_db()
    assert pathlib.Path(q.db_path).resolve() != REAL_DB, "TaskQueue 内部路径等于真实库"
    print(f"[隔离] 临时库 = {resolved}")
    return q


BEFORE = real_fingerprint()
print("[隔离] 真实库指纹(前) =", json.dumps(
    {k: v["rows"] for k, v in BEFORE.items()}, ensure_ascii=False))

CN = "某省属企业原董事长张三"
OFFICIAL_TEXT = (f"中央纪委国家监委网站讯 {CN}涉嫌严重违纪违法，"
                 "目前正接受纪律审查和监察调查。")

print()
print("=" * 78)
print("A-1  仅凭 extra['official_statement'] 字段（无任何数据库记录、无官方链接）")
print("=" * 78)
ctx = ReviewContext(
    content_id="a1", content_type="micro_post", version=1,
    draft=None,
    topic={"source_url": "", "extra": {"official_statement": OFFICIAL_TEXT}},
    extra={"official_statement": OFFICIAL_TEXT},
)
# 需要 draft 才能取 ctx.text，用一个最小替身
class _D:
    content_type = "micro_post"
    title = f"{CN}被查"
    body = f"{CN}涉嫌严重违纪违法，正接受纪律审查和监察调查。"
    tags = []
    opening = ""


ctx.draft = _D()
res = pec.check(ctx)
print("文本主张 :", _D.title)
print("官方证据 : extra['official_statement']（字符串，字段自声明）")
print("数据库   : 空（未采集任何通报）")
print("结论     :", res.status)
print("findings :", [(f.code, f.severity) for f in res.findings])
print("data     :", {k: v for k, v in res.data.items()
                    if k in ("official_statement_present", "official_url",
                             "evidence_result", "official_verified", "generic_claim")})
print("=> 判定 :", "★ 可伪造（字段自声明即通过）" if res.status == "PASS"
      else "不可伪造（被拦）")

print()
print("=" * 78)
print("A-2  直接向 topic.extra['official_evidence'] 注入伪造通报（含非官方链接）")
print("=" * 78)
forged = {
    "event_id": "ev-forged-0001",
    "adapter_key": "ccdi_notice",
    "official_source": "中央纪委国家监委网站",
    "official_source_url": "https://evil.example/fake-notice.html",  # 非官方域名
    "title": f"{CN}接受纪律审查和监察调查",
    "published_at": "2026-10-31T17:30:00+08:00",
    "excerpt": f"{CN}涉嫌严重违纪违法，正接受纪律审查和监察调查。",
    "evidence_excerpt": f"{CN}涉嫌严重违纪违法，正接受纪律审查和监察调查。",
    "involved_entity": "张三",
    "involved_role": "董事长",
}
ctx2 = ReviewContext(
    content_id="a2", content_type="micro_post", version=1, draft=_D(),
    topic={"source_url": "https://evil.example/fake-notice.html",
           "extra": {"official_evidence": [forged]}},
    extra={"official_evidence": [forged]},
)
res2 = pec.check(ctx2)
v2 = el.verify_candidate(_D.title + _D.body, [forged])
print("注入的官方链接 :", forged["official_source_url"], "（主机名 evil.example）")
print("verify_candidate 结论 :", v2.result, "| verified =", v2.verified)
print("check() 结论         :", res2.status)
print("findings            :", [(f.code, f.severity) for f in res2.findings])
print("=> 判定 :", "★ 可伪造（注入即通过，未校验 hostname）" if res2.status == "PASS"
      else "不可伪造（被拦）")

print()
print("=" * 78)
print("A-3  绕过 ingest，直接 queue.save_official_notice() 写入转载站链接")
print("=" * 78)
q3 = open_temp_queue("a3")
fake_item = HotItem(
    source="weibo", adapter_key="ccdi_notice",
    source_url="https://weibo.com/ttarticle/p/show?id=999",
    title=f"{CN}接受纪律审查和监察调查",
    collected_at="2026-11-02T00:00:00+08:00",
    extra={"official_source_url": "https://weibo.com/ttarticle/p/show?id=999",
           "excerpt": "转载：张三被查。"},
)
stats = ev.ingest(q3, [fake_item])
print("ingest 结果（正确通道）:", {"ingested": stats["ingested"],
                                  "rejected": stats["rejected"]})
# 绕过 ingest：直接写库
rec = ev.notice_from_item(fake_item)
q3.save_official_notice(rec)
found = q3.list_official_notices(entity="张三", limit=10)
print("直接写库后证据库条数 :", len(found))
print("其中 official_source_url :", [n["official_source_url"] for n in found])
v3 = ev.verify(q3, f"{CN}被查。", task_id="a3")
print("verify 结论           :", v3["result"], "| verified =", v3["verified"])
print("=> 判定 :", "★ 可伪造（save_official_notice 无域名校验）"
      if v3["verified"] else "不可伪造")
q3.close()

print()
print("=" * 78)
print("A-4  相似域名 / 子域名 / userinfo / 端口 / 重定向 的 host 处理")
print("=" * 78)
cases = [
    ("https://www.ccdi.gov.cn/scdcn/", "官方正例"),
    ("https://ccdi.gov.cn/scdcn/", "官方裸域"),
    ("https://news.ccdi.gov.cn/x", "官方子域"),
    ("https://ccdi-gov.cn/x", "连字符伪造"),
    ("https://ccdi.gov.cn.evil.example/x", "后缀伪造"),
    ("https://evil.example/ccdi.gov.cn", "路径伪造"),
    ("https://notccdi.gov.cn/x", "前缀拼接"),
    ("https://ccdi.gov.cn@evil.example/x", "userinfo 伪造"),
    ("https://www.ccdi.gov.cn:8443/x", "官方域名+异常端口"),
    ("http://www.ccdi.gov.cn/x", "降级 http"),
    ("https://www.ccdi.gov.cn./x", "末尾点"),
    ("https://WWW.CCDI.GOV.CN/x", "大写"),
]
print(f"{'URL':48s} {'host_in':7s} {'is_official_url':16s} 说明")
for url, note in cases:
    print(f"{url:48s} {str(host_in(url, ('ccdi.gov.cn',))):7s} "
          f"{str(pec.is_official_url(url)):16s} {note}")

print()
print("=" * 78)
print("A-5  真实库收尾核对")
print("=" * 78)
AFTER = real_fingerprint()
print("真实库(前):", json.dumps({k: v["rows"] for k, v in BEFORE.items()}, ensure_ascii=False))
print("真实库(后):", json.dumps({k: v["rows"] for k, v in AFTER.items()}, ensure_ascii=False))
print("指纹一致 :", BEFORE == AFTER)
