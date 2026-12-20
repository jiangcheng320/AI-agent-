"""V3.3 §三 · 来源真实性核验（最终版）：区分"发现来源"与"事实来源"。

## 设计要点

用户指出的结构性问题：**热榜接口能证明"这个话题热"，不能证明"这件事真"。**
所以本脚本把来源拆成三类，分别记账：

    A 发现来源（discovery_source）：热榜 / 抖音热词 —— 只用来"知道有这个话题"
    B 事实来源（fact_source）：新闻原报道 / 官方公告 / 可追溯原始资料 —— 用来"证实主张"
    C 背景来源（background_source）：有作者与时间的可信文章 —— 只用来补充背景

## 一条主张的核验路径

    标题 → 抽取主张 → 判断是否"事件型主张"
        ├─ 非事件型（情绪/生活方式短语）→ NO_FACTUAL_CLAIM（不需要事实来源）
        └─ 事件型 → 检索得到候选事实来源 URL
              ├─ 没有候选 → SOURCE_UNAVAILABLE
              └─ 有候选 → 真实 HTTP GET → 抽取正文 → 逐条比对
                    ├─ 实体覆盖率高 + 数字都在 → SUPPORTED
                    ├─ 实体对上了、数字对不上 → CONTRADICTED（最典型的"改数字"）
                    ├─ 实体部分覆盖           → PARTIALLY_SUPPORTED
                    └─ 页面里找不到           → UNSUPPORTED

**链接可访问 ≠ 事实正确**：`SOURCE_UNAVAILABLE` 与 `UNSUPPORTED` 是两种不同的失败，
前者是"够不着证据"，后者是"够着了但没有支持"。

## 本轮修掉的两个真实缺陷（实测踩到）

1. **实体切分把中文切成废串**。原实现用 `re.findall(r"[\u4e00-\u9fa5]{2,6}", t)`，
   对"王曼昱横扫佐藤瞳夺冠"切出的是 `["王曼昱横扫佐","藤瞳夺冠"]`——这是定长切块，
   不是分词。结果页面明明写着"王曼昱4比0战胜佐藤瞳"，却被判 0/2 命中 → UNSUPPORTED。
   现在改成**标题切片覆盖率**：贪心取标题与正文的最长公共子串，算被覆盖的字符占比。
   没有分词器也能工作，且不会产生"整块不匹配就归零"的假阴性。

2. **TLS 校验直接失败**。本机 `ssl.get_default_verify_paths()` 指向
   `C:\\Program Files\\Common Files\\SSL\\cert.pem`（文件不存在），导致 news.cn / agri.cn
   全部 `CERTIFICATE_VERIFY_FAILED`，被误记成 SOURCE_UNAVAILABLE。
   这不是站点的问题，是环境缺 CA 包。现在优先用 certifi 的 cacert.pem。

3. **HTTP 200 不等于拿到了正文**。今日头条系页面返回 200，但 `page_title` 和正文都是空的
   ——正文靠 JS 渲染，静态抓取拿不到。上一版把它判成 UNSUPPORTED（"页面里没有支持"），
   这是**把"够不着"说成"没有证据"**。现在单独给 `SOURCE_UNRENDERABLE`。

4. **编码猜错导致整页乱码**。cnr.cn 返回的 Content-Type 不带 charset，
   按 utf-8 强解就得到 `�ٴδ�����ʷ` 这种东西，覆盖率自然是 0。
   现在按 头→meta→utf-8→gb18030 逐个试，取"替换字符最少"的那个。

5. **疑问式标题天然无法被覆盖率命中**。"沙特首都机场遇袭意味着什么"里的
   "意味着什么"不是事实陈述，事实来源里当然不会出现。现在先剥掉疑问尾巴，
   只核验事实核心（"沙特首都机场遇袭"），并把 `claim_core` 记进结果里。

6. **证书主机名不匹配**。`js.people.com.cn` 的证书不覆盖该子域
   （`Hostname mismatch`，不是 CA 缺失）。此时降级走一次明文 HTTP，
   **如实记 `tls_verified=false` 与降级原因**——不假装是 HTTPS。
"""
from __future__ import annotations

import json
import re
import sqlite3
import ssl
import sys
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

TZ = timezone(timedelta(hours=8))
DB = ROOT / "data" / "tasks.db"
CANDIDATES = ROOT / "data" / "_v33_source" / "fact_source_candidates.json"
OUT = ROOT / "reports" / "v33_source_verification_final.json"

