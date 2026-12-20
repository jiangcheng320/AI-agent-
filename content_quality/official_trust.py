"""官方证据的**唯一可信入口**（V4.1.4 / P0-2）。

## 这个模块解决什么

V4.1.3.1 审计确认了一条完整的伪造链路：

```
payload["extra"]["official_evidence"] = [{"title": "...", "official_source_url": "https://evil.example/fake.html", ...}]
        ↓  _collect_notices() 只做 isinstance(n, dict) 过滤，原样并入
        ↓  _verify_one() 从不校验 hostname
        ↓  verify_candidate() 判 VERIFIED
      PASS
```

也就是说，"证据"可以完全由调用方**塞进来**，与数据库毫无关系。而
``official_evidence`` 这个键在 V4.1.3 里没有身份概念：从库里查出来的 dict 和
payload 里塞进来的 dict 长得一模一样，下游无法区分。

## 解决思路：不区分"长得像"，而是区分"从哪来"

两条独立防线，缺一不可：

**① 结构校验（:func:`validate_notice`）** —— 一条记录要能当证据，必须同时满足：

| 校验项 | 为什么必须 |
|---|---|
| ``adapter_key`` 在 ``OFFICIAL_ADAPTER_REGISTRY`` 里 | 来源注册身份；未注册的 key 一律不认 |
| 链接主机名属于**该适配器自己声明**的域名 | 不是"任意 gov.cn"，而是逐适配器白名单 |
| 详情链接（若有）同一白名单 | 列表页在官方站、详情页跳去转载站的情况必须拦 |
| ``event_id`` == ``event_id_for(adapter_key, url)`` | 标识不能自造，必须由来源+链接唯一决定 |
| 标题、原文摘录非空 | 没有原文就无法"逐项核对"，只能判 EXCERPT_MISSING |
| ``fingerprint`` == ``notice_fingerprint(record)`` | 内容指纹必须自洽，改一个字就对不上 |

**② HMAC 封签（:func:`seal` / :func:`is_trusted`）**

结构校验挡不住"有心人照着结构造一条"——他只要知道 ``ccdi_notice`` 这个 key 和
一个 ``ccdi.gov.cn`` 域名就能拼出结构合法的假记录。所以还需要一条**来源证明**：

* 只有 :func:`ttauto.queue.evidence.attach_to_topic` 会调用 :func:`seal`，
  而它盖章的对象是**从数据库里重新读出来的记录**（不是调用方传进来的 dict）；
* 密钥由操作系统托管（Windows DPAPI 用户作用域 / POSIX 0600），
  **不落成明文、不进日志、不进配置**，见 :mod:`content_quality.seal_key`；
* 检查器只接受 ``is_trusted()`` 为真的记录。

于是"payload 里塞 dict"和"库里查出来"在结构上不可混淆，也不需要给表加列。

## V4.2-A / R-02：从"进程内密钥"改成"操作系统托管密钥"

V4.1.4 的密钥是 ``secrets.token_bytes(32)``，只活在进程内存 —— 安全但**跨进程
不可验证**，V4.2 拆进程时必然撞墙。现在密钥交给操作系统托管，同一个用户在
同一台机器上的任何进程、任何重启之后都能验出同一个结果。

代价是封签变成"可重放"的（旧实现进程一退出密钥就没了，天然不可重放），
所以补了两条约束：

1. **注入封签带签发时间戳并限时**（:data:`SEAL_TTL_SECONDS`），过期即拒绝；
2. **长期封签（attestation）单独一种类型**，无有效期，只用于"核实当时的通报
   长什么样"，落进 ``official_evidence.detail_json``，事后改写通报会让它对不上。

两种封签的 MAC 材料里都带类型标记，**不能互相顶替**。
"""
from __future__ import annotations

import hashlib
import hmac
import json
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from . import evidence_linkage as el
from . import seal_key

#: 封签在记录里占的键名（下划线开头，避免与业务字段撞名）
SEAL_KEY = "_trust_seal"
#: 封签算法版本，换算法时改它，旧封签自动失效
SEAL_VERSION = "v420a"

#: 注入封签的有效期（秒）。封签一旦持久化密钥，就存在"旧封签被重放"的问题 ——
#: 有效期把重放窗口压到一次审核运行的时间尺度内。
SEAL_TTL_SECONDS = 900
#: 允许的时钟偏移（秒），只用于容忍"签发方比验证方快几秒"。
SEAL_CLOCK_SKEW_SECONDS = 300

