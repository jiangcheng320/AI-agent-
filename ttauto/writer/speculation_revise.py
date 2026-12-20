"""D-052 第 3 项（授权 16:45）：自动改稿——只改被标记为「推测当事实」的那一句。

规则不放宽：``FACT_SPECULATION_AS_FACT`` 的判定（``content_quality.fact_checker``）一字不改。
本模块只在审核已标记某句之后，把**那一句**交给现有 LLM 客户端改写成带客观限定、不做断言的
解读；其他句子逐字节不变（按字符区间替换，前缀与后缀原样保留）。改写结果先做本地校验
（不得新增数字、不得新增引号、不得再含推测断言词、须含限定词、不得拆成多句），不合格即失败关闭。

改写后用现有编排器的 ``revision_round`` 机制重审 1 轮（``revision_round=1``，
``allow_revision=False``），最多 1 轮。复审放行且显式 AI 标识与素材/授权判定（与闸门同一取键
``trend_id or task_id``）都通过，才把新正文写回并 QUALITY_PASSED→READY；任一不通过，
不写库、保持原状态，留给人工。
"""
from __future__ import annotations

# D-054 第 1 项（授权 18:35）：revise 只保留整句删除。``revise_task`` 不再调用 LLM（改稿费用为 0），
# 模型改写不再有进入 READY 的路径；下方 D-052/D-053 的改写校验函数只作为纯函数保留，不被 revise_task 调用。
# 删句：按完整句末标点（。！？及其后紧随的闭合引号）切句，被标记句所在的整句删除；不删标题、引语、
# 末段；每篇最多 3 句；删后下一句以「这、此、对此、因此、所以、但、不过」开头则不删。删后字数、末段
# AI 标识、C2/C3 与全部复审、素材、DB_ROLE 全部通过才写 READY，否则状态、正文与库字节都不变。
# D-055 第 1 项（授权 19:20）：删句改为结构性前提，见 ``plan_deletion``：同行同段、逐字相等并以中文句末
# 标点结尾、片段内无 ASCII . ? ! 与换行、是所在段最后一句且删后该段仍有句、下一段开头归一化后不以
# 代词/连接词（既有 7 个 + 测试列 32 个）开头；不满足即保持原状。

import json
import re
import unicodedata
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

SPECULATION_CODE = "FACT_SPECULATION_AS_FACT"
# D-065 第 2 项（负责人 12-04 15:53）：整句删除路径扩展到这两类（沿用 D-055 全部约束；只删整句、不调模型、不改写）
WITHOUT_EVIDENCE_CODE = "FACT_WITHOUT_EVIDENCE"
FAKE_QUOTE_CODE = "FACT_FAKE_QUOTE"
DELETABLE_CODES = (SPECULATION_CODE, WITHOUT_EVIDENCE_CODE, FAKE_QUOTE_CODE)
#: 单篇最多改写的句数（每句 1 次模型调用）；超过即失败关闭，留给人工
MAX_SENTENCES_PER_TASK = 3
#: 改写后须含的客观限定词（任一）
HEDGE_MARKERS = (
    "可能", "或许", "也许", "或将", "有望", "从公开信息看", "一定程度上",
    "有观点认为", "或可", "尚待观察", "仍有待", "有待",
)
_TERMINATORS = "。！？；\n!?;"
_QUOTE_PAIRS = {"「": "」", "『": "』", "“": "”", "（": "）", "(": ")"}
_QUOTE_CHARS = set("「」『』“”‘’\"'")
_NUM_RE = re.compile(r"\d+(?:\.\d+)?")

# ---- D-053 第 1 项（授权 17:45）：可验证的收窄式改写 ------------------------------
#: 唯一允许插入的保留语（另可插入标点/空白）
WHITELIST_INSERTS = ("或许", "可能", "或将", "有望", "预计", "一定程度上")
#: 不得删除的否定字
PROTECTED_NEGATIONS = "不未无没非否"
#: 不得删除的中文数字字符（含大写与「两」）
CN_NUMERAL_CHARS = "〇零一二三四五六七八九十百千万亿两壹贰叁肆伍陆柒捌玖拾佰仟"
#: 推测断言词与标点之外，最多再删几个字（防止「删掉事实」的改写）
MAX_EXTRA_DELETED_CHARS = 2
_QUOTE_OPEN_CLOSE = {"「": "」", "『": "』", "“": "”", "‘": "’", "\"": "\"", "'": "'"}

SYSTEM_PROMPT = (
    "你是新闻编辑。只改写用户给出的这一句话，且只能做两种操作："
    "（1）删除其中把推测写成结论的断言词（如「这意味着」「显然」「必将」）；"
    "（2）在合适位置插入以下限定词之一：或许、可能、或将、有望、预计、一定程度上，以及必要的逗号。"
    "除此之外原句每个字都必须原样保留、顺序不变；不得新增或改写任何其他字，"
    "不得删除数字、引号内的内容和否定词（不、未、无、没、非、否）。"
    "只输出一句话。以 JSON 输出：{\"rewritten\": \"……\"}。"
)


def _is_insertable_punct(ch: str) -> bool:
    if ch in _QUOTE_CHARS or ch in _TERMINATORS or ch == "\r":
        return False
    return ch.isspace() or unicodedata.category(ch).startswith("P")


def _protected_mask(original: str) -> List[bool]:
    """原句中不得删除的位置：阿拉伯/全角数字、中文数字、否定字、引号及引号内的内容。"""
    mask = [False] * len(original)
    closing = ""
    for i, ch in enumerate(original):
        if closing:
            mask[i] = True
            if ch == closing:
                closing = ""
            continue
        if ch in _QUOTE_OPEN_CLOSE:
            mask[i] = True
            closing = _QUOTE_OPEN_CLOSE[ch]
            continue
        if (ch.isdigit() or ch in CN_NUMERAL_CHARS or ch in PROTECTED_NEGATIONS):
            mask[i] = True
    return mask


def _free_delete_mask(original: str) -> List[bool]:
    """删除不计入额外删字数的位置：推测断言词本身、标点与空白。"""
    free = [False] * len(original)
    for w in speculation_words():
        start = original.find(w)
        while start != -1:
            for k in range(start, start + len(w)):
                free[k] = True
            start = original.find(w, start + 1)
    for i, ch in enumerate(original):
        if ch.isspace() or unicodedata.category(ch).startswith("P"):
            free[i] = True
    return free