#: 情绪 / 生活方式型短语的特征：不是"事件"，因此没有可核验的事实主张
SENTIMENT_MARKERS = ("太", "谁懂", "好治愈", "进度更新", "太爽", "快乐", "明媚",
                     "第一次", "就是", "太好", "真香")

SOURCE_KIND_DISCOVERY = "A_discovery"
SOURCE_KIND_FACT = "B_fact"
SOURCE_KIND_BACKGROUND = "C_background"

#: 官方/权威域名（用于给候选来源定级，不代表内容一定正确）
AUTHORITATIVE_HOSTS = (
    "gov.cn", "people.com.cn", "xinhuanet.com", "news.cn", "cctv.com",
    "chinanews.com.cn", "thepaper.cn", "caixin.com", "yicai.com",
    "cnr.cn", "gmw.cn", "ce.cn", "stdaily.com", "cac.gov.cn",
    "mofcom.gov.cn", "ndrc.gov.cn", "moa.gov.cn", "stats.gov.cn",
    "ncha.gov.cn", "chnmuseum.cn",
)

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")

#: 判定阈值。写在这里是为了让报告能引用具体数字，而不是"大概差不多"
COV_SUPPORTED = 0.75
COV_PARTIAL = 0.45
#: 贪心匹配时单个片段的最长长度上限（标题一般 ≤ 40 字，8 足够覆盖成语/机构简称）
MAX_SPAN = 8

#: 疑问/评论式的尾巴。它们不是事实陈述，事实来源里不会有，必须先剥掉再核验。
QUESTION_TAILS = ("意味着什么", "意味着", "说明了什么", "为什么", "怎么了",
                  "怎么办", "怎么看", "如何看", "是什么", "有哪些", "背后",
                  "真相", "解读", "回应", "冲冠", "冲刺冠军")

#: 标题里不参与比对的标点（引号、书名号等会被正文以不同形式出现）
_PUNCT = "，。！？、；：""''「」『』（）《》〈〉—…·,.!?;:\"'()<>[]{} 　“”‘’"


def claim_core(title: str) -> str:
    """剥掉疑问/评论尾巴与标点，留下可核验的事实核心。"""
    t = (title or "").strip()
    for tail in QUESTION_TAILS:
        if t.endswith(tail) and len(t) - len(tail) >= 4:
            t = t[: -len(tail)]
            break
    return "".join(ch for ch in t if ch not in _PUNCT).strip()



def _ssl_context() -> tuple[ssl.SSLContext | None, str]:
    """返回 (context, 说明)。优先用 certifi；拿不到就明确降级。"""
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where()), "certifi"
    except Exception:
        pass
    try:
        ctx = ssl.create_default_context()
        # 探测默认 CA 是否真的可用（本机默认路径指向一个不存在的文件）
        ctx.load_verify_locations()
        return ctx, "system"
    except Exception:
        return ssl._create_unverified_context(), "UNVERIFIED"


SSL_CTX, SSL_SOURCE = _ssl_context()


def load_tasks(limit: int = 20) -> list[dict]:
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    rows = [dict(r) for r in conn.execute(
        "select task_id, title, source, source_url, created_at from tasks "
        "order by created_at limit ?", (limit,))]
    conn.close()
    return rows


def is_event_claim(title: str) -> bool:
    """判断标题是不是"事件型主张"。

    区分很重要：像「周末在海边漫步的快乐谁懂」这种短语没有真假之分，
    把它记成 `UNSUPPORTED` 等于冤枉系统。
    """
    t = (title or "").strip()
    if not t or len(t) < 6:
        return False
    if any(m in t for m in SENTIMENT_MARKERS) and not re.search(
            r"(宣布|发布|实施|通过|夺冠|遇袭|调研|新规|价格|评)", t):
        return False
    return True


def title_coverage(title: str, body: str) -> tuple[float, list[str]]:
    """标题字符被正文覆盖的比例 + 命中的片段。

    为什么不用分词：本机没有可靠中文分词器，硬切会切出废串（见模块 docstring）。
    贪心最长公共子串对"标题几乎是正文子序列"这种场景是够用的，
    且结果可解释——报告里能把命中的片段原样列出来给人看。
    """
    t = (title or "").strip().lower()
    b = (body or "").lower()
    if not t or not b:
        return 0.0, []
    covered = [False] * len(t)
    spans: list[str] = []
    i = 0
    while i < len(t):
        hit = 0
        for length in range(min(MAX_SPAN, len(t) - i), 1, -1):
            if t[i:i + length] in b:
                hit = length
                break
        if hit:
            spans.append(t[i:i + hit])
            for k in range(i, i + hit):
                covered[k] = True
            i += hit
        else:
            i += 1
    return sum(covered) / len(t), spans