#: 两种封签，用途不同、MAC 域分离：
#:
#: * ``i``（inject）—— 注入封签。短时有效，用于"这条记录是刚从库里读出来盖章的"；
#: * ``a``（attest）—— 长期证据封签。**无有效期**，随 ``official_evidence`` 落库，
#:   用于证明"核实当时这条通报长什么样"，事后任何改写都会让它对不上。
SEAL_KIND_INJECT = "i"
SEAL_KIND_ATTEST = "a"

#: 参与封签的字段。少一个都可能被单独篡改而不破坏封签。
#:
#: 注意 ``fingerprint`` 本身已覆盖「标题|链接|发布时间|摘录」（V4.2-A / R-08），
#: 所以摘录同时受"指纹"和"封签直接覆盖 evidence_excerpt"两道保护。
_SEALED_FIELDS: Tuple[str, ...] = (
    "event_id", "adapter_key", "official_source_url", "title",
    "published_at", "evidence_excerpt", "involved_entity", "claim_code", "fingerprint",
)

#: 详情链接候选键（不同来源写法不同，取到第一个非空即可）
_DETAIL_KEYS: Tuple[str, ...] = ("detail_url", "official_detail_url")


# --------------------------------------------------------------------- 封签
def _canonical(record: Dict[str, Any], kind: str, iat: Optional[int]) -> bytes:
    """把参与封签的字段规范成稳定的字节串。

    ``sort_keys=True`` + ``ensure_ascii=False`` 保证同一份记录在任何进程、
    任何 Python 版本下都得到同一串字节。

    ``kind`` 与 ``iat`` 一并进材料：这样"注入封签"和"长期封签"的 MAC 值在
    同一个密钥下也不会互相顶替（域分离），时间戳也不能被改。
    """
    material = {k: str(record.get(k) or "") for k in _SEALED_FIELDS}
    material["_v"] = SEAL_VERSION
    material["_kind"] = kind
    if iat is not None:
        material["_iat"] = str(int(iat))
    return json.dumps(material, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":")).encode("utf-8")


def _mac(key: bytes, record: Dict[str, Any], kind: str,
         iat: Optional[int]) -> str:
    return hmac.new(key, _canonical(record, kind, iat), hashlib.sha256).hexdigest()


def seal(record: Dict[str, Any], *, kind: str = SEAL_KIND_INJECT,
         iat: Optional[int] = None) -> str:
    """给一条记录生成封签。

    密钥来自 :mod:`content_quality.seal_key`（操作系统托管、跨进程可用）；
    拿不到密钥时抛 :class:`seal_key.SealKeyError` —— **不会退化成不签名**。
    """
    key = seal_key.current()
    if kind == SEAL_KIND_ATTEST:
        return f"{SEAL_VERSION}:{SEAL_KIND_ATTEST}:{key.kid}:{_mac(key.key, record, kind, None)}"
    stamp = int(iat if iat is not None else _now_epoch())
    return (f"{SEAL_VERSION}:{SEAL_KIND_INJECT}:{key.kid}:{stamp}:"
            f"{_mac(key.key, record, kind, stamp)}")


def seal_record(record: Dict[str, Any]) -> Dict[str, Any]:
    """返回带**注入封签**的副本（不修改入参）。"""
    out = dict(record)
    out[SEAL_KEY] = seal(record, kind=SEAL_KIND_INJECT)
    return out


def attest_record(record: Dict[str, Any]) -> Dict[str, Any]:
    """返回带**长期证据封签**的副本（不修改入参）。"""
    out = dict(record)
    out[SEAL_KEY] = seal(record, kind=SEAL_KIND_ATTEST)
    return out


def _now_epoch() -> int:
    import time
    return int(time.time())


def _parse_seal(value: Any) -> Optional[Tuple[str, str, str, Optional[int]]]:
    """解析封签串 → ``(版本, 类型, kid, iat)``；格式不对返回 ``None``。"""
    text = str(value or "")
    if not text:
        return None
    parts = text.split(":")
    if len(parts) == 5 and parts[0] == SEAL_VERSION and parts[1] == SEAL_KIND_INJECT:
        try:
            iat = int(parts[3])
        except ValueError:
            return None
        if not parts[2] or not _is_hex64(parts[4]):
            return None
        return parts[0], parts[1], parts[2], iat
    if len(parts) == 4 and parts[0] == SEAL_VERSION and parts[1] == SEAL_KIND_ATTEST:
        if not parts[2] or not _is_hex64(parts[3]):
            return None
        return parts[0], parts[1], parts[2], None
    return None


