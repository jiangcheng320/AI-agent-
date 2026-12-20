"""D-068 第 1 项（负责人 12-04 18:03）：同事件去重，在选题/入队阶段（任何模型调用之前）确定性判定。

判定对象：候选任务的标题（采集标题 + 来源新闻标题）与比对集合里每条任务的标题（采集标题、来源新闻标题、
已生成稿件标题）。比对集合 = 当天（按队列时区）已入选/入队的任务 + 跨天已发布的任务。

关键实体（全部确定性、不调模型；不用来源链接——头条热榜等来源的 source_url 是同一个榜单页，按链接判会误杀）：
- 比分：``8-2`` / ``8:2`` / ``8比2`` → ``s:8-2``；序数/轮次：``八连胜`` / ``24强`` → ``o:八连胜``；
- 英文词（≥2 字母，如 NBA）→ ``w:nba``；其余数字 → ``n:15``；
- 中文连续片段的二字组（去掉少量泛用二字组，见 :data:`STOP_BIGRAMS`），覆盖队名/人名/赛事/地点。

同一事件 ⇔ 共享实体数 ≥ :data:`MIN_SHARED` 且 共享数/较小一方实体数 ≥ :data:`OVERLAP_THRESHOLD`，
且不存在「双方都有比分或序数/轮次、却一个都不相同」的否决（同一系列赛的不同场次）。阈值写死在代码里（不改 config.yaml）。

读不到比对集合（查库异常、记录格式坏）→ 抛 :class:`DedupUnavailable`，调用方失败关闭（不入队）。
``publish_ledger`` 表不存在 = 本库从未发布过（发布模块按需建表），按空集处理；其它读取异常一律失败关闭。
"""
from __future__ import annotations

import json
import re
import unicodedata
from datetime import datetime, timezone as _tz
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

#: 阈值（D-068，写死；改动须进 DECISIONS）
OVERLAP_THRESHOLD = 0.30
MIN_SHARED = 5
RULE_VERSION = "d068-2026-12-04.1"
CODE_DUPLICATE = "TOPIC_EVENT_DUPLICATE"
CODE_UNAVAILABLE = "TOPIC_EVENT_DEDUP_UNAVAILABLE"

#: 泛用二字组：出现在大量不同事件标题里，不作为「关键实体」
STOP_BIGRAMS = frozenset({
    "中国", "全国", "国际", "比赛", "赛事", "选手", "记者", "今日", "日电", "新闻",
})

#: 当天「已入选/已入队」的状态（候选为 COLLECTED 时全部计入；候选已是 SELECTED 时不计 SELECTED 同侪，避免互锁）
ACTIVE_STATUSES = frozenset({
    "SELECTED", "GENERATING", "CONTENT_GENERATED", "FACT_CHECKING", "QUALITY_CHECKING",
    "COMPLIANCE_CHECKING", "MEDIA_CHECKING", "SECOND_REVIEW", "REVISION_REQUIRED",
    "QUALITY_PASSED", "NEEDS_HUMAN", "READY", "RUNNING", "PUBLISHING", "PUBLISHED", "UNKNOWN",
})
#: 跨天「已发布」：任务状态（UNKNOWN = 发布结果不明，按已发布处理）
PUBLISHED_STATUSES = frozenset({"PUBLISHING", "PUBLISHED", "UNKNOWN"})
#: 发布台账里占名额的状态（与 publisher.gate._OCCUPYING 同口径）
LEDGER_PUBLISHED = ("RESERVED", "DONE", "UNKNOWN")

_SCORE_RE = re.compile(r"(\d{1,3})\s*(?:-|:|比)\s*(\d{1,3})")
#: 序数/轮次实体：「八连胜」「四强」「24强」「第3轮」等，用于「双方都有、却完全不同」的否决
_ORDINAL_RE = re.compile(r"([一二两三四五六七八九十百\d]+)(连胜|连败|连冠|强|轮|局|届)")
_WORD_RE = re.compile(r"[a-z]{2,}")
_NUM_RE = re.compile(r"\d+")
_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]+")