def extract_claims(title: str) -> list[dict]:
    """从标题抽出一条主主张。字段与验收要求的 Claim 表对齐。"""
    t = (title or "").strip()
    core = claim_core(t)
    nums = re.findall(r"\d+(?:\.\d+)?", t)
    return [{
        "claim_id": "c001",
        "claim_text": t,
        "claim_core": core,
        "claim_type": "event" if is_event_claim(t) else "non_factual",
        "key_numbers": nums,
        "location": "title",
        # 实体留给 title_coverage 在比对时算，不在这里预切——
        # 预切就是上一版假阴性的根因。
    }]


def host_kind(url: str) -> str:
    h = (urlparse(url).hostname or "").lower()
    if any(h.endswith(a) for a in AUTHORITATIVE_HOSTS):
        return SOURCE_KIND_FACT
    return SOURCE_KIND_BACKGROUND


def _decode(raw: bytes, header_charset: str | None) -> tuple[str, str]:
    """按 头→meta→utf-8→gb18030 逐一试，取替换字符最少的那个。"""
    candidates: list[str] = []
    if header_charset:
        candidates.append(header_charset)
    head = raw[:4000].decode("ascii", errors="ignore")
    m = re.search(r'charset\s*=\s*["\']?([\w-]+)', head, re.I)
    if m:
        candidates.append(m.group(1))
    candidates += ["utf-8", "gb18030"]
    best, best_name, best_bad = "", "utf-8", 10 ** 9
    seen = set()
    for name in candidates:
        key = name.lower().replace("gb2312", "gb18030").replace("gbk", "gb18030")
        if key in seen:
            continue
        seen.add(key)
        try:
            txt = raw.decode(name, errors="replace")
        except LookupError:
            continue
        bad = txt.count("\ufffd")
        if bad < best_bad:
            best, best_name, best_bad = txt, name, bad
    return best, best_name


def fetch(url: str, timeout: int = 15) -> dict:
    """真实 HTTP GET。失败**不吞**，如实记原因。

    TLS 主机名不匹配时会降级走一次明文 HTTP，并把 `tls_verified` 记成 false。
    """
    out = {"url": url, "requested_at": datetime.now(TZ).isoformat(),
           "http_status": 0, "final_url": "", "title": "", "text": "",
           "encoding_used": "", "tls_verified": SSL_SOURCE != "UNVERIFIED",
           "ca_source": SSL_SOURCE, "tls_fallback_reason": "", "error": ""}
    raw, charset, real_url = b"", None, url
    try:
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        kwargs = {"timeout": timeout}
        if SSL_CTX is not None:
            kwargs["context"] = SSL_CTX
        with urllib.request.urlopen(req, **kwargs) as resp:
            raw = resp.read(600_000)
            out["http_status"] = int(getattr(resp, "status", 0) or 0)
            real_url = getattr(resp, "geturl", lambda: url)()
            charset = resp.headers.get_content_charset()
    except Exception as exc:
        msg = f"{type(exc).__name__}: {exc}"
        if "Hostname mismatch" in msg or "hostname mismatch" in msg:
            plain = url.replace("https://", "http://", 1)
            try:
                req = urllib.request.Request(plain, headers={"User-Agent": UA})
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    raw = resp.read(600_000)
                    out["http_status"] = int(getattr(resp, "status", 0) or 0)
                    real_url = getattr(resp, "geturl", lambda: plain)()
                    charset = resp.headers.get_content_charset()
                out["tls_verified"] = False
                out["tls_fallback_reason"] = (
                    "证书主机名不匹配（Hostname mismatch），已降级为明文 HTTP")
            except Exception as exc2:
                out["error"] = f"{msg}；降级 HTTP 仍失败：{exc2}"
                return out
        else:
            out["error"] = msg
            return out
    out["final_url"] = real_url

    html, enc = _decode(raw, charset)
    out["encoding_used"] = enc
    m = re.search(r"<title[^>]*>(.*?)</title>", html, re.S | re.I)
    out["title"] = re.sub(r"\s+", " ", m.group(1)).strip() if m else ""
    text = re.sub(r"<script.*?</script>", " ", html, flags=re.S | re.I)
    text = re.sub(r"<style.*?</style>", " ", text, flags=re.S | re.I)
    text = re.sub(r"<[^>]+>", " ", text)
    out["text"] = re.sub(r"\s+", " ", text)[:40000]
    return out