def _is_hex64(text: str) -> bool:
    return len(text) == 64 and all(c in "0123456789abcdef" for c in text)


def verify_seal_detail(record: Any, *, now: Optional[int] = None,
                       kind: str = SEAL_KIND_INJECT) -> Tuple[bool, str]:
    """封签是否有效，附带**具体原因**（供审计与拒绝记录使用）。

    拒绝情形（全部失败关闭）：

    | 情形 | 原因串 |
    |---|---|
    | 没有封签字段 | ``缺少有效封签（记录不来自证据库注入通道）`` |
    | 旧版 ``v414`` 裸 64 位十六进制 | ``封签格式已升级…须从数据库重新盖章`` |
    | 类型不符（拿长期封签当注入封签） | ``封签类型不符`` |
    | kid 不在密钥环里 | ``封签密钥标识 … 不在当前密钥环`` |
    | MAC 不匹配 | ``封签校验失败（记录在盖章后被修改或签名伪造）`` |
    | 注入封签过期/来自未来 | ``封签已过期`` / ``封签时间戳异常`` |
    | 密钥不可用 | ``封签密钥不可用：…`` |
    """
    if not isinstance(record, dict):
        return False, "记录不是字典"
    raw = str(record.get(SEAL_KEY) or "")
    if not raw:
        return False, "缺少有效封签（记录不来自证据库注入通道）"

    parsed = _parse_seal(raw)
    if parsed is None:
        if _is_hex64(raw):
            return False, ("封签格式已升级（v414 → v420a）：旧版进程内封签不可跨进程"
                           "验证，须从数据库重新盖章")
        return False, "封签格式非法（无法解析）"

    _ver, got_kind, kid, iat = parsed
    if got_kind != kind:
        want = "注入封签" if kind == SEAL_KIND_INJECT else "长期证据封签"
        return False, f"封签类型不符：需要{want}"

    try:
        ring = seal_key.load()
    except seal_key.SealKeyError as exc:
        return False, f"封签密钥不可用：{exc}"
    except Exception as exc:                     # noqa: BLE001
        return False, f"封签密钥不可用：{type(exc).__name__}"

    key = ring.find(kid)
    if key is None:
        return False, f"封签密钥标识 {kid} 不在当前密钥环（可能来自其他环境或已移除）"

    if kind == SEAL_KIND_INJECT:
        stamp = int(now if now is not None else _now_epoch())
        if iat is None:
            return False, "注入封签缺少时间戳"
        if iat > stamp + SEAL_CLOCK_SKEW_SECONDS:
            return False, "封签时间戳异常（来自未来）"
        if stamp - iat > SEAL_TTL_SECONDS:
            return False, (f"封签已过期（签发 {iat}，验证 {stamp}，"
                           f"有效期 {SEAL_TTL_SECONDS}s），需重新从数据库盖章")

    expected = _mac(key.key, record, kind, iat)
    got = raw.split(":")[-1]
    if not hmac.compare_digest(got, expected):
        return False, "封签校验失败（记录在盖章后被修改或签名伪造）"
    return True, ""


def verify_seal(record: Any, *, now: Optional[int] = None) -> bool:
    """注入封签是否有效（恒定时间比较，避免时序侧信道）。"""
    return verify_seal_detail(record, now=now)[0]


def verify_attestation(record: Any) -> Tuple[bool, str]:
    """长期证据封签是否有效（**无有效期**，用于"通报自核实以来未被改写"）。"""
    return verify_seal_detail(record, kind=SEAL_KIND_ATTEST)



# --------------------------------------------------------------------- 校验
def _official_registry() -> Dict[str, Any]:
    try:
        from ttauto.collector.official import OFFICIAL_ADAPTER_REGISTRY
    except Exception:      # pragma: no cover - 采集包不可用 → 一律不认
        return {}
    return dict(OFFICIAL_ADAPTER_REGISTRY or {})


def _host_in(url_or_host: Any, domains: Sequence[str]) -> bool:
    try:
        from ttauto.collector.official import host_in
    except Exception:      # pragma: no cover
        return False
    return bool(host_in(url_or_host, domains))


def notice_url(record: Dict[str, Any]) -> str:
    return str(record.get("official_source_url") or record.get("source_url") or "").strip()


def notice_excerpt(record: Dict[str, Any]) -> str:
    """正文摘录（唯一取数口径，与指纹计算共用 :func:`evidence_linkage.notice_excerpt`）。"""
    return el.notice_excerpt(record).strip()