def narrow_rewrite_check(original: str, rewritten: str) -> str:
    """字符级子序列校验：改写句必须是原句「删字 + 白名单插入」的结果。返回失败原因，空串为通过。

    - 可删除原句中的字，但阿拉伯/中文数字、引号及其内容、否定字（不未无没非否）不得删除；
    - 可插入的只有 ``WHITELIST_INSERTS`` 中的保留语与标点/空白（不含引号与句末标点）；
    - 除推测断言词与标点外，最多再删 ``MAX_EXTRA_DELETED_CHARS`` 个字；
    - 至少插入 1 个白名单保留语。
    """
    o, r = original, rewritten
    n, m = len(o), len(r)
    prot = _protected_mask(o)
    free = _free_delete_mask(o)
    INF = 10 ** 9
    # cost[i][j][f]：已消耗原句前 i 字、改写句前 j 字、是否已插入保留语 f 时的最少额外删字数
    cost = [[[INF, INF] for _ in range(m + 1)] for _ in range(n + 1)]
    cost[0][0][0] = 0
    for i in range(n + 1):
        for j in range(m + 1):
            for f in (0, 1):
                c = cost[i][j][f]
                if c >= INF:
                    continue
                if i < n and j < m and o[i] == r[j] and c < cost[i + 1][j + 1][f]:
                    cost[i + 1][j + 1][f] = c
                if i < n and not prot[i]:
                    c2 = c + (0 if free[i] else 1)
                    if c2 < cost[i + 1][j][f]:
                        cost[i + 1][j][f] = c2
                if j < m:
                    for w in WHITELIST_INSERTS:
                        if r.startswith(w, j) and c < cost[i][j + len(w)][1]:
                            cost[i][j + len(w)][1] = c
                    if _is_insertable_punct(r[j]) and c < cost[i][j + 1][f]:
                        cost[i][j + 1][f] = c
    best_any = min(cost[n][m])
    if best_any >= INF:
        return "改写不是原句「删字 + 白名单插入」的结果（新增了非白名单内容，或删除了数字/引号内容/否定词）"
    # 至少新增 1 个保留语：按出现次数比较，防止「删掉原有的可能再插回」充数
    if (cost[n][m][1] >= INF
            or sum(r.count(w) for w in WHITELIST_INSERTS) <= sum(o.count(w) for w in WHITELIST_INSERTS)):
        return "改写没有插入任何白名单保留语"
    if cost[n][m][1] > MAX_EXTRA_DELETED_CHARS:
        return (f"改写删除了推测断言词以外的 {cost[n][m][1]} 个字"
                f"（上限 {MAX_EXTRA_DELETED_CHARS}），疑似删去事实")
    return ""


def speculation_words() -> Tuple[str, ...]:
    """与审核规则同源的推测断言词表（只读引用，不改规则）。"""
    from content_quality.fact_checker import _SPECULATION
    return tuple(_SPECULATION)


def sentence_spans(text: str) -> List[Tuple[int, int]]:
    """按句末标点切句（不在引号/括号内切），返回每句去首尾空白后的 [start, end) 区间。

    与 ``fact_checker._sentences`` 同一切句口径，区间不含句末标点。"""
    spans: List[Tuple[int, int]] = []
    stack: List[str] = []
    seg_start = 0
    n = len(text or "")
    for i, ch in enumerate(text or ""):
        if ch in _QUOTE_PAIRS:
            stack.append(_QUOTE_PAIRS[ch])
        elif stack and ch == stack[-1]:
            stack.pop()
        elif ch in _TERMINATORS and not stack:
            _push_span(text, seg_start, i, spans)
            seg_start = i + 1
    _push_span(text, seg_start, n, spans)
    return spans


def _push_span(text: str, a: int, b: int, out: List[Tuple[int, int]]) -> None:
    while a < b and text[a].isspace():
        a += 1
    while b > a and text[b - 1].isspace():
        b -= 1
    if b > a:
        out.append((a, b))


def flagged_findings(review_out: Any) -> List[Any]:
    checks = getattr(review_out, "checks", None) or {}
    fc = checks.get("fact_checker") if isinstance(checks, dict) else None
    findings = list(getattr(fc, "findings", None) or [])
    return [f for f in findings if getattr(f, "code", "") == SPECULATION_CODE]


def deletable_findings(review_out: Any) -> List[Any]:
    """D-065：初审 fact_checker 中可走整句删除的标记（推测当事实 + 无依据事实 + 伪造引语）。"""
    checks = getattr(review_out, "checks", None) or {}
    fc = checks.get("fact_checker") if isinstance(checks, dict) else None
    findings = list(getattr(fc, "findings", None) or [])
    return [f for f in findings if getattr(f, "code", "") in DELETABLE_CODES]


def _paragraph_index_of(body: str, pos: int) -> int:
    """与 ``ReviewContext.paragraphs()`` 同口径（按空行分段、去空段）的段号（1 起）；不在任何段内返回 0。"""
    raw = body
    idx, start = 0, 0
    for part in raw.split("\n\n"):
        end = start + len(part)
        if part.strip():
            idx += 1
            if start <= pos < end:
                return idx
        start = end + 2
    return 0


def _resolve_d065(body: str, f: Any) -> Tuple[str, str]:
    """D-065：把「无依据事实 / 伪造引语」标记映射为正文中**唯一**的一句（逐字），返回 (句子, 不删原因)。
    定位不到唯一整句一律失败关闭，不猜。"""
    code = str(getattr(f, "code", "") or "")
    loc = str(getattr(f, "location", "") or "")
    m = re.fullmatch(r"body#(\d+)", loc)
    if not m:
        return "", f"被标记的内容不在正文段落（{loc or '未知位置'}），不删句"
    para_no = int(m.group(1))
    ev = str(getattr(f, "evidence", "") or "").strip()
    if not ev:
        return "", "标记缺少原文，无法定位，不删句"
    if "\n" in ev or "\r" in ev:
        return "", "被标记内容跨行或跨段，不删句"
    spans = sentence_spans(body)
    if code == FAKE_QUOTE_CODE:
        if body.count(ev) != 1:
            return "", "被标记引语在正文中不是唯一出现，无法唯一定位，不删句"
        pos = body.index(ev)
        if not (pos > 0 and body[pos - 1] in "「『\"“" and body[pos + len(ev):pos + len(ev) + 1] in ("」", "』", "\"", "”")):
            return "", "被标记引语在正文中不带引号，无法确认就是该引语，不删句"
        hits = [(a, b) for a, b in spans if a <= pos and pos + len(ev) <= b]
    else:
        hits = [(a, b) for a, b in spans if body[a:b] == ev]
    if len(hits) != 1:
        return "", ("无法在正文中定位被标记内容所在的整句，不删句" if not hits
                    else "被标记内容在正文中对应多句，无法唯一定位，不删句")
    a, b = hits[0]
    if _paragraph_index_of(body, a) != para_no:
        return "", f"被标记位置 {loc} 与正文中定位到的句子所在段不一致，不删句"
    return body[a:b], ""