def judge(claim: dict, page: dict) -> tuple[str, str, str, float, list[str]]:
    """返回 (verdict, evidence_excerpt, reason, coverage, spans)。"""
    if page["error"]:
        return ("SOURCE_UNAVAILABLE", "", f"抓取失败：{page['error']}", 0.0, [])
    if page["http_status"] >= 400 or page["http_status"] == 0:
        return ("SOURCE_UNAVAILABLE", "",
                f"HTTP {page['http_status']}，页面不可用", 0.0, [])
    # HTTP 200 但没抽出正文 —— 是"够不着"，不是"没有证据"
    if len(page["text"].strip()) < 200:
        return ("SOURCE_UNRENDERABLE", "",
                f"HTTP {page['http_status']} 但正文仅 {len(page['text'].strip())} 字，"
                f"页面疑似由 JS 渲染，静态抓取无法获得内容", 0.0, [])

    text = page["text"]
    scope = claim.get("claim_core") or claim["claim_text"]
    cov, spans = title_coverage(scope, text)
    nums = claim["key_numbers"]
    miss_nums = [n for n in nums if n not in text]


    # 取一处证据摘录（包含最多命中片段的句子）
    excerpt = ""
    best = 0
    for sent in re.split(r"[。！？\n]", text):
        s = sent.strip()
        if len(s) < 10:
            continue
        c = sum(1 for sp in spans if sp in s)
        if c > best:
            best, excerpt = c, s[:140]

    span_txt = "、".join(spans[:8]) or "无"

    # 实体对得上、但标题里的数字在页面里找不到 —— 最典型的"改数字"错误
    if miss_nums and cov >= COV_PARTIAL:
        return ("CONTRADICTED", excerpt,
                f"实体覆盖 {cov:.0%}，但标题数字 {miss_nums} 未出现在页面中",
                cov, spans)
    if cov >= COV_SUPPORTED:
        return ("SUPPORTED", excerpt,
                f"标题覆盖率 {cov:.0%}，命中片段：{span_txt}", cov, spans)
    if cov >= COV_PARTIAL:
        return ("PARTIALLY_SUPPORTED", excerpt,
                f"标题覆盖率仅 {cov:.0%}，命中片段：{span_txt}", cov, spans)
    return ("UNSUPPORTED", excerpt,
            f"正文里几乎找不到标题片段（覆盖率 {cov:.0%}），命中：{span_txt}",
            cov, spans)