def validate_notice(record: Any, *, require_excerpt: bool = False) -> Tuple[bool, str]:
    """结构校验。返回 ``(是否可信, 不可信原因)``。

    只做"这条记录**有没有资格**当证据"，不做"它支不支持这段文字"——
    后者是 :func:`evidence_linkage.verify_candidate` 的事。两层职责不能混。

    ``require_excerpt=False``（默认）时**不因缺少原文摘录而拒绝**。原因是：
    详情页抓取失败（``detail_status=FAILED``）的通报仍然是一条真实的官方通报，
    把它丢弃会让结论从"该通报无原文摘录"退化成"查无通报"，反而丢了审计信息。
    缺摘录的通报在 :func:`evidence_linkage._verify_one` 里必然判
    ``EXCERPT_MISSING`` 并失败关闭，安全性不受影响。
    """
    if not isinstance(record, dict):
        return False, "记录不是字典"

    adapter_key = str(record.get("adapter_key") or "").strip()
    if not adapter_key:
        return False, "缺少 adapter_key（无法确认来源身份）"

    registry = _official_registry()
    cls = registry.get(adapter_key)
    if cls is None:
        return False, f"adapter_key {adapter_key!r} 不是已登记的官方来源"

    domains = tuple(getattr(cls, "official_domains", ()) or ())
    if not domains:
        return False, f"适配器 {adapter_key!r} 未声明官方域名白名单"

    url = notice_url(record)
    if not url:
        return False, "缺少通报链接"
    if not _host_in(url, domains):
        return False, f"链接主机名不属于 {adapter_key!r} 的官方域名 {domains}"

    for key in _DETAIL_KEYS:
        detail = str(record.get(key) or "").strip()
        if detail and not _host_in(detail, domains):
            return False, f"详情链接主机名不属于 {domains}：{detail}"

    expected_id = el.event_id_for(adapter_key, url)
    if str(record.get("event_id") or "") != expected_id:
        return False, "event_id 与 adapter_key/链接不自洽（标识被改写）"

    if not str(record.get("title") or "").strip():
        return False, "缺少通报标题"
    if require_excerpt and not notice_excerpt(record):
        return False, "缺少原文摘录（无法核对原文是否支持指控）"

    fp = str(record.get("fingerprint") or "")
    if not fp:
        return False, "缺少内容指纹"

    # V4.2-A / R-08：指纹必须覆盖正文摘录。
    # 旧指纹（裸 64 位十六进制 = v1）**不自动获得新资格** —— 它对摘录没有任何
    # 保护，放它通过等于 R-08 没修。这里必须显式拒绝并给出可执行的处置方式。
    version = el.fingerprint_version(fp)
    if not version:
        return False, "内容指纹格式非法（既非当前版本也不像历史版本）"
    if version != el.FINGERPRINT_VERSION:
        return False, (f"内容指纹版本过期（{version}，当前 {el.FINGERPRINT_VERSION}）："
                       "旧指纹不覆盖正文摘录，须重新采集或执行指纹迁移后复核")

    if fp != el.notice_fingerprint(record):
        return False, "内容指纹与标题/链接/发布时间/正文摘录不符（记录被篡改）"

    return True, ""


def is_trusted(record: Any) -> Tuple[bool, str]:
    """检查器用的总入口：结构可信 **且** 注入封签有效。

    封签无效说明这条记录不是 :func:`ttauto.queue.evidence.attach_to_topic`
    从库里取出来盖章的——最可能就是 payload 直接塞进来的。
    """
    ok, reason = validate_notice(record)
    if not ok:
        return False, reason
    ok, reason = verify_seal_detail(record, kind=SEAL_KIND_INJECT)
    if not ok:
        return False, reason
    return True, ""


def strip_seal(record: Dict[str, Any]) -> Dict[str, Any]:
    """去掉封签字段（写库/落报告时用，避免把内部实现细节带出去）。"""
    return {k: v for k, v in dict(record or {}).items() if k != SEAL_KEY}


def filter_trusted(items: Iterable[Any]) -> Tuple[List[Dict[str, Any]], List[Dict[str, str]]]:
    """把一批记录分成"可信"与"被拒"两组，被拒的带上原因（供审计/报告）。"""
    trusted: List[Dict[str, Any]] = []
    rejected: List[Dict[str, str]] = []
    for item in items or ():
        ok, reason = is_trusted(item)
        if ok:
            trusted.append(item)  # type: ignore[arg-type]
            continue
        rejected.append({
            "reason": reason,
            "adapter_key": str((item or {}).get("adapter_key") or "")
            if isinstance(item, dict) else "",
            "url": notice_url(item) if isinstance(item, dict) else "",
            "title": str((item or {}).get("title") or "")[:80]
            if isinstance(item, dict) else "",
        })
    return trusted, rejected