class DedupUnavailable(RuntimeError):
    """比对集合读不到 → 失败关闭。"""


def _norm(text: Any) -> str:
    return unicodedata.normalize("NFKC", str(text or "")).lower()


def entities(text: Any) -> Set[str]:
    t = _norm(text)
    out: Set[str] = set()
    for a, b in _SCORE_RE.findall(t):
        out.add(f"s:{int(a)}-{int(b)}")
    for num, unit in _ORDINAL_RE.findall(_SCORE_RE.sub(" ", t)):
        out.add(f"o:{num}{unit}")
    t2 = _SCORE_RE.sub(" ", t)
    for w in _WORD_RE.findall(t2):
        out.add("w:" + w)
    for n in _NUM_RE.findall(t2):
        out.add("n:" + str(int(n)))
    for run in _CJK_RUN_RE.findall(t2):
        for i in range(len(run) - 1):
            bg = run[i:i + 2]
            if bg not in STOP_BIGRAMS:
                out.add(bg)
    return out


def compare(a: Any, b: Any) -> Dict[str, Any]:
    ea, eb = entities(a), entities(b)
    shared = ea & eb
    small = min(len(ea), len(eb))
    ratio = (len(shared) / small) if small else 0.0
    # 区分性实体（比分、序数/轮次）：双方都有却一个不同 → 否决（同一系列赛的不同场次）
    sa = {x for x in ea if x.startswith(("s:", "o:"))}
    sb = {x for x in eb if x.startswith(("s:", "o:"))}
    veto = bool(sa and sb and not (sa & sb))
    dup = (len(shared) >= MIN_SHARED and ratio >= OVERLAP_THRESHOLD and not veto)
    return {"duplicate": dup, "shared": sorted(shared), "ratio": round(ratio, 4), "score_veto": veto}


def titles_of(task: Any) -> List[str]:
    """候选/同侪可比对的标题：采集标题、来源新闻标题、已生成稿件标题（去重、去空）。"""
    payload = getattr(task, "payload", None) or {}
    if not isinstance(payload, dict):
        payload = {}
    cands = [getattr(task, "title", None)]
    news = payload.get("news")
    if isinstance(news, dict):
        cands.append(news.get("title"))
    content = payload.get("content")
    if isinstance(content, dict):
        cands.append(content.get("title"))
    out: List[str] = []
    for c in cands:
        s = str(c or "").strip()
        if s and s not in out:
            out.append(s)
    return out


def find_duplicate(candidate: Any, peers: Iterable[Tuple[str, Any]]) -> Optional[Dict[str, Any]]:
    """``peers`` 为 (来源标签, 任务) 序列。返回第一条判为同一事件的同侪说明；没有返回 None。"""
    cid = str(getattr(candidate, "task_id", "") or "")
    ctitles = titles_of(candidate)
    for label, peer in peers:
        pid = str(getattr(peer, "task_id", "") or "")
        if pid and pid == cid:
            continue
        best = None
        for ct in ctitles:
            for pt in titles_of(peer):
                r = compare(ct, pt)
                if r["duplicate"] and (best is None or r["ratio"] > best[0]["ratio"]):
                    best = (r, pt, ct)
        if best is not None:
            r, pt, ct = best
            return {"task_id": pid, "status": str(getattr(peer, "status", "")), "set": label,
                    "basis": "title_entities", "peer_title": pt, "candidate_title": ct,
                    "shared": r["shared"], "ratio": r["ratio"]}
    return None


def _local_day(ts: Any, tzname: str) -> str:
    from zoneinfo import ZoneInfo
    s = str(ts or "").strip()
    if not s:
        return ""
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return ""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=ZoneInfo(tzname))
    return dt.astimezone(ZoneInfo(tzname)).date().isoformat()