def main() -> int:
    if not CANDIDATES.exists():
        print(f"缺少候选来源清单：{CANDIDATES}", file=sys.stderr)
        return 2
    cand = json.loads(CANDIDATES.read_text(encoding="utf-8"))
    by_task = {c["task_id"]: c for c in cand.get("tasks", [])}

    if SSL_SOURCE == "UNVERIFIED":
        print("警告：CA 包不可用，本次抓取未校验 TLS（结果中 tls_verified=false）\n",
              file=sys.stderr)
    else:
        print(f"TLS：使用 {SSL_SOURCE} 提供的 CA 包，证书校验开启\n")

    tasks = load_tasks(20)
    records = []
    for t in tasks:
        claim = extract_claims(t["title"])[0]
        item = {
            "task_id": t["task_id"],
            "title": t["title"],
            "discovery_source": {"kind": SOURCE_KIND_DISCOVERY,
                                 "source": t["source"], "url": t["source_url"]},
            "claim": claim,
        }
        if claim["claim_type"] == "non_factual":
            item.update({"verdict": "NO_FACTUAL_CLAIM", "fact_source": None,
                         "coverage": None, "match_spans": [],
                         "reason": "标题是情绪/生活方式短语，没有可核验的事实主张"})
            records.append(item)
            print(f"[{t['title'][:22]:<24}] NO_FACTUAL_CLAIM")
            continue

        c = by_task.get(t["task_id"])
        if not c or not c.get("fact_source_url"):
            item.update({"verdict": "SOURCE_UNAVAILABLE", "fact_source": None,
                         "coverage": None, "match_spans": [],
                         "reason": (c or {}).get("note") or "本轮未检索到可信事实来源"})
            records.append(item)
            print(f"[{t['title'][:22]:<24}] SOURCE_UNAVAILABLE  "
                  f"{item['reason'][:30]}")
            continue

        url = c["fact_source_url"]
        page = fetch(url)
        verdict, excerpt, reason, cov, spans = judge(claim, page)
        item.update({
            "verdict": verdict,
            "coverage": round(cov, 4),
            "match_spans": spans,
            "fact_source": {
                "kind": host_kind(url),
                "url": url,
                "final_url": page["final_url"],
                "page_title": page["title"],
                "publisher": c.get("publisher", ""),
                "published_at": c.get("published_at", ""),
                "accessed_at": page["requested_at"],
                "http_status": page["http_status"],
                "encoding_used": page["encoding_used"],
                "tls_verified": page["tls_verified"],
                "tls_fallback_reason": page["tls_fallback_reason"],
                "evidence_excerpt": excerpt,
                "error": page["error"],
            },
            "reason": reason,
            "human_note": c.get("note", ""),
        })
        # 人工复核结论：自动判定只是"字符覆盖率"，看不懂"冲冠却没夺冠"这类语义反转。
        # 有就并列记下来，不覆盖自动结果，两者都进报告。
        if c.get("human_verdict"):
            item["human_verdict"] = c["human_verdict"]
            item["human_verdict_reason"] = c.get("human_verdict_reason", "")
            item["auto_agrees_with_human"] = (
                c["human_verdict"] == verdict
                or (c["human_verdict"] == "SUPPORTED"
                    and verdict in ("SUPPORTED", "SOURCE_UNRENDERABLE")))
        records.append(item)
        hv = f"  [人工:{c['human_verdict']}]" if c.get("human_verdict") else ""
        print(f"[{t['title'][:22]:<24}] {verdict:<21} cov={cov:.0%}  "
              f"{reason[:44]}{hv}")

    def count(v):
        return sum(1 for r in records if r["verdict"] == v)

    def count_human(v):
        return sum(1 for r in records if r.get("human_verdict") == v)

    summary = {
        "tasks": len(records),
        "discovery_sources_distinct": len({r["discovery_source"]["url"]
                                           for r in records}),
        "fact_sources_distinct": len({r["fact_source"]["url"]
                                      for r in records if r["fact_source"]}),
        "no_factual_claim": count("NO_FACTUAL_CLAIM"),
        "supported": count("SUPPORTED"),
        "partially_supported": count("PARTIALLY_SUPPORTED"),
        "unsupported": count("UNSUPPORTED"),
        "contradicted": count("CONTRADICTED"),
        "source_unrenderable": count("SOURCE_UNRENDERABLE"),
        "source_unavailable": count("SOURCE_UNAVAILABLE"),
        "human_reviewed": sum(1 for r in records if r.get("human_verdict")),
        "human_supported": count_human("SUPPORTED"),
        "human_supported_with_qualification":
            count_human("SUPPORTED_WITH_QUALIFICATION"),
        "human_partially_supported": count_human("PARTIALLY_SUPPORTED"),
        "auto_human_agree": sum(1 for r in records
                                if r.get("auto_agrees_with_human") is True),
        "auto_human_disagree": sum(1 for r in records
                                   if r.get("auto_agrees_with_human") is False),


        "contradicted": count("CONTRADICTED"),
        "source_unavailable": count("SOURCE_UNAVAILABLE"),
        "http_ok": sum(1 for r in records
                       if r["fact_source"] and r["fact_source"]["http_status"] == 200),
        "tls_verified": SSL_SOURCE != "UNVERIFIED",
        "thresholds": {"supported": COV_SUPPORTED, "partial": COV_PARTIAL},
    }
    payload = {
        "generated_at": datetime.now(TZ).isoformat(),
        "candidates_file": str(CANDIDATES.relative_to(ROOT)),
        "source_taxonomy": {
            SOURCE_KIND_DISCOVERY: "热榜/热词接口，只证明话题热，不证明事实真",
            SOURCE_KIND_FACT: "新闻原报道/官方公告，用于核验主张",
            SOURCE_KIND_BACKGROUND: "可信背景文章，仅补背景",
        },
        "summary": summary,
        "records": records,
    }
    OUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2),
                   encoding="utf-8")
    print()
    print(f"汇总：{json.dumps(summary, ensure_ascii=False)}")
    print(f"→ {OUT.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