def locate_flagged(body: str, findings: Sequence[Any]) -> Tuple[List[Tuple[int, int]], str]:
    """把每条标记定位到正文中的句子区间。定位不到、不在正文、超过上限 → 返回原因（失败关闭）。"""
    words = speculation_words()
    spans = sentence_spans(body)
    picked: List[Tuple[int, int]] = []
    for f in findings:
        loc = str(getattr(f, "location", "") or "")
        if not loc.startswith("body#"):
            return [], f"被标记的句子不在正文（{loc or '未知位置'}），不自动改写，留给人工"
        ev = str(getattr(f, "evidence", "") or "").strip()
        if not ev:
            return [], "标记缺少原句，无法定位，留给人工"
        hits = []
        for a, b in spans:
            s = body[a:b]
            if s == ev or (len(ev) >= 120 and s.startswith(ev)):
                if any(w in s for w in words):
                    hits.append((a, b))
        if not hits:
            return [], "无法在正文中定位被标记的句子，留给人工"
        for h in hits:
            if h not in picked:
                picked.append(h)
    if not picked:
        return [], "没有被标记为推测当事实的句子"
    if len(picked) > MAX_SENTENCES_PER_TASK:
        return [], f"被标记句子超过 {MAX_SENTENCES_PER_TASK} 句，不自动改写，留给人工"
    picked.sort()
    return picked, ""


def validate_rewrite(original: str, rewritten: Any) -> Tuple[str, str]:
    """校验改写结果；返回 (清洗后的句子, 失败原因)。原因非空即失败关闭。"""
    if not isinstance(rewritten, str):
        return "", "改写结果不是字符串"
    s = rewritten.strip()
    while s and s[-1] in "。！？!?；;":
        s = s[:-1].rstrip()
    if not s:
        return "", "改写结果为空"
    if any(ch in s for ch in _TERMINATORS + "\r"):
        return "", "改写结果含多句或换行"
    if len(s) > max(2 * len(original), len(original) + 40):
        return "", "改写结果过长"
    bad = [w for w in speculation_words() if w in s]
    if bad:
        return "", "改写结果仍含推测断言词：" + "、".join(bad)
    if not any(h in s for h in HEDGE_MARKERS):
        return "", "改写结果缺少客观限定词"
    new_nums = set(_NUM_RE.findall(s)) - set(_NUM_RE.findall(original))
    if new_nums:
        return "", "改写结果新增了数字：" + "、".join(sorted(new_nums))
    new_quotes = {ch for ch in s if ch in _QUOTE_CHARS} - {ch for ch in original if ch in _QUOTE_CHARS}
    if new_quotes:
        return "", "改写结果新增了引号"
    # D-053 第 1 项：字符级子序列校验（删字 + 白名单插入）
    why = narrow_rewrite_check(original, s)
    if why:
        return "", why
    return s, ""


def rewrite_sentence(client: Any, sentence: str, *, title: str = "") -> Tuple[str, str]:
    """调用现有 LLM 客户端改写一句；返回 (改写句, 失败原因)。不重试。"""
    user = (
        "请输出 JSON。只改写下面这一句，不要改动其他内容。\n"
        f"文章标题：{title}\n"
        f"原句：{sentence}"
    )
    try:
        res = client.chat(SYSTEM_PROMPT, user, json_mode=True)
    except Exception as exc:  # noqa: BLE001 — 模型异常即失败关闭，不重试
        return "", f"改写模型调用失败：{type(exc).__name__}"
    text = str(getattr(res, "text", "") or "")
    try:
        obj = json.loads(text)
    except Exception:
        return "", "改写模型返回不是合法 JSON"
    if not isinstance(obj, dict) or "rewritten" not in obj:
        return "", "改写模型返回缺少 rewritten 字段"
    return validate_rewrite(sentence, obj.get("rewritten"))


def apply_rewrites(body: str, spans: Sequence[Tuple[int, int]],
                   replacements: Sequence[str]) -> str:
    """按区间从后往前替换；区间外的字符逐字节保留。"""
    out = body
    for (a, b), rep in sorted(zip(spans, replacements), key=lambda x: -x[0][0]):
        out = out[:a] + rep + out[b:]
    return out


def delete_sentences(body: str, spans: Sequence[Tuple[int, int]]) -> str:
    """D-053 第 1 项兜底：整句删除被标记句（连同其句末标点与其后的行内空白）。

    若删后该行只剩空白，连行删去，并避免留下多余空行；其他字节不变。"""
    out = body
    for a, b in sorted(spans, key=lambda x: -x[0]):
        e = b
        if e < len(out) and out[e] in "。！？；!?;":
            e += 1
        while e < len(out) and out[e] in " \t\u3000":
            e += 1
        out = out[:a] + out[e:]
        ls = out.rfind("\n", 0, a) + 1
        le = out.find("\n", a)
        le = len(out) if le == -1 else le
        if out[ls:le].strip() == "":
            if le < len(out):
                out = out[:ls] + out[le + 1:]
                if out[max(0, ls - 2):ls] == "\n\n" and out[ls:ls + 1] == "\n":
                    out = out[:ls] + out[ls + 1:]
            else:
                out = out[:ls].rstrip("\n") if ls else ""
    return out


# ---- D-054 第 1 项：整句删除 --------------------------------------------------------
#: 完整句末标点
FULL_STOPS = "。！？!?"
#: 删句后下一句若以这些词开头（指代/承接上句），不删，保持原状
DEPENDENT_OPENERS = ("这", "此", "对此", "因此", "所以", "但", "不过")
#: 句子里出现任一即视为含引语，不删
_QUOTE_MARKS = set("「」『』“”‘’\"'")
_OPENERS_TO_SKIP = "「『“‘\"'（(【《 \t\u3000"
_CLOSE_AFTER_STOP = "」』”’\"'）)"


def full_sentence_spans(text: str) -> List[Tuple[int, int]]:
    """按完整句末标点（。！？!?）切句，返回 [start, end) 区间（含句末标点及其后紧随的闭合引号）。

    引号/括号内的句末标点不切；引号闭合且其前一字是句末标点时，在闭合引号之后切。
    换行是段落边界，句子不跨行（行内去首尾空白）。"""
    t = text or ""
    spans: List[Tuple[int, int]] = []
    stack: List[str] = []
    start = 0
    i, n = 0, len(t)
    while i < n:
        ch = t[i]
        if ch == "\n":
            _push_span(t, start, i, spans)
            stack = []
            start = i + 1
        elif ch in _QUOTE_PAIRS:
            stack.append(_QUOTE_PAIRS[ch])
        elif stack and ch == stack[-1]:
            stack.pop()
            if not stack and i > 0 and t[i - 1] in FULL_STOPS:
                end = i + 1
                while end < n and t[end] in _CLOSE_AFTER_STOP:
                    end += 1
                _push_span(t, start, end, spans)
                start = end
                i = end
                continue
        elif ch in FULL_STOPS and not stack:
            end = i + 1
            while end < n and t[end] in FULL_STOPS:
                end += 1
            _push_span(t, start, end, spans)
            start = end
            i = end
            continue
        i += 1
    _push_span(t, start, n, spans)
    return spans


def _last_paragraph_range(body: str) -> Tuple[int, int]:
    """末段（最后一个非空行）的字符区间。"""
    end = len(body)
    while True:
        ls = body.rfind("\n", 0, end) + 1
        if body[ls:end].strip():
            return ls, end
        if ls == 0:
            return 0, 0
        end = ls - 1