def filter_validated(items: Iterable[Any]) -> Tuple[List[Dict[str, Any]], List[Dict[str, str]]]:
    """只做结构校验、不要求封签的版本。

    用途：``evidence.verify()`` 收到的通报可能来自库里的原始行（尚未盖章），
    这时要求封签没有意义；而"这条记录的结构是否自洽"仍然必须校验。
    真正的放行闸门在检查器里，走的是带封签的 :func:`filter_trusted`。
    """
    trusted: List[Dict[str, Any]] = []
    rejected: List[Dict[str, str]] = []
    for item in items or ():
        ok, reason = validate_notice(item)
        if ok:
            trusted.append(item)  # type: ignore[arg-type]
            continue
        rejected.append({
            "reason": reason,
            "adapter_key": str((item or {}).get("adapter_key") or "")
            if isinstance(item, dict) else "",
            "url": notice_url(item) if isinstance(item, dict) else "",
        })
    return trusted, rejected


#: 审核层认可的官方域名 —— **只列具体站点，禁止 ``gov.cn`` 这类泛域**。
#: 泛域 ``gov.cn`` 的后果：``notccdi.gov.cn``、``fake.abc.gov.cn`` 都能通过
#: ``host_matches`` 的后缀匹配，等于把整个 gov.cn 空间都当成官方来源。
OFFICIAL_DOMAINS: Tuple[str, ...] = (
    "ccdi.gov.cn",       # 中央纪委国家监委
    "12388.gov.cn",      # 中央纪委举报网站
    "spp.gov.cn",        # 最高人民检察院
    "court.gov.cn",      # 最高人民法院
    "mps.gov.cn",        # 公安部
    "moj.gov.cn",        # 司法部
    "npc.gov.cn",        # 全国人大
    "samr.gov.cn",       # 市场监管总局
)


def registry_domains() -> Tuple[str, ...]:
    """已登记官方适配器声明的域名并集（供报告核对白名单一致性）。"""
    out = set()
    for cls in _official_registry().values():
        out.update(tuple(getattr(cls, "official_domains", ()) or ()))
    return tuple(sorted(out))


def is_official_url(url: Any) -> bool:
    """链接主机名是否属于审阅层认可的官方域名。

    **不包含泛域 ``gov.cn``**：``host_matches`` 是后缀匹配，放过 ``gov.cn``
    等于把整个 gov.cn 空间都当成官方来源。
    """
    return any(_host_in(url, (d,)) for d in OFFICIAL_DOMAINS)


def describe() -> Dict[str, Any]:
    """守卫配置摘要（写进报告，便于复核"白名单有没有被悄悄放宽"）。

    V4.2-A：加上封签密钥状态。**只有 kid 与保护方式，没有密钥材料。**
    """
    return {
        "seal_version": SEAL_VERSION,
        "seal_kinds": {"inject": SEAL_KIND_INJECT, "attest": SEAL_KIND_ATTEST},
        "seal_ttl_seconds": SEAL_TTL_SECONDS,
        "seal_clock_skew_seconds": SEAL_CLOCK_SKEW_SECONDS,
        "sealed_fields": list(_SEALED_FIELDS),
        "fingerprint_version": el.FINGERPRINT_VERSION,
        "seal_key": seal_key.status(),
        "adapter_keys": sorted(_official_registry()),
        "registry_domains": list(registry_domains()),
        "reviewer_domains": list(OFFICIAL_DOMAINS),
        "generic_gov_cn_allowed": False,
    }


__all__ = [
    "SEAL_KEY", "SEAL_VERSION", "OFFICIAL_DOMAINS",
    "SEAL_TTL_SECONDS", "SEAL_CLOCK_SKEW_SECONDS",
    "SEAL_KIND_INJECT", "SEAL_KIND_ATTEST",
    "seal", "seal_record", "attest_record", "verify_seal", "verify_seal_detail",
    "verify_attestation", "is_trusted", "strip_seal",
    "validate_notice", "filter_trusted", "filter_validated",
    "notice_url", "notice_excerpt", "registry_domains", "is_official_url",
    "describe",
]