def _today(tzname: str, now: Any = None) -> str:
    from zoneinfo import ZoneInfo
    if isinstance(now, datetime):
        dt = now if now.tzinfo else now.replace(tzinfo=ZoneInfo(tzname))
    elif now:
        d = _local_day(now, tzname)
        if not d:
            raise DedupUnavailable(f"判定时钟无法解析：{now!r}")
        return d
    else:
        dt = datetime.now(_tz.utc)
    return dt.astimezone(ZoneInfo(tzname)).date().isoformat()


def collect_peers(queue: Any, candidate: Any, *, now: Any = None) -> List[Tuple[str, Any]]:
    """当天已入选/入队 + 跨天已发布。读取异常 → :class:`DedupUnavailable`。"""
    from .models import Task
    tzname = str(getattr(queue, "timezone", "") or "Asia/Shanghai")
    try:
        today = _today(tzname, now)
        conn = queue.conn
        rows = conn.execute("SELECT * FROM tasks").fetchall()
        tasks = [Task.from_row(r) for r in rows]
    except DedupUnavailable:
        raise
    except Exception as exc:  # noqa: BLE001
        raise DedupUnavailable(f"读取任务表失败：{type(exc).__name__}: {exc}") from exc
    try:
        ledger_ids = {str(r[0]) for r in conn.execute(
            "SELECT task_id FROM publish_ledger WHERE status IN (?, ?, ?)", LEDGER_PUBLISHED).fetchall()}
    except Exception as exc:  # noqa: BLE001
        if "no such table" in str(exc).lower() and "publish_ledger" in str(exc).lower():
            ledger_ids = set()
        else:
            raise DedupUnavailable(f"读取发布台账失败：{type(exc).__name__}: {exc}") from exc
    cstatus = str(getattr(candidate, "status", "") or "")
    active = set(ACTIVE_STATUSES) - ({"SELECTED"} if cstatus == "SELECTED" else set())
    out: List[Tuple[str, Any]] = []
    for t in tasks:
        if t.task_id == getattr(candidate, "task_id", None):
            continue
        label = ""
        if t.status in PUBLISHED_STATUSES or t.task_id in ledger_ids:
            label = "published"
        elif t.status in active:
            day = _local_day(t.updated_at, tzname) or _local_day(t.created_at, tzname)
            if not day or day == today:      # 时间读不出 → 保守计入
                label = "today"
        if not label:
            continue
        if "_raw" in (t.payload or {}) or "_value" in (t.payload or {}):
            raise DedupUnavailable(f"任务 {t.task_id[:8]} 的 payload 无法解析，比对集合不完整")
        out.append((label, t))
    return out


def check(queue: Any, candidate: Any, *, now: Any = None) -> Optional[Dict[str, Any]]:
    """返回同事件命中说明（含 code）；没有返回 None；读不到比对集合抛 :class:`DedupUnavailable`。"""
    hit = find_duplicate(candidate, collect_peers(queue, candidate, now=now))
    if hit is None:
        return None
    hit["code"] = CODE_DUPLICATE
    hit["rule_version"] = RULE_VERSION
    hit["threshold"] = {"overlap": OVERLAP_THRESHOLD, "min_shared": MIN_SHARED}
    return hit


def reason_text(hit: Dict[str, Any]) -> str:
    where = "跨天已发布" if hit.get("set") == "published" else "当天已入选"
    basis = f"标题关键实体重合 {hit.get('ratio')}（共享 {'、'.join(hit.get('shared') or [])}）"
    return (f"{CODE_DUPLICATE}：与{where}任务 {str(hit.get('task_id'))[:8]}（{hit.get('status')}，"
            f"《{hit.get('peer_title')}》）为同一事件，{basis}，跳过不入队")


__all__ = [
    "OVERLAP_THRESHOLD", "MIN_SHARED", "RULE_VERSION", "CODE_DUPLICATE", "CODE_UNAVAILABLE",
    "STOP_BIGRAMS", "ACTIVE_STATUSES", "PUBLISHED_STATUSES", "LEDGER_PUBLISHED",
    "DedupUnavailable", "entities", "compare", "titles_of", "find_duplicate", "collect_peers",
    "check", "reason_text",
]