#: D-055 第 1 项：测试报告 qa-cloud-d94251f-report.md §1.2 列出的 32 个白名单外断文开头词（高 16、中 14、低 2）
QA_OPENERS_D055 = (
    "对于这一点", "他", "她", "其", "该", "它", "他们", "上述", "由此", "换言之", "也就是说",
    "对于这些", "就此", "鉴于此", "如此一来", "前者",
    "其实", "同时", "而", "于是", "然而", "可是", "而且", "因而", "那么", "与此同时",
    "相比之下", "尽管如此", "即便如此", "那",
    "另外", "总之",
)
#: D-056 第 2 项：测试报告 qa-cloud-7a3ff52-report.md §1.4 列出的高风险 8 个与中风险 25 个开头词（原文顺序）
QA_OPENERS_D056 = (
    "后者", "以上", "据此", "为此", "按此", "照此", "正因如此", "如此",
    "可见", "因为", "然后", "并且", "并", "也", "还", "甚至", "不仅如此", "况且", "何况",
    "届时", "当时", "随后", "相反", "反之", "否则", "自此", "从而", "进而", "继而", "故",
    "即", "亦", "彼",
)
#: 删句后下一段开头不得出现的代词/连接词（既有 7 个 + D-055 测试列的 32 个 + D-056 的 33 个）
ALL_DEPENDENT_OPENERS = DEPENDENT_OPENERS + QA_OPENERS_D055 + QA_OPENERS_D056
#: 被删片段必须以这些中文句末标点结尾
CN_FULL_STOPS = "。！？"
#: 被删片段内不得出现的 ASCII 句末符号与换行
_FORBIDDEN_IN_FRAGMENT = set(".?!\n\r")
#: 零宽字符与 BOM（归一化时去掉）
_ZERO_WIDTH = dict.fromkeys(map(ord, "\u200b\u200c\u200d\u200e\u200f\u2060\u2061\u2062\u2063\u2064"
                                     "\ufeff\u00ad\u180e\u034f"), None)
#: 常见繁体字 → 简体（覆盖开头词表涉及的字及常见承接字）
_TRAD2SIMP = str.maketrans(
    "這對點於說換鑑鑒來實時麼與儘盡總過們該為從並據則較雖個後當無給還讓變關應見將樣種屆繼進況僅隨",
    "这对点于说换鉴鉴来实时么与尽尽总过们该为从并据则较虽个后当无给还让变关应见将样种届继进况仅随")
#: D-056 第 2 项：带圈数字等编号字符（NFKC 会把 ① 变成 1，所以在 NFKC 之前识别）
_CIRCLED_NUMBER_RE = re.compile("[\u2460-\u24ff\u2776-\u2793\u3251-\u325f\u32b1-\u32bf]")
#: D-056 第 2 项：NFKC 之后的开头编号——阿拉伯/全角数字后接 。．、)）；中文数字后接 、，或括号编号的右括号
#: （（一）、(1) 的左括号已在去开头标点时去掉）
_NUMBERING_RE = re.compile(r"(?:[0-9]+[。.、)]|[一二三四五六七八九十百千零〇两]+[、,)])")


def _raw_head_skippable(ch: str) -> bool:
    """NFKC 之前可跳过的开头字符：带圈数字，或 NFKC 后不含任何字母/数字的字符（标点、空白等）。"""
    if _CIRCLED_NUMBER_RE.match(ch):
        return True
    return not any(unicodedata.category(c)[0] in ("L", "N")
                   for c in unicodedata.normalize("NFKC", ch))


def normalize_opener(text: str) -> str:
    """D-055 第 1 项 d：下一段开头的归一化——NFKC → 去零宽/BOM → 去开头标点与空白 → 繁体常见字转简体。

    D-056 第 2 项：再去掉开头编号（1. / １． / 1、/ 1) / 一、/ 一， / （一） / ① 等），可多层，
    去掉后重复上述归一化，直到开头不再变化。只会让更多开头被识别为承接词（只收紧）。"""
    s = str(text or "").translate(_ZERO_WIDTH)
    for _ in range(32):
        prev = s
        i = 0
        while i < len(s) and _raw_head_skippable(s[i]):
            i += 1
        s = unicodedata.normalize("NFKC", s[i:]).translate(_ZERO_WIDTH)
        i = 0
        while i < len(s) and not unicodedata.category(s[i])[0] in ("L", "N"):
            i += 1
        s = s[i:]
        m = _NUMBERING_RE.match(s)
        if m:
            s = s[m.end():]
        if s == prev:
            break
    return s.translate(_TRAD2SIMP)


#: D-057 第 3 项：带圈汉字数字 ㊀–㊉（NFKC 变成「一」…「十」，在 NFKC 之前识别）
_CIRCLED_IDEOGRAPH_NUMBER_RE = re.compile("[\u3280-\u3289]")
#: D-057 第 3 项：测试报告 qa-cloud-e635173 §2 列的 14 种编号（NFKC、去开头标点之后匹配）——
#: 1.1 / 1.2.3（多级）、[1] / 1】（去左括号后剩「1]」）、1:、A. / a)、Ⅰ. / ⅰ）（NFKC 为 I. / i)）、ii. / iv)、
#: 第一， / 第一、/ 第一：、第一章 / 第1条 / 第二节 / 第三部分 等、Step 1. / step 2:、(a)（去左括号后剩「a)」）、i.；
#: ㊀ 在 NFKC 之前按带圈数字跳过。
_NUMBERING_RE_D057 = re.compile(
    r"(?:[0-9]+(?:\.[0-9]+)+[.。、):\]】〕]?"
    r"|[0-9]+[\]】〕:]"
    r"|(?i:step)\s*[0-9]+[.。、):]?"
    r"|第[0-9一二三四五六七八九十百千零〇两]+(?:部分|[章节条款篇点项回卷]|[,、:])"
    r"|(?:[ivx]{2,4}|[IVX]{2,4}|[A-Za-z])[.)])")


def _normalize_opener_d057(text: str) -> str:
    """D-057 第 3 项：在 D-056 归一化基础上再去掉 14 种编号（见 ``_NUMBERING_RE_D057``）。
    只在 :func:`dependent_opener` 里与 D-056 结果取并集使用，``normalize_opener`` 本身不变。"""
    s = str(text or "").translate(_ZERO_WIDTH)
    for _ in range(32):
        prev = s
        i = 0
        while i < len(s) and (_raw_head_skippable(s[i]) or _CIRCLED_IDEOGRAPH_NUMBER_RE.match(s[i])):
            i += 1
        s = unicodedata.normalize("NFKC", s[i:]).translate(_ZERO_WIDTH)
        i = 0
        while i < len(s) and not unicodedata.category(s[i])[0] in ("L", "N"):
            i += 1
        s = s[i:]
        m = _NUMBERING_RE_D057.match(s) or _NUMBERING_RE.match(s)
        if m:
            s = s[m.end():]
        if s == prev:
            break
    return s.translate(_TRAD2SIMP)


def _opener_hit(head: str) -> str:
    for w in ALL_DEPENDENT_OPENERS:
        if head.startswith(w):
            return w
    return ""


def dependent_opener(text: str) -> str:
    """归一化后若以代词/连接词开头，返回命中的词，否则返回空串。

    D-057 第 3 项：D-056 归一化（``normalize_opener``）与 D-057 扩充编号后的归一化取并集——任一命中即
    算承接开头。D-056 已判承接的开头仍判承接，因此只会多保持原状，不会把原先不删的变成删。"""
    return _opener_hit(normalize_opener(text)) or _opener_hit(_normalize_opener_d057(text))


def _line_bounds(body: str, pos: int) -> Tuple[int, int]:
    ls = body.rfind("\n", 0, pos) + 1
    le = body.find("\n", pos)
    return ls, (len(body) if le == -1 else le)


#: D-056 第 3 项：删句后所在段的最少字数（只数字母、汉字与数字，即 Unicode L*/N* 类字符）
MIN_REMAINING_PARAGRAPH_CHARS = 15
#: D-056 第 3 项：小标题判定的长度上限（L*/N* 字数），以及「无逗号类标点的短句」所用的标点集
SUBHEADING_MAX_CHARS = 20
_CLAUSE_PUNCT = set("，、；：,;:")
_SUBHEADING_PREFIX_RE = re.compile(
    r"(?:[0-9]+[。.、)]|[一二三四五六七八九十百千零〇两]+[、,)]"
    r"|第[0-9一二三四五六七八九十百千零〇两]+[部分章节篇条点项]|#)")


def _ln_count(text: str) -> int:
    return sum(1 for ch in text if unicodedata.category(ch)[0] in ("L", "N"))


def remaining_paragraph_problem(rest: str) -> str:
    """D-056 第 3 项：删句后所在段剩余文本（``rest``）只剩小标题或不足 15 字 → 返回原因（保持原状）。

    字数口径：只数 Unicode 字母类（L*，含汉字）与数字类（N*）字符，不数标点、空白、零宽字符。
    小标题口径：剩余文本只有一句（除句尾外不含 。！？），且满足其一——
      a. 开头是编号（与第 2 项同口径：1. / １． / 1、/ 1) / 一、/ 一，/ （一）/ ① 等，另加「第X章/节/部分/篇/条/点/项」）；
      b. 以【〖[ 等括号标题或 # 开头；
      c. 全句不含逗号类标点（，、；：,;:）且不超过 20 字（同字数口径）。"""
    text = str(rest or "").strip()
    n = _ln_count(text)
    if n < MIN_REMAINING_PARAGRAPH_CHARS:
        return f"删句后所在段只剩 {n} 字（不足 {MIN_REMAINING_PARAGRAPH_CHARS} 字），不删句"
    core = text.rstrip(CN_FULL_STOPS + " \t\u3000\u00a0")
    if any(c in CN_FULL_STOPS for c in core):
        return ""
    raw = core.translate(_ZERO_WIDTH).lstrip(" \t\u3000\u00a0")
    norm = unicodedata.normalize("NFKC", raw)
    head = norm
    i = 0
    while i < len(head) and unicodedata.category(head[i])[0] not in ("L", "N") and head[i] != "#":
        i += 1
    head = head[i:]
    numbered = bool(_CIRCLED_NUMBER_RE.match(raw[:1]) or _SUBHEADING_PREFIX_RE.match(head))
    bracketed = raw[:1] in "【〖[［〔#＃"
    short_plain = n <= SUBHEADING_MAX_CHARS and not any(c in _CLAUSE_PUNCT for c in norm)
    if numbered or bracketed or short_plain:
        return "删句后所在段只剩小标题，不删句"
    return ""


#: D-057 第 4 项：删句时两侧一并去掉的零宽字符（U+200B–200D、U+2060、U+FEFF）
_DELETE_ZERO_WIDTH = frozenset("\u200b\u200c\u200d\u2060\ufeff")


def _delete_side_blank(ch: str) -> bool:
    """D-057 第 4 项：删句两侧要去掉的空白——全部 Unicode Zs 类（空格、NBSP、全角空格、U+2009、U+202F 等）、
    Tab 与零宽字符。换行（\n、\r，以及 Zl/Zp 类 U+2028/2029）不在内。"""
    return ch == "\t" or ch in _DELETE_ZERO_WIDTH or unicodedata.category(ch) == "Zs"


def delete_paragraph_end_sentences(body: str, spans: Sequence[Tuple[int, int]]) -> str:
    """D-056 第 3 项：删除段末句（区间含句末标点），并去掉删除点前后残留的空白（上一句末尾不留空白）；
    换行（含 CRLF）原样保留，其他字节不变。D-057 第 4 项：空白口径扩为 Unicode Zs、Tab 与零宽字符
    （见 :func:`_delete_side_blank`）。只影响已判可删的稿怎么删，不改变删不删。"""
    out = body
    for a, e in sorted(spans, key=lambda x: -x[0]):
        while e < len(out) and _delete_side_blank(out[e]):
            e += 1
        while a > 0 and _delete_side_blank(out[a - 1]):
            a -= 1
        out = out[:a] + out[e:]
    return out


def plan_deletion(body: str, findings: Sequence[Any], *, title: str = "",
                  ) -> Tuple[List[Tuple[int, int]], str]:
    """把被标记句映射到待删片段并检查结构性前提。返回 (区间, 不删原因)；原因非空即保持原状。

    D-055 第 1 项：全部满足才删——
    a. 被标记句在同一段、同一行内；
    b. 待删片段 = 标记内容逐字 + 一个中文句末标点（。！？），片段内无 ASCII . ? ! 与换行，
       且片段起点紧跟在本行上一句的中文句末标点之后（不从半句处开删）；
    c. 片段是所在段（行）的最后一句（其后只允许空白），删后该段至少剩一句；
    d. 下一段开头经归一化后不得以代词/连接词开头。
    其余既有条件不变：每篇最多 3 句、不删标题与引语、不删末段。

    D-065 第 2 项：``FACT_WITHOUT_EVIDENCE`` / ``FACT_FAKE_QUOTE`` 先经 :func:`_resolve_d065` 定位到唯一整句
    （定位不到唯一整句即不删），再走上面同一套结构性前提；唯一的差别是伪造引语所在句本身含引号，
    「不删引语」对**由伪造引语标记定位到的那一句**不适用（删的正是该引语所在整句）。"""
    words = speculation_words()
    fc_spans = sentence_spans(body)
    picked: List[Tuple[int, int]] = []
    quote_exempt: set = set()
    for f in findings:
        code = str(getattr(f, "code", "") or SPECULATION_CODE)
        loc = str(getattr(f, "location", "") or "")
        if not loc.startswith("body#"):
            return [], f"被标记的句子不在正文（{loc or '未知位置'}），不删句"
        if code in (WITHOUT_EVIDENCE_CODE, FAKE_QUOTE_CODE):
            ev, why = _resolve_d065(body, f)
            if why:
                return [], why
        else:
            ev = str(getattr(f, "evidence", "") or "").strip()
        if not ev:
            return [], "标记缺少原句，无法定位，不删句"
        if "\n" in ev or "\r" in ev:
            return [], "被标记句跨行或跨段，不删句"
        hits = [(a, b) for a, b in fc_spans
                if body[a:b] == ev and (code != SPECULATION_CODE or any(w in ev for w in words))]
        if len(hits) != 1:
            return [], ("无法在正文中定位被标记的句子，不删句" if not hits
                        else "被标记句在正文中出现多次，无法唯一定位，不删句")
        a, b = hits[0]
        if b >= len(body) or body[b] not in CN_FULL_STOPS:
            return [], "被标记句不以中文句末标点（。！？）结尾（跨行、跨段或半句），不删句"
        frag = body[a:b + 1]
        if any(c in _FORBIDDEN_IN_FRAGMENT for c in frag):
            return [], "待删片段含 ASCII 句末符号或换行，不删句"
        ls, le = _line_bounds(body, a)
        if b + 1 > le:
            return [], "被标记句跨行或跨段，不删句"
        if body[b + 1:le].strip():
            return [], "被标记句不是所在段的最后一句，不删句"
        before = body[ls:a].rstrip(" \t\u3000")
        if not before.strip():
            return [], "删句后所在段不剩句子，不删句"
        if before[-1] not in CN_FULL_STOPS:
            return [], "待删片段不是从完整句起点开始（前面不是中文句末标点），不删句"
        if (a, b + 1) not in picked:
            picked.append((a, b + 1))
        if code == FAKE_QUOTE_CODE:
            quote_exempt.add((a, b + 1))
    if not picked:
        return [], "没有被标记为推测当事实的句子"
    if len(picked) > MAX_SENTENCES_PER_TASK:
        return [], f"需删除的完整句超过 {MAX_SENTENCES_PER_TASK} 句，不删句"
    picked.sort()
    lines = {_line_bounds(body, a) for a, _ in picked}
    if len(lines) != len(picked):
        return [], "同一段有多处被标记句，删后该段结构无法保证，不删句"
    la, lb = _last_paragraph_range(body)
    title_n = re.sub(r"\s", "", str(title or ""))
    for a, b in picked:
        s = body[a:b]
        if any(c in _QUOTE_MARKS for c in s) and (a, b) not in quote_exempt:
            return [], "被标记句含引语，不删句"
        if la <= a < lb or la < b <= lb:
            return [], "被标记句在末段，不删句"
        s_n = re.sub(r"\s", "", s)
        if title_n and (title_n in s_n or s_n.rstrip(CN_FULL_STOPS) == title_n):
            return [], "被标记句涉及标题，不删句"
    # D-056 第 3 项：删句后所在段只剩小标题或不足 15 字 → 不删（排在既有限制之后，既有原因优先报告）
    for a, b in picked:
        ls, _ = _line_bounds(body, a)
        rest_problem = remaining_paragraph_problem(body[ls:a])
        if rest_problem:
            return [], rest_problem
    # d. 下一段（删除行之后第一个非空行）开头归一化后不得以代词/连接词开头
    for a, b in picked:
        _, le = _line_bounds(body, a)
        rest = body[le:]
        nxt = next((ln for ln in rest.split("\n") if normalize_opener(ln)), "")
        w = dependent_opener(nxt)
        if not w:
            # D-057 第 3 项：编号单独成行（如「[1]」「A.」）时，跳过去编号后为空的行再看下一行；
            # 只在 D-056 判为可删时追加检查（只收紧）
            nxt2 = next((ln for ln in rest.split("\n") if _normalize_opener_d057(ln)), "")
            w = dependent_opener(nxt2)
        if w:
            return [], f"删句后下一段以「{w}」开头（承接上文），不删句"
    return picked, ""


def _deletion_only_touches_spans(body: str, new_body: str,
                                 spans: Sequence[Tuple[int, int]]) -> bool:
    """删句结果核对：去掉全部空白后，应恰好等于原文去掉这些句子（及句末标点）后的结果。"""
    expect = body
    for a, b in sorted(spans, key=lambda x: -x[0]):
        e = b + (1 if b < len(expect) and expect[b] in "。！？；!?;" else 0)
        expect = expect[:a] + expect[e:]
    return re.sub(r"\s", "", expect) == re.sub(r"\s", "", new_body)


def _min_body_len(content_type: str) -> int:
    from content_quality.config import GENRE_LIMITS
    lim = GENRE_LIMITS.get(str(content_type or "article")) or GENRE_LIMITS["article"]
    return int(lim.micro_body_min if content_type == "micro_post" else lim.body_min)


def _releases(review_out: Any) -> bool:
    rel = bool(getattr(review_out, "releases", False))
    dec = getattr(review_out, "decision", None)
    if dec is not None:
        rel = rel or str(getattr(dec, "decision", "")).upper() == "PASS"
    return rel


def _reasons(review_out: Any) -> List[str]:
    rec = getattr(review_out, "record", None)
    reasons = list(getattr(rec, "blocking_reasons", None) or []) if rec is not None else []
    if not reasons:
        dec = getattr(review_out, "decision", None)
        reasons = list(getattr(dec, "reasons", None) or []) if dec is not None else []
    return [str(r) for r in reasons]


#: D-066（负责人 12-04 16:10，方案 A）：任务**没有任何已登记图片**时，revise 复审只豁免这三个码；
#: 豁免成功只写回删句后的正文、任务停在 QUALITY_PASSED，绝不进 READY（进 READY 只能走 gate 完整校验）。
NO_IMAGE_EXEMPT_CODES = frozenset({"MEDIA_IMAGE_MISSING", "MEDIA_REQUIRED_MISSING", "LICENSE_NO_ASSET"})


def task_has_registered_image(registry: Any, task: Any) -> bool:
    """D-066：从素材登记库判断该任务键下是否有**任何**已登记图片（不论状态，含 superseded）。
    判定不了（无登记表、查询键为空、读取异常、记录缺类型）一律按「有图」处理 → 不豁免，失败关闭。
    类型取登记记录 ``MediaAssetRecord.media_type``（库列 ``media_assets.media_type``）；
    没有该属性时才看 ``MediaAsset.kind``，两者都没有即按有图。"""
    from ttauto.media.illustrate_promote import media_key_of
    try:
        key = media_key_of(task)
        if registry is None or not key:
            return True
        records = list(registry.list_by_trend(str(key)))
        for r in records:
            kind = getattr(r, "media_type", None)
            if kind is None:
                kind = getattr(r, "kind", None)
            if not isinstance(kind, str) or not kind:
                return True
            if kind.strip().lower() == "image":
                return True
        return False
    except Exception:  # noqa: BLE001
        return True


def no_image_exempt_check(review_out: Any, *, pass_min: Optional[int]) -> Tuple[bool, str]:
    """D-066：判断复审结论在去掉 :data:`NO_IMAGE_EXEMPT_CODES` 三个码之后是否放行。
    复用审核自身的 ``content_quality.models.decide``（不改审核、不改任何检查器），任何不确定一律不豁免。"""
    import dataclasses

    from content_quality.models import CheckResult, QualityScore, decide
    from content_quality.orchestrator import ReviewOrchestrator

    if pass_min is None:
        return False, "未提供及格线，不豁免"
    rec = getattr(review_out, "record", None)
    dec = getattr(review_out, "decision", None)
    checks = getattr(review_out, "checks", None)
    score = getattr(review_out, "score", None)
    if rec is None or dec is None or not isinstance(checks, dict) or not checks:
        return False, "复审结论结构不完整，不豁免"
    if getattr(rec, "completed", False) is not True:
        return False, "复审未完整跑完，不豁免"
    if str(getattr(dec, "decision", "")) != "REJECT":
        return False, f"复审判定为 {getattr(dec, 'decision', '')}，不属于仅缺图拦截，不豁免"
    if not all(isinstance(c, CheckResult) for c in checks.values()) or not isinstance(score, QualityScore):
        return False, "复审结论类型不符，不豁免"
    blocking_codes = {f.code for c in checks.values() for f in c.blocking_findings}
    dec_codes = set(getattr(dec, "blocking_codes", None) or [])
    reasons = [str(r) for r in (getattr(rec, "blocking_reasons", None) or [])]
    if not blocking_codes or not dec_codes:
        return False, "复审没有可识别的否决码，不豁免"
    others = sorted((blocking_codes | dec_codes) - NO_IMAGE_EXEMPT_CODES)
    if others:
        return False, "复审还有其它否决码，照拦：" + "、".join(others)
    if not reasons or any(r.split("@", 1)[0] not in NO_IMAGE_EXEMPT_CODES for r in reasons):
        return False, "复审否决理由含三码以外的内容，不豁免"
    filtered = [dataclasses.replace(c, findings=[f for f in c.findings
                                                 if not (f.code in NO_IMAGE_EXEMPT_CODES and f.blocks_release)])
                for c in checks.values()]
    # 质量分：去掉否决置零；「素材」分项只由 media_checker/license_checker 的发现决定，按评分器自身公式
    # （content_quality.quality_scorer 的 _penalise/_status_factor/SCORE_WEIGHTS）用去掉三码后的发现重算，其余分项原样。
    from content_quality import quality_scorer as qs
    fmap = {c.checker: c for c in filtered}
    media_r, license_r = fmap.get("media_checker"), fmap.get("license_checker")
    if media_r is None or license_r is None:
        return False, "复审缺少素材或授权检查结果，不豁免"
    items = []
    for it in score.items:
        if it.key == "media":
            w = it.weight
            raw = qs._penalise(w, media_r, blocking=w, major=w * 0.5, minor=1)
            raw = qs._penalise(raw, license_r, blocking=w, major=w * 0.5, minor=1)
            raw *= min(qs._status_factor(media_r), qs._status_factor(license_r))
            it = dataclasses.replace(it, score=max(0.0, raw),
                                     basis=it.basis + "（D-066：无图豁免三码后按同一公式重算）")
        items.append(it)
    unvetoed = dataclasses.replace(score, items=items, vetoed_by=[])
    try:
        redo = decide(filtered, score=unvetoed,
                      high_risk=ReviewOrchestrator._high_risk(dict(checks)),
                      revision_round=1, revision_available=False, pass_min=int(pass_min))
    except Exception as exc:  # noqa: BLE001
        return False, f"豁免复判异常，不豁免：{type(exc).__name__}"
    if redo.decision != "PASS":
        return False, f"去掉三码后复判为 {redo.decision}，照拦：" + "；".join(str(r) for r in redo.reasons[:4])
    return True, ""


def revise_task(
    *,
    task: Any,
    queue: Any,
    client: Any,
    review_fn: Callable[..., Any],
    media_registry: Any = None,
    topic: Optional[dict] = None,
    c3_fn: Optional[Callable[..., Any]] = None,
    no_image_pass_min: Optional[int] = None,
) -> Dict[str, Any]:
    """对单篇 QUALITY_PASSED 稿做至多 1 轮「推测当事实」整句删除。失败一律不写库、保持原状态。

    D-054 第 1 项：不调用 ``client``（只保留「改写模型已配置」这一既有前置条件，不扩大适用范围）。"""
    from content_quality.algorithm_boundary import explicit_ai_label_ok
    from content_quality.models import compute_content_hash, draft_from_dict
    from ttauto.media.illustrate_promote import evaluate_media, media_key_of
    from ttauto.queue import QUALITY_PASSED, READY

    tid = str(getattr(task, "task_id", "") or "")
    status = str(getattr(task, "status", "") or "")
    result: Dict[str, Any] = {"task_id": tid, "ok": False, "status": status,
                              "revised": False, "promoted": False, "reason": ""}
    if status != QUALITY_PASSED:
        result["reason"] = f"只处理 QUALITY_PASSED 稿，当前状态为 {status or '空'}"
        return result
    content = dict((getattr(task, "payload", None) or {}).get("content") or {})
    if not content:
        result["reason"] = "任务还没有正文（payload.content 为空），保持原状态"
        return result
    if client is None:
        result["reason"] = "未配置改写模型，保持原状态"
        return result
    if review_fn is None:
        result["reason"] = "未配置复审，保持原状态"
        return result

    draft = draft_from_dict(content)
    body = str(draft.body or "")
    result["content_sha256_before"] = compute_content_hash(draft)

    try:
        first = review_fn(task_id=tid, draft=draft, topic=topic or {}, task=task,
                          revision_round=0)
    except Exception as exc:  # noqa: BLE001
        result["reason"] = f"初审异常，保持原状态：{type(exc).__name__}"
        return result
    flagged = deletable_findings(first)          # D-065：推测当事实 + 无依据事实 + 伪造引语
    result["flagged_count"] = len(flagged)
    result["flagged_codes"] = sorted({str(getattr(f, "code", "")) for f in flagged})
    if any(getattr(f, "code", "") != SPECULATION_CODE for f in flagged) and c3_fn is None:
        result["reason"] = "未提供 C3 校验，无依据事实/伪造引语的删句不能复验，失败关闭，保持原状态"
        return result
    if not flagged:
        result["reason"] = ("初审没有「推测当事实」标记，无需改稿，保持原状态"
                            + ("" if _releases(first) else "：" + "；".join(_reasons(first)[:6])))
        return result

    # D-054 第 1 项：只整句删除，不调用模型（llm_calls 恒为 0）
    result["llm_calls"] = 0
    spans, why = plan_deletion(body, flagged, title=str(draft.title or ""))
    if why:
        result["reason"] = why + "，保持原状态"
        return result

    originals = [body[a:b] for a, b in spans]
    new_body = delete_paragraph_end_sentences(body, spans)   # D-056 第 3 项
    expect = body
    for a, b in sorted(spans, key=lambda x: -x[0]):
        expect = expect[:a] + expect[b:]
    if re.sub(r"\s", "", expect) != re.sub(r"\s", "", new_body):
        result["reason"] = "删句越出被标记句的区间，失败关闭，保持原状态"
        return result
    result["mode"] = "delete"
    result["changes"] = [{"mode": "delete", "before": o} for o in originals]
    min_len = _min_body_len(str(content.get("content_type") or "article"))
    if len(new_body) < min_len:
        result["reason"] = (f"删句后正文 {len(new_body)} 字，低于下限 {min_len} 字，"
                            "保持原状态，留给人工")
        return result
    if not explicit_ai_label_ok(new_body):
        result["reason"] = "删句后显式 AI 标识判定未通过，保持原状态"
        return result

    new_draft = draft_from_dict(content)
    new_draft.body = new_body
    result["content_sha256_after"] = compute_content_hash(new_draft)

    # D-065 第 2 项：删句后重新走 C3（C2 = 复审内的 fact_checker，见下）。提供了 c3_fn 就必须通过；
    # 推测当事实之外的标记没有 c3_fn 时上面已失败关闭。
    if c3_fn is not None:
        try:
            c3_errors = list(c3_fn(task=task, draft=new_draft, topic=topic or {}) or [])
        except Exception as exc:  # noqa: BLE001
            c3_errors = [f"C3 异常：{type(exc).__name__}: {exc}"]
        result["c3_errors"] = c3_errors
        if c3_errors:
            result["reason"] = "删句后 C3 校验未通过，保持原状态：" + "；".join(str(e) for e in c3_errors[:6])
            return result

    try:
        second = review_fn(task_id=tid, draft=new_draft, topic=topic or {}, task=task,
                           revision_round=1)
    except Exception as exc:  # noqa: BLE001
        result["reason"] = f"删句后复审异常，保持原状态：{type(exc).__name__}"
        return result
    result["review_releases"] = _releases(second)
    if not result["review_releases"]:
        # D-066：仅当任务没有任何已登记图片时，三码豁免；成功也只写回正文、停在 QUALITY_PASSED
        exempt_ok, exempt_why = False, "任务已有登记图片或无法判定，不豁免"
        if no_image_pass_min is not None and not task_has_registered_image(media_registry, task):
            exempt_ok, exempt_why = no_image_exempt_check(second, pass_min=no_image_pass_min)
        if exempt_ok and explicit_ai_label_ok(new_body):
            new_content = dict(content)
            new_content["body"] = new_body
            try:
                queue.update_status(tid, QUALITY_PASSED, payload={
                    "content": new_content,
                    "revision": {"via": "revise", "round": 1, "mode": result.get("mode", ""),
                                 "changes": result["changes"],
                                 "content_sha256_before": result["content_sha256_before"],
                                 "content_sha256_after": result["content_sha256_after"],
                                 "no_image_exempt_codes": sorted(NO_IMAGE_EXEMPT_CODES),
                                 "note": "无图豁免三码：只写回正文，未进 READY；进 READY 须走 gate 完整校验"},
                })
            except Exception as exc:  # noqa: BLE001
                result["reason"] = f"写回失败，保持原状态：{type(exc).__name__}: {exc}"
                return result
            result.update(ok=True, revised=True, promoted=False, status=QUALITY_PASSED,
                          no_image_exempt=sorted(NO_IMAGE_EXEMPT_CODES),
                          reason=("已整句删除被标记句；任务无登记图片，复审仅豁免缺图三码后通过，"
                                  "只写回正文，仍为 QUALITY_PASSED（未进 READY，须走 illustrate-promote/gate）"))
            return result
        result["no_image_exempt_reason"] = exempt_why if not exempt_ok else "显式 AI 标识判定未通过"
        result["reason"] = "删句后复审仍未通过，保持原状态，留给人工" + (
            "：" + "；".join(_reasons(second)[:6]) if _reasons(second) else "")
        return result
    if not explicit_ai_label_ok(new_body):
        result["reason"] = "显式 AI 标识判定未通过，保持原状态（闸门拦截）"
        return result
    # D-060 第 2 项：补传稿件 payload（与 illustrate-promote 同口径），按当前引用判定素材、跳过 superseded；
    # 引用了 superseded 或找不到的素材仍失败关闭。正文改动不影响引用（引用取自 payload 的 extra/illustration 等）。
    media = evaluate_media(media_registry, media_key_of(task),
                           payload=dict(getattr(task, "payload", None) or {}))
    result["media"] = media
    if not (media.get("media_ok") and media.get("license_ok")):
        result["reason"] = "素材或授权未通过，保持原状态" + (
            "：" + "；".join(media.get("reasons") or []))
        return result

    new_content = dict(content)
    new_content["body"] = new_body
    try:
        queue.update_status(tid, READY, payload={
            "content": new_content,
            "revision": {"via": "revise", "round": 1, "mode": result.get("mode", ""),
                         "changes": result["changes"],
                         "content_sha256_before": result["content_sha256_before"],
                         "content_sha256_after": result["content_sha256_after"]},
            "ready_via": "revise",
        })
    except Exception as exc:  # noqa: BLE001
        result["reason"] = f"写回失败，保持原状态：{type(exc).__name__}: {exc}"
        return result
    result.update(ok=True, revised=True, promoted=True, status=READY,
                  reason=("已整句删除被标记句并复审通过，素材授权与显式标识均通过，"
                          "QUALITY_PASSED→READY"))
    return result


__all__ = [
    "SPECULATION_CODE", "MAX_SENTENCES_PER_TASK", "HEDGE_MARKERS", "SYSTEM_PROMPT",
    "sentence_spans", "flagged_findings", "deletable_findings", "locate_flagged",
    "WITHOUT_EVIDENCE_CODE", "FAKE_QUOTE_CODE", "DELETABLE_CODES",
    "NO_IMAGE_EXEMPT_CODES", "task_has_registered_image", "no_image_exempt_check", "validate_rewrite",
    "rewrite_sentence", "apply_rewrites", "revise_task", "speculation_words",
    "WHITELIST_INSERTS", "PROTECTED_NEGATIONS", "CN_NUMERAL_CHARS", "MAX_EXTRA_DELETED_CHARS",
    "narrow_rewrite_check", "delete_sentences",
    "FULL_STOPS", "DEPENDENT_OPENERS", "full_sentence_spans", "plan_deletion",
    "QA_OPENERS_D055", "QA_OPENERS_D056", "ALL_DEPENDENT_OPENERS",
    "MIN_REMAINING_PARAGRAPH_CHARS", "SUBHEADING_MAX_CHARS", "remaining_paragraph_problem",
    "delete_paragraph_end_sentences", "CN_FULL_STOPS", "normalize_opener", "dependent_opener",
]
