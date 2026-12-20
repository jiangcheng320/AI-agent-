"""§13 放行闸门：**唯一**允许把内容送去发布的地方。

为什么不能只看数据库里的 ``READY``：
    ``READY`` 是"本地可用"的历史状态，它可能：
      * 是在审核体系上线之前打的；
      * 是在内容被改过之后仍然残留的；
      * 是在素材授权后来过期的情况下留下的。
    所以发布前必须**重新执行**本闸门：重新算内容哈希、重新比对审核记录、
    重新检查素材与配额。**旧 READY 不构成任何放行理由。**

11 项前置条件（少一项都不放行）：
    1  任务存在且状态为 READY
    2  体裁可判定
    3  存在审核记录
    4  该记录对应**当前**内容哈希
    5  记录完整跑完（completed=true）
    6  最终判定为 PASS
    7  无 blocking 原因
    8  事实核验无未核验项
    9  素材/版权检查通过（需要素材时）
    10 合规检查通过且未命中高风险（V4.0 高风险 = 无条件拒绝）
    11 需要双审时已完成双审
    12 AI 生成标注已勾选（如要求）
    13 当日发布配额尚有余量、且该任务未被占用

V4.2-A.3 / R-14：再加一层「发布前最终证据复核」（:meth:`_final_evidence_review`）：

    14 选题审核记录存在且有效（四要素 + 规则库版本）
    15 官方证据链完整且复核通过（通报仍有效、未撤销/更正、长期封签可验）
    16 封签密钥可用（密钥没了，封签这一层语义即失效）

这一层的存在理由：``READY`` 是**历史账**，它只记得"进 SELECTED 那刻证据链是好的"，
不记得"此刻是否还是好的"。通报被更正、证据被撤销之后，``status`` 不会自己变，
所以发布前必须重新推导一遍。详见 :meth:`_final_evidence_review` 的说明。

V4.2-A.4 / N-2：**拒绝原因不再截断**。

    拒绝原因的用途有两个，以前被混为一谈：

    | 用途 | 要求 | 载体 |
    |---|---|---|
    | 内部判定 / 归因 / 审计 | **完整**、可逐条追溯 | ``GateResult.reasons``、``GateResult.checks``、``ReleaseBlockedError.reasons`` |
    | 界面/CLI 摘要 | 可以短，但**必须说明省略了多少条** | :func:`format_reasons` / ``GateResult.summary()`` |

    旧实现把这两件事都塞进 ``"；".join(reasons[:5])``：既截断了内部原因，
    又在界面上不作任何提示。本阶段把"完整"和"摘要"拆成两个显式的 API，
    任何地方想缩略都必须自己调 :func:`format_reasons` 并带上省略条数。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Dict, List, Optional

from .license_binding import compute_sha256
from .license_policy import structured_publish_candidate
from .models import DECISION_PASS, canonical_json, compute_content_hash
from .video_release_hold import release_hold

CHECKER = "release_gate"


def _second_review_passed(record: Any) -> bool:
    """Require explicit non-simulated affirmative review evidence."""
    if not isinstance(record, dict):
        return False
    review = record.get("reviewer_results")
    return (isinstance(review, dict)
            and review.get("available") is True
            and review.get("simulated") is False
            and review.get("verdict") == "PASS")

def _second_review_evidence_passed(record: Any) -> bool:
    """A summary is insufficient: require one consistent affirmative detail."""
    if not _second_review_passed(record):
        return False
    review = record["reviewer_results"]
    checks = record.get("checks")
    if not isinstance(checks, list) or any(not isinstance(c, dict) for c in checks):
        return False
    matches = [c for c in checks if c.get("checker") == "independent_reviewer"]
    if len(matches) != 1:
        return False
    check = matches[0]
    if check.get("status") != "PASS" or check.get("findings") != [] or check.get("error") != "":
        return False
    data = check.get("data")
    if not isinstance(data, dict) or data.get("available") is not True or data.get("simulated") is not False:
        return False
    detail = data.get("second_review")
    if not isinstance(detail, dict) or not _second_review_passed({"reviewer_results": detail}):
        return False
    for key in ("model", "provider"):
        value = detail.get(key)
        if not isinstance(value, str) or not value.strip() or value != review.get(key) or value != data.get(key):
            return False
    for evidence in (review, detail):
        if (type(evidence.get("issue_count")) is not int or evidence["issue_count"] != 0
                or evidence.get("issues") != [] or evidence.get("unsupported_claims") != []
                or evidence.get("title_body_consistent") is not True or evidence.get("error") != ""):
            return False
    return True


#: 「可信」的置位令牌。只有本模块内的 ``check_task`` / ``check_by_task_id``
#: 持有它；外部拿不到，因此无法把 ``trusted=True`` 变成放行开关（B-027）。
_TRUSTED_TOKEN = object()
_NO_EXPECTED_RECORD = object()

#: 「给人看的摘要」默认展示条数（V4.2-A.4 / N-2）。
#:
#: 它**只**作用于展示层。任何结构化字段 —— ``GateResult.reasons``、
#: ``ReleaseBlockedError.reasons`` —— 都必须保留**完整**拒绝原因，
#: 不得用这个常量对内部判定结果做截断。
#:
#: 起因：V4.2-A.3 之前 ``publisher`` 里写死 ``result.reasons[:5]``，
#: 第 6 条之后的拒绝原因在异常消息、日志、台账里**全部消失**，
#: 现场只能看到"被拒了"却看不到"还因为什么被拒"，事后无法归因。
DISPLAY_REASON_LIMIT = 5


def format_reasons(reasons: Any, *, limit: Optional[int] = None,
                   sep: str = "；") -> str:
    """把原因列表格式化成文本。

    ``limit=None``（默认）→ **全部保留**，供内部判定/结构化日志使用。
    ``limit=N`` → 只输出前 N 条，并**显式标注**被省略的条数，
    绝不会像旧实现那样"悄悄截断"。
    """
    items = [str(r).strip() for r in (reasons or []) if str(r).strip()]
    if not items:
        return ""
    if limit is None or int(limit) <= 0 or len(items) <= int(limit):
        return sep.join(items)
    head = sep.join(items[: int(limit)])
    omitted = len(items) - int(limit)
    return f"{head}{sep}（另有 {omitted} 条未展示，完整原因见 reasons 字段）"


class ReleaseBlockedError(RuntimeError):
    """闸门拒绝放行。**调用方不得吞掉这个异常。**

    V4.2-A.4 / N-2：异常不再只携带"前 5 条原因"的一句话。除了消息文本本身
    不截断之外，还挂三个结构化属性：

    ``reasons``        完整拒绝原因（与 ``GateResult.reasons`` 逐条一致）
    ``failed_checks``  完整未通过检查项（``name`` / ``ok`` / ``detail``）
    ``result``         闸门原始 ``GateResult``（含全部 ``checks``）

    调用方若只想给界面看摘要，自己调 :func:`format_reasons` 并标注省略条数，
    而不是在异常构造处就把信息丢掉。
    """

    def __init__(self, message: str, *,
                 reasons: Optional[List[str]] = None,
                 failed_checks: Optional[List[Dict[str, Any]]] = None,
                 result: Any = None) -> None:
        super().__init__(message)
        self.reasons: List[str] = [str(r) for r in (reasons or [])]
        self.failed_checks: List[Dict[str, Any]] = [
            dict(c) for c in (failed_checks or [])]
        self.result = result


@dataclass
class GateCheck:
    name: str
    ok: bool
    detail: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {"name": self.name, "ok": self.ok, "detail": self.detail}


@dataclass
class GateResult:
    ok: bool
    content_id: str = ""
    checks: List[GateCheck] = field(default_factory=list)
    reasons: List[str] = field(default_factory=list)
    content_sha256: str = ""
    review_version: int = 0
    #: 入参是否全部来自可信存储（队列 / 审核记录 / 素材库）。
    #: ``False`` 表示至少有一项是调用方自报的 —— 这种结果只能用于诊断，不能用于放行。
    trusted: bool = False
    #: 可信路径下参与判定的素材摘要，供审计追溯
    assets: List[Dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "ok": self.ok,
            "content_id": self.content_id,
            "content_sha256": self.content_sha256,
            "review_version": self.review_version,
            "checks": [c.to_dict() for c in self.checks],
            "reasons": list(self.reasons),
            "trusted": self.trusted,
            "assets": [dict(a) for a in self.assets],
            "gate": CHECKER,
        }

    # ------------------------------------------------------------------
    # V4.2-A.4 / N-2：完整原因 vs 界面摘要
    # ------------------------------------------------------------------
    def failed_checks(self) -> List["GateCheck"]:
        """**全部**未通过的检查项。这里不做任何截断。"""
        return [c for c in self.checks if not c.ok]

    def failed_check_names(self) -> List[str]:
        return [c.name for c in self.failed_checks()]

    def block_reason_map(self) -> Dict[str, str]:
        """``检查项名 → 失败说明``。同名检查项保留**全部**说明（不覆盖、不丢弃）。"""
        out: Dict[str, str] = {}
        for c in self.failed_checks():
            detail = str(c.detail or "")
            if c.name in out and detail and detail not in out[c.name]:
                out[c.name] = f"{out[c.name]}｜{detail}"
            elif detail:
                out[c.name] = detail
            else:
                out.setdefault(c.name, "")
        return out

    def format_reasons(self, *, limit: Optional[int] = None,
                       sep: str = "；") -> str:
        """完整原因文本。``limit`` 只供界面摘要用，默认不截断。"""
        return format_reasons(self.reasons, limit=limit, sep=sep)

    def summary(self, *, limit: int = DISPLAY_REASON_LIMIT) -> Dict[str, Any]:
        """**界面摘要**：明确标注被省略多少条，而不是悄悄截断。

        内部归因、审计台账必须直接读 ``reasons`` / ``checks``，不要读这里。
        """
        cap = max(int(limit), 0)
        return {
            "ok": self.ok,
            "trusted": self.trusted,
            "checks_total": len(self.checks),
            "checks_failed": len(self.failed_checks()),
            "failed_names": self.failed_check_names(),
            "reasons_total": len(self.reasons),
            "reasons_preview": list(self.reasons[:cap]),
            "reasons_omitted": max(len(self.reasons) - cap, 0),
        }


def _draft_text_hashes(draft: Any) -> set:
    """草稿里"会被读者看到"的文本的 sha256 集合（V4.2-B1.2 自证复核用）。

    与 ``news.content_sha256`` 比对的是**同一算法、同一原文**：
    若某个哈希与正文哈希相同，说明这份所谓原文就是本任务模型的输出。
    """
    import hashlib

    out: set = set()

    def push(value: Any) -> None:
        if isinstance(value, str) and value.strip():
            out.add(hashlib.sha256(value.encode("utf-8")).hexdigest())

    for name in ("title", "body", "summary", "opening", "video_caption"):
        push(getattr(draft, name, ""))
    try:
        push(draft.text_for_review())
    except Exception:                              # pragma: no cover
        pass
    for item in (getattr(draft, "subtitles", None) or []):
        push(item)
    return out


class ReleaseGate:
    """放行闸门。**无状态、可重复调用、每次都必须重新算。**

    V3.3.1 起有两条入口，**只有一条能真正放行**：

    ``check_by_task_id(task_id)``    ← 唯一可信路径。只需要一个 id，
                                       状态、内容、哈希、审核记录、素材全部由闸门自己去读。
    ``check(...)``                   ← 诊断路径。入参由调用方提供，``trusted=False``，
                                       **不得**作为发布依据（B-027 的教训）。
    """

    def __init__(self, recorder: Any, *, timezone: str = "Asia/Shanghai",
                 task_queue: Any = None, media_registry: Any = None,
                 require_media_types: Any = None,
                 publish_daily_cap: int = 10,
                 platform_cite_ai: bool = False) -> None:
        self.recorder = recorder
        self.timezone = timezone
        #: 可信任务存储（需实现 ``get_task(task_id)``）
        self.task_queue = task_queue
        #: 可信素材库（需实现 ``list_by_trend(trend_id)``）
        self.media_registry = media_registry
        #: 哪些体裁必须有素材才能发布；默认按项目惯例 article / video
        self.require_media_types = tuple(
            require_media_types if require_media_types is not None
            else ("article", "video"))
        self.publish_daily_cap = int(publish_daily_cap)
        #: 由可信装配声明发布通道使用平台「引用 AI」。默认 False（失败关闭）。
        #: 不得从调用方 payload 读取；测试夹具通过构造参数注入。
        self.platform_cite_ai = bool(platform_cite_ai)

    # ------------------------------------------------------------------
    def check(
        self,
        *,
        content_id: str,
        content_sha256: str,
        task_status: str = "READY",
        requires_media: bool = False,
        media_ok: bool = False,
        license_ok: bool = False,
        fact_ok: bool = True,
        compliance_ok: bool = True,
        high_risk_confirmed: bool = False,
        high_risk: bool = False,
        second_review_required: bool = False,
        second_review_done: bool = False,
        ai_label_required: bool = False,
        ai_label_applied: bool = False,
        publish_cap_remaining: int = 1,
        already_occupied: bool = False,
        trusted: bool = False,
        assets: Optional[List[Dict[str, Any]]] = None,
        _trust_token: Any = None,
        _extra_checks: Optional[List["GateCheck"]] = None,
        _expected_record: Any = _NO_EXPECTED_RECORD,
    ) -> GateResult:
        """纯判定函数。**参数全部由调用方给出，所以结果默认不可信。**

        V3.3.1 加固：``trusted`` 不再是可以「传一个 True 就拿到可信结果」的开关。
        它只能由 :meth:`check_task` / :meth:`check_by_task_id` 内部置位——
        这两个方法自己从任务存储里读状态、自己重算哈希。外部若直接
        ``check(trusted=True, task_status="READY", ...)`` 会被直接拒绝，
        否则这条 API 本身就是 B-027 的翻版：把"我声明我合格"当成"确实合格"。

        V4.2-A.3 / R-14：新增 ``_extra_checks`` —— 由 :meth:`check_by_task_id`
        传入的"发布前最终证据复核"结果。它们和内置 13 项**同等参与**
        ``all(c.ok for c in checks)``，没有任何一项可以"只记录不影响结论"。
        """
        if trusted and _trust_token is not _TRUSTED_TOKEN:
            raise PermissionError(
                "ReleaseGate.check(trusted=True) 只能由 check_task/check_by_task_id "
                "内部调用；调用方自报的可信状态一律不收（B-027）。"
                "需要可信判定请用 check_by_task_id(task_id)。")
        checks: List[GateCheck] = []
        reasons: List[str] = []

        def add(name: str, ok: bool, fail_detail: str = "",
                ok_detail: str = "") -> None:
            """登记一项闸门检查。

            ``fail_detail`` 只在**不通过**时写进报告：如果无条件写入，
            表格里就会出现"通过｜内容哈希为空"这种自相矛盾的行，
            人工复核时会被直接读成"有问题但放过了"。
            """
            checks.append(GateCheck(name, ok, ok_detail if ok else fail_detail))
            if not ok:
                reasons.append(f"{name}: {fail_detail}" if fail_detail else name)

        # 1) 任务状态
        add("task_ready", str(task_status).upper() == "READY",
            f"当前状态 {task_status}（不是 READY）",
            f"当前状态 {task_status}")
        # 2) 内容哈希
        add("content_hash_present", bool(content_sha256), "内容哈希为空",
            f"哈希 {str(content_sha256)[:16]}…")

        # 3~7) 审核记录
        record = None
        if self.recorder is not None and content_id:
            record = self.recorder.latest_matching(content_id, content_sha256)
        if _expected_record is not _NO_EXPECTED_RECORD:
            add("review_record_consistent",
                canonical_json(record) == canonical_json(_expected_record),
                "发布前复核期间审核记录发生变化，必须重新执行完整闸门",
                "发布前复核使用同一审核记录")
        add("review_record_exists", record is not None,
            "找不到与当前内容版本匹配的审核记录（内容改过或从未审核）",
            f"命中 v{int((record or {}).get('version') or 0)} 审核记录")

        if record is not None:
            add("review_completed", record.get("completed") is True,
                "审核未完整跑完（可能中断）", "审核已完整跑完")
            decision = str(record.get("final_decision") or "")
            add("decision_pass", decision == DECISION_PASS,
                f"最终判定为 {decision or '(空)'}", f"最终判定为 {decision}")
            blocking = list(record.get("blocking_reasons") or [])
            # V4.2-A.4 / N-2：这里曾经是 ``blocking[:3]`` —— 审核记录里第 4 条
            # 之后的拦截原因会被永久吞掉，而这一项恰恰是"为什么被拒"的最直接证据。
            # 现在全部保留；需要短摘要的地方自行调 :func:`format_reasons`。
            add("no_blocking_reason", not blocking,
                format_reasons(blocking), "无拦截原因")
            fact_checks = record.get("fact_check_results") or []
            unverified = [f for f in fact_checks
                          if str(f.get("verification_status")) in ("UNVERIFIED",
                                                                   "CONTRADICTED")]
            add("fact_verified", fact_ok and not unverified,
                f"{len(unverified)} 条断言未核验/矛盾" if unverified else "事实核验闸门未通过",
                f"{len(fact_checks)} 条断言均已核验")
            add("compliance_ok", compliance_ok, "合规检查未通过", "合规检查通过")
            if high_risk:
                # V4.0：高风险不再设"人工确认"环节。高风险内容应在审核阶段
                # 就已 FAIL_CLOSED 淘汰；若仍出现在 READY，属异常，无条件拒绝。
                add("high_risk_rejected", False,
                    "命中高风险领域，V4.0 起不得自动放行"
                    "（应在审核阶段 FAIL_CLOSED 淘汰，出现于此属异常，fail closed）")
            if requires_media:
                add("media_ok", media_ok, "素材技术校验未通过", "素材技术校验通过")
                add("license_ok", license_ok, "素材授权未达 VERIFIED",
                    "素材授权已达 VERIFIED")
            recorded_review = record.get("reviewer_results")
            recorded_required = isinstance(recorded_review, dict) and bool(recorded_review.get("required"))
            recorded_checks = record.get("checks")
            recorded_attempt = isinstance(recorded_checks, list) and any(
                isinstance(c, dict) and c.get("checker") == "independent_reviewer"
                for c in recorded_checks)
            if second_review_required or recorded_required or recorded_attempt:
                add("second_review_done", second_review_done is True and _second_review_evidence_passed(record),
                    "需要一致且明确的非模拟独立复审 PASS 明细（不得跳过）",
                    "独立复审已通过且非模拟")
            if ai_label_required:
                add("ai_label_applied", ai_label_applied,
                    "AI 生成内容未勾选标注", "已勾选 AI 生成标注")
        else:
            # 没有记录就没有后续判定，全部标为未通过
            for name in ("review_completed", "decision_pass", "no_blocking_reason",
                         "fact_verified", "compliance_ok"):
                add(name, False, "缺少审核记录")

        # 13) 配额
        add("publish_cap_available", int(publish_cap_remaining) > 0,
            f"今日剩余额度 {publish_cap_remaining}（已用尽）",
            f"今日剩余额度 {publish_cap_remaining}")
        add("not_already_occupied", not already_occupied,
            "该任务已被发布台账占用", "该任务尚未发布")

        # 14) V4.2-A.3 / R-14：发布前最终证据复核结果。
        # 这些项由 check_by_task_id 从**存储里重新推导**（选题审核、官方通报、
        # 长期封签、撤销状态、密钥可用性），不是调用方给的布尔值。
        for extra in (_extra_checks or []):
            checks.append(extra)
            if not extra.ok:
                reasons.append(f"{extra.name}: {extra.detail}"
                               if extra.detail else extra.name)

        ok = all(c.ok for c in checks)
        return GateResult(
            ok=ok, content_id=content_id, checks=checks, reasons=reasons,
            content_sha256=content_sha256,
            review_version=int((record or {}).get("version") or 0),
            trusted=bool(trusted),
            assets=[dict(a) for a in (assets or [])],
        )

    # ------------------------------------------------------------------
    # 可信路径（V3.3.1 B-027）
    # ------------------------------------------------------------------
    def _fail_closed(self, code: str, detail: str) -> GateResult:
        """连判定都做不了时，返回一个**明确失败**的结果，而不是空结果或放行。"""
        return GateResult(
            ok=False,
            checks=[GateCheck(code, False, detail)],
            reasons=[f"{code}: {detail}"],
            trusted=True,
        )

    # ------------------------------------------------------------------
    # V4.2-A.3 / R-14：发布前最终证据复核
    # ------------------------------------------------------------------
    def _final_evidence_review(self, task: Any, *, tid: str,
                               draft_sha256s: Optional[set] = None,
                               now: Any = None,
                               ) -> List[GateCheck]:
        """发布**前一刻**重新推导证据链，返回必须参与终判的检查项。

        ## 为什么闸门里已有的 13 项不够

        V4.2-A.2 的只读验收确认：``release_gate.py`` 全文没有 ``topic_review`` /
        ``require_pass`` / ``validate_evidence`` / ``verify_attestation`` 任一符号。
        证据闸门（:func:`ttauto.queue.topic_review.require_pass`）的**唯一**触发点是
        ``TaskQueue.update_status`` 里 ``COLLECTED → SELECTED`` 那一处跳转。

        这就留下一个时序缺口：

        ```
        进 SELECTED 时证据链是好的  ──→  之后通报被更正/撤销/改写
                                      ──→  READY 仍在，发布照旧
        ```

        ``READY`` 是**历史账**，它记得"当时合格"，不记得"现在是否合格"。
        R-14 要求的就是把这条链在发布前重算一遍。

        ## 七项判据与实现位置

        | # | 判据 | 由谁重新推导 |
        |---|---|---|
        | 1 | 内容指纹绑定当前内容 | ``check()`` 的 ``review_record_exists``（按当前 sha 查记录）+ 选题指纹 |
        | 2 | 最新 ``topic_review`` 有效 | ``topic_review.validate()``（四要素 + 规则库版本） |
        | 3 | 官方通报仍然有效 | ``validate_evidence()`` 第 3/5 步（重跑 ``evidence.verify``） |
        | 4 | 证据未撤销/更正/冲突 | ``validate_evidence()`` 第 6/7 步（``FINGERPRINT_STALE`` 与最新结论） |
        | 5 | 长期封签 | ``validate_evidence()`` 第 8 步（``verify_attestation``，HMAC） |
        | 6 | 签名密钥可用 | :func:`content_quality.seal_key.status` |
        | 7 | 素材授权 | ``check_by_task_id`` 里从素材库重读（``license_ok`` + 文件哈希复算） |

        ## 为什么"分层"而不是一刀切要求所有内容都有选题记录

        普通非公共事件内容（例如体育赛事资讯）本来就不该被要求"有部委通报"，
        那是误杀而不是安全。所以：

        * **必须带官方证据的公共事件指控** → 一律要求选题记录 + 证据链，缺即拒绝；
        * **其他内容** → 若存储里有选题记录，它**必须有效**（不允许"带着作废记录发布"）；
          若压根没有记录，不强制（这些内容在选题闸门上线前就已入库）。

        分层只影响"是否必须有记录"，**不影响"有记录就必须对"**。
        """
        checks: List[GateCheck] = []

        def add(name: str, ok: bool, fail_detail: str, ok_detail: str = "") -> None:
            checks.append(GateCheck(name, ok, ok_detail if ok else fail_detail))

        # ---- 第 0 步：这一段内容到底要不要官方证据 ----
        title = str(getattr(task, "title", "") or "")
        try:
            from . import public_event_checker as pec
            assess = pec.assess_public_event(title)
            requires_evidence = bool(getattr(assess, "requires_evidence", False))
        except Exception as exc:                        # noqa: BLE001
            add("evidence_scope_resolved", False,
                f"公共事件识别不可用（{type(exc).__name__}: {exc}），按失败关闭处理")
            return checks

        # ---- 第 1/2 步：选题审核记录 + 其证据链 ----
        topic_record: Optional[Dict[str, Any]] = None
        store_supports = hasattr(self.task_queue, "get_topic_review")
        if store_supports:
            try:
                from ttauto.queue import topic_review as tr
                topic_record = tr.get(self.task_queue, tid)
            except Exception as exc:                    # noqa: BLE001
                add("topic_review_readable", False,
                    f"读取选题审核记录失败（{type(exc).__name__}: {exc}）")
                return checks

        if topic_record is None:
            add("topic_review_present", not requires_evidence,
                "公共事件指控缺少选题审核记录，无法确认选题安全"
                "（不得以 READY 状态替代）",
                "非公共事件指控，不强制选题审核记录")
        else:
            try:
                from ttauto.queue import topic_review as tr
                ok, why = tr.pass_is_current(topic_record, task, now=now)
            except Exception as exc:                    # noqa: BLE001
                ok, why = False, f"选题审核校验异常（{type(exc).__name__}: {exc}）"
            add("topic_review_valid", ok, why,
                "选题审核记录有效且绑定当前任务内容")

        # ---- 第 3/4/5 步：官方通报仍有效 / 未撤销 / 封签可验 ----
        #
        # 注意这里**不看**记录里的 ``evidence_verified`` 单个布尔就下结论：
        # ``validate_evidence`` 内部会重跑 ``evidence.verify``、回查通报、
        # 比对最新结论、验 HMAC，任何一步不过都返回 False。
        if topic_record is not None or requires_evidence:
            try:
                from ttauto.queue import topic_review as tr
                ev_ok, ev_why = tr.validate_evidence(self.task_queue, topic_record, task)
            except Exception as exc:                    # noqa: BLE001
                ev_ok, ev_why = False, f"证据链复核异常（{type(exc).__name__}: {exc}）"
            add("evidence_chain_valid", ev_ok, ev_why, "证据链完整且复核通过")

        # ---- 第 6 步：签名密钥可用性 ----
        # 密钥不可用时，"长期封签"这一整层语义就没了：既签不出新的，
        # 也验不了旧的。此时放行等于把证据链降级成"谁都能写的字段"。
        try:
            from . import seal_key
            st = seal_key.status()
            available = bool(st.get("available"))
            add("seal_key_available", available,
                f"封签密钥不可用：{st.get('reason') or '未知原因'}",
                f"封签密钥可用（{st.get('protection') or '未知保护方式'}）")
        except Exception as exc:                        # noqa: BLE001
            add("seal_key_available", False,
                f"封签密钥状态不可查（{type(exc).__name__}: {exc}），按失败关闭处理")

        # ---- 第 7 步（V4.2-B1.2）：新闻来源准入 / 原文时间 / 自证 ----
        #
        # 只通过 ``_extra_checks`` 通道追加，**内置 13 项一行不改**，
        # 且同样参与 ``all(c.ok for c in checks)`` —— 不存在"只记录不影响结论"。
        #
        # 热榜任务 ``payload`` 无 ``news`` 段 → 三项均不追加 →
        # 现有 READY 任务的判定完全不变（由回归测试锁定）。
        payload = getattr(task, "payload", None) or {}
        news = payload.get("news") if isinstance(payload, dict) else None
        if isinstance(news, dict) and news:
            checks.extend(self._news_gate_checks(task, news, draft_sha256s or set(),
                                                 now=now))

        return checks

    def _news_gate_checks(self, task: Any, news: Dict[str, Any],
                          draft_sha256s: set,
                          now: Any = None) -> List[GateCheck]:
        """新闻来源相关的三项发布前复核（V4.2-B1.2 / E4）。

        ## 这三项各自防什么

        | 检查 | 防的是 |
        |---|---|
        | ``news_source_admitted`` | 未获批来源的内容被放出去（前一层的分级被绕过时） |
        | ``news_time_known`` | 时间不明的文本被当作"最近发生的事"发布 |
        | ``news_not_self_circular`` | 正文其实是模型自己写的，却被当证据 |

        ## 红线

        ``news_source_admitted`` 通过**只表示**"这家媒体可以作为证据材料"，
        **不表示**这篇报道的事实成立。它不能、也不允许替代 ``fact_verified`` /
        ``decision_pass`` 等任何一项内置检查。
        """
        checks: List[GateCheck] = []

        def add(name: str, ok: bool, fail_detail: str, ok_detail: str = "") -> None:
            # ``GateCheck`` 只有 ``name / ok / detail`` 三个字段：通过与不通过
            # 共用同一个 ``detail``，由这里决定填哪一句。
            checks.append(GateCheck(name, ok, ok_detail if ok else fail_detail))

        try:
            from . import source_registry as sr
            topic_stub = {
                "news": news,
                "source_url": str(getattr(task, "source_url", "") or ""),
                "title": str(getattr(task, "title", "") or ""),
            }
            profile = sr.resolve(topic_stub)
            grade = profile.effective_status if profile else sr.SOURCE_UNKNOWN
            reason = profile.reason if profile else "resolve_failed"
        except Exception as exc:                        # noqa: BLE001
            grade, reason = "SOURCE_UNKNOWN", f"注册表不可用（{type(exc).__name__}: {exc}）"

        add("news_source_admitted", grade == "SOURCE_APPROVED",
            f"新闻来源未获批：{grade}（{reason}）",
            f"来源已获批（{grade}）——仅表示可作为证据材料，不代表内容真实")

        published = str(news.get("published_at") or "")
        published_status = str(news.get("published_at_status") or "")
        add("news_time_known", bool(published) and published_status == "OK",
            f"原文发布时间不可用（published_at={published or '(空)'} / "
            f"status={published_status or '(空)'}）：不得当作最新内容发布",
            f"原文发布时间 {published}（取法 {news.get('published_at_source') or '未知'}）")

        # 第 4 项（Phase 1-S.2 / RG-2）：时间"可知"不等于"够新"。
        #
        # 判定必须交给 ``topic_gate.evaluate_freshness`` 且**只看 ``verdict.blocked``**：
        # 那 10 个 ``F_*`` 常量是"两个取值 × 两种写法"（``PUBLISHED_*`` 与
        # ``COLLECTED_*``），外加 ``F_PUB_MIXED`` / ``F_COL_SKEW`` 也带 blocking
        # 语义 —— 枚举 code 必然漏判。codes 只用于解释文本。
        #
        # 两个实测踩过的坑（Phase 1-S.2 PoC，poc_probe T08/T02）：
        # 1. ``now`` 在本闸门是 ``Any``（十入口里既有 datetime 也有 ISO 字符串，
        #    与 ``tr.pass_is_current`` 的口径一致），而 ``evaluate_freshness``
        #    只吃 datetime。不归一会抛 TypeError，被下面兜底判成阻断 ——
        #    表现为"新鲜内容也被拦"，是**假否决**。
        # 2. 判据必须拿到与选题闸门**同一份** topic（含 ``merged_sources`` /
        #    ``source`` / ``adapter_key``）。只喂 news 段会让 ``F_PUB_MIXED``
        #    永远不可能在这里触发，"主来源新鲜、旁源过期"就被放行了。
        stale_blocked = False
        explain: List[str] = []
        try:
            from . import topic_gate as tg
            clock = now
            if clock is not None and not isinstance(clock, datetime):
                clock = tg._parse_ts(clock)
                if clock is None:
                    raise ValueError(f"判定时钟不可解析：{now!r}")
            payload = getattr(task, "payload", None) or {}
            topic_stub = dict(payload) if isinstance(payload, dict) else {}
            topic_stub["news"] = news
            topic_stub["collected_at"] = str(payload.get("collected_at") or "")
            topic_stub["title"] = str(getattr(task, "title", "") or "")
            topic_stub["source_url"] = str(getattr(task, "source_url", "") or "")
            verdict = tg.evaluate_freshness(topic_stub, now=clock)
            stale_blocked = bool(verdict.blocked)
            explain = [i.code for i in verdict.items if getattr(i, "blocking", False)]
        except Exception as exc:                        # noqa: BLE001
            stale_blocked, explain = True, [f"FRESHNESS_UNAVAILABLE({type(exc).__name__})"]
        add("news_time_current", not stale_blocked,
            f"原文/采集时间已超出时效窗口（{'/'.join(explain) or 'unknown'}）："
            "不得作为最新内容发布",
            f"原文时间 {published} 仍在时效窗口内")

        body_sha = str(news.get("content_sha256") or "").strip().lower()
        circular = bool(body_sha) and body_sha in {str(s).lower() for s in draft_sha256s}
        add("news_not_self_circular", not circular,
            "原文正文的哈希与本次待发布稿件的文本哈希相同：证据就是稿件本身，属自证",
            "正文与待发布稿件的哈希不同")
        return checks

    def check_by_task_id(self, task_id: str, *, draft: Any = None,
                         publish_cap_remaining: Optional[int] = None,
                         already_occupied: bool = False,
                         now: Any = None,
                         ) -> GateResult:
        """**唯一可信入口**：只接受 task_id，其余全部由闸门自己从存储里读。

        为什么必须这样（B-027 的真实成因）：
            旧实现里 ``task_status`` 是 ``check()`` 的一个参数，发布器用
            ``payload.get("status") or "READY"`` 填它。也就是说调用方**不写 status
            就能让"任务已就绪"这一项自动通过**——闸门在替调用方背书。
            现在把读取权收回闸门：调用方除了 id 什么都给不了。

        十类拒绝条件对应关系：
            任务不存在              → ``TASK_NOT_FOUND``
            状态不是 READY          → ``task_ready``
            审核记录不存在          → ``review_record_exists``
            审核判定为 REJECT       → ``decision_pass``
            存在 blocking 原因      → ``no_blocking_reason``
            内容改过（哈希不一致）  → ``review_record_exists``（按当前哈希查不到记录）
            素材授权不满足          → ``media_ok`` / ``license_ok``
            高风险命中              → ``high_risk_rejected``（V4.0：无条件拒绝）
            需要第二复审但未完成    → ``second_review_done``
            无 AI 标注              → ``ai_label_applied``
        """
        if self.task_queue is None:
            return self._fail_closed(
                "TASK_STORE_UNAVAILABLE",
                "闸门未接任务存储，无法核实任务真实状态；拒绝放行（fail closed）")
        tid = str(task_id or "").strip()
        if not tid:
            return self._fail_closed("TASK_ID_MISSING", "未提供 task_id，拒绝放行")
        try:
            revision = self.task_queue.get_content_revision(tid)
        except Exception:
            revision = None  # retain other diagnostic checks, never authorize
        try:
            task = self.task_queue.get_task(tid)
        except Exception as exc:                       # noqa: BLE001
            return self._fail_closed(
                "TASK_STORE_ERROR", f"读取任务失败：{type(exc).__name__}: {exc}")
        if task is None:
            return self._fail_closed("TASK_NOT_FOUND", f"任务 {tid} 在队列中不存在")

        payload = getattr(task, "payload", None) or {}
        hold = release_hold(getattr(task, "content_type", None), payload,
                            getattr(draft, "content_type", None))
        if hold:
            return self._fail_closed(hold, "成片终审尚未验收或体裁无法核实，禁止发布")
        content = payload.get("content") or {}
        # 可信入口必须绑定存储内容；调用方草稿仅用于一致性对照。
        try:
            d = _DictDraft(content)
            sha = compute_content_hash(d)
            if draft is not None and compute_content_hash(draft) != sha:
                return self._fail_closed(
                    "DRAFT_STORE_MISMATCH", "调用方草稿与队列内容不一致，拒绝放行")
        except (TypeError, ValueError, AttributeError, OverflowError, RecursionError):
            return self._fail_closed(
                "DRAFT_STORE_INVALID", "无法核实队列草稿的内容哈希，拒绝放行")
        content_type = str(getattr(task, "content_type", "") or
                           getattr(d, "content_type", "") or "")

        # ---- 素材：从素材库按任务的热点 id 查，不采信 payload.rights_check ----
        # 新闻/官方任务没有热点 id（trend_id 为空），素材按 task_id 登记，
        # 此时以 task_id 作为查询键；素材与权益判定本身不变。
        assets: List[Dict[str, Any]] = []
        media_ok = False
        license_ok = False
        structured_ok = False
        license_verdicts: List[Any] = []
        ref_problems: List[str] = []
        requires_media = content_type in self.require_media_types
        media_key = getattr(task, "trend_id", None) or getattr(task, "task_id", None)
        if self.media_registry is not None and media_key:
            try:
                records = list(self.media_registry.list_by_trend(str(media_key)))
            except Exception as exc:                   # noqa: BLE001
                return self._fail_closed(
                    "MEDIA_STORE_ERROR", f"读取素材失败：{type(exc).__name__}: {exc}")
            # D-059 第 2 项：跳过已被替换（superseded）的旧图；稿件当前引用的每一张须在本键下存在且
            # 不是 superseded，否则失败关闭（下方单列一项不通过，并把 media_ok/license_ok 压成 False）。
            # 被引用的素材照常参与下面的授权/哈希判定与审核记录核对。
            from ttauto.media.supersede import select_assets
            records, ref_problems = select_assets(records, getattr(task, "payload", None))
            # 12 列是否存在由素材库自报；测试替身没有这个接口时按"未知"处理，
            # 由结构化判定退化为逐字段取值（缺字段即不合格）。
            probe = getattr(self.media_registry, "available_license_columns", None)
            license_columns = None
            if callable(probe):
                try:
                    license_columns = probe()
                except Exception:                      # noqa: BLE001
                    license_columns = None

            for a in records:
                assets.append({
                    "asset_id": getattr(a, "asset_id", ""),
                    "media_type": getattr(a, "media_type", ""),
                    "rights_status": getattr(a, "rights_status", ""),
                    "verification_status": getattr(a, "verification_status", ""),
                    "file_present": bool(getattr(a, "file_present", False)),
                    "publish_candidate": bool(getattr(a, "publish_candidate", False)),
                    "sha256": str(getattr(a, "sha256", "") or "")[:16],
                })
            if records:
                # 必须**全部**是可发布候选：一条 UNKNOWN 就足以否决整组
                media_ok = all(bool(getattr(a, "file_present", False)) for a in records)

                # ---- V4.2-B2-1a：授权判定改用结构化台账 ----
                # 旧属性 ``publish_candidate`` 只看「权益枚举 + 文件在位 + 校验状态」，
                # **完全不看授权台账**，是整条链上最宽的判定，却正好站在最后一道闸上。
                # 现在两者**取交集**：旧判定只能收紧，任何情况下都不能把
                # 结构化判定的拒绝翻回通过（否则旧接口就成了绕过新规则的旁路）。
                legacy_ok = all(bool(getattr(a, "publish_candidate", False))
                                for a in records)
                for a, rec_asset in zip(records, assets):
                    verdict = structured_publish_candidate(
                        a, columns=license_columns)
                    license_verdicts.append(verdict)
                    rec_asset["license_ok"] = verdict.ok
                    rec_asset["license_codes"] = list(verdict.codes)
                    rec_asset["license_reasons"] = list(verdict.reasons)
                    rec_asset["license_warnings"] = list(verdict.warnings)
                structured_ok = bool(license_verdicts) and all(
                    v.ok for v in license_verdicts)
                license_ok = legacy_ok and structured_ok

            # ---- 素材文件指纹复核（V3.3.1 §六 的时序缺口）----
            # 授权记录绑定的是"审核那一刻的文件"。如果审核之后把文件换掉，
            # ``publish_candidate`` 仍然为真（它是登记表里的字段，不会自己变），
            # 于是「绑定」在最需要生效的时刻失效。这里在放行前重新算一次文件哈希。
            for rec_asset, a in zip(assets, records):
                expect = str(getattr(a, "sha256", "") or "")
                if not expect:
                    # 没有登记哈希 → 无从比对。不因此放行，也不伪造通过，
                    # 在 data 里如实标 HASH_UNAVAILABLE，由 license_checker 侧统一记账。
                    rec_asset["hash_recheck"] = "HASH_UNAVAILABLE"
                    continue
                actual = compute_sha256(getattr(a, "local_path", ""))
                if not actual:
                    rec_asset["hash_recheck"] = "FILE_UNREADABLE"
                    license_ok = False
                    continue
                if actual != expect:
                    rec_asset["hash_recheck"] = "HASH_MISMATCH"
                    license_ok = False
                else:
                    rec_asset["hash_recheck"] = "HASH_OK"

        if ref_problems:
            media_ok = False
            license_ok = False

        # ---- 审核记录：先按当前哈希查一次，用于推导高风险/双审等入参 ----
        record = None
        if self.recorder is not None and sha:
            record = self.recorder.latest_matching(tid, sha)
        high_risk = False
        second_required = False
        second_done = False
        ai_label_required = False
        ai_label_applied = False
        if record is not None:
            comp = record.get("compliance_results") or {}
            high_risk = bool(comp.get("high_risk"))
            ai_label_required = bool(comp.get("ai_label_required"))
            # D-051 第 1b 项：审核记录 ai_label_applied 与 ai_label_explicit_ok 都须**严格**为 True
            # （"true"/"false" 字符串、1 等都不算）；没有 explicit_ok 键的旧记录按拒处理（不放宽）。
            ai_label_applied = (comp.get("ai_label_applied") is True
                                and comp.get("ai_label_explicit_ok") is True)
            rev = record.get("reviewer_results") or {}
            second_required = bool(rev.get("required"))
            second_done = _second_review_evidence_passed(record)
        else:
            # 没有记录时按最严处理：需要素材、需要双审、视为高风险
            high_risk = True
            second_required = True
            second_done = False
            ai_label_required = True
            ai_label_applied = False

        cap = (self.publish_daily_cap if publish_cap_remaining is None
               else min(self.publish_daily_cap, int(publish_cap_remaining)))

        # V4.2-A.3 / R-14：发布前**重新**复核整条证据链。
        # 这一步刻意放在 check() 之前算完、作为 _extra_checks 传进去 ——
        # 它和内置判据一起进入 all()，不会出现"只记录不影响结论"的软检查。
        extra_checks = list(self._final_evidence_review(
            task, tid=tid, draft_sha256s=_draft_text_hashes(d), now=now))

        # 选题资质 + 算法备案边界：真实发布路径失败关闭，不可突破。
        try:
            from .topic_qualification import gate_checks_for_task as _qual_checks
            for item in _qual_checks(task, publish_mode=True):
                extra_checks.append(GateCheck(
                    str(item.get("name") or "topic_qualification"),
                    bool(item.get("ok")),
                    str(item.get("detail") or item.get("code") or ""),
                ))
        except Exception as exc:  # noqa: BLE001
            extra_checks.append(GateCheck(
                "topic_qualification", False,
                "选题资质闸门不可用，失败关闭：{0}".format(exc),
            ))
        try:
            from .algorithm_boundary import gate_checks_for_publish as _alg_checks
            _trusted = record
            if self.platform_cite_ai is True:
                # 可信装配注入，不改磁盘上的封签审核记录，不采信调用方 payload。
                if isinstance(_trusted, dict):
                    _trusted = dict(_trusted)
                    _trusted["platform_cite_ai"] = True
                else:
                    _trusted = {"platform_cite_ai": True, "review_record": _trusted}
            for item in _alg_checks(
                task, content=d, trusted_record=_trusted,
                require_platform_cite=True,
            ):
                extra_checks.append(GateCheck(
                    str(item.get("name") or "algorithm_boundary"),
                    bool(item.get("ok")),
                    str(item.get("detail") or item.get("code") or ""),
                ))
        except Exception as exc:  # noqa: BLE001
            extra_checks.append(GateCheck(
                "algorithm_boundary", False,
                "算法边界闸门不可用，失败关闭：{0}".format(exc),
            ))

        # V4.2-B2-1a：结构化授权的拒绝原因必须**逐条**出现在闸门结果里。
        # 只让 ``license_ok`` 变红是不够的 —— 那样报错只写一句
        # "素材授权未达 VERIFIED"，运维根本不知道缺的是哪一列。
        if requires_media and license_verdicts:
            codes = [c for v in license_verdicts for c in v.codes]
            detail = "；".join(r for v in license_verdicts for r in v.reasons)
            if not detail:
                detail = ("结构化授权台账通过" if structured_ok
                          else "结构化授权未通过：" + ", ".join(codes))
            extra_checks.append(
                GateCheck("media_license_structured", structured_ok, detail))

        # D-059 第 2 项：稿件引用了 superseded 或找不到的素材 → 单列不通过（任何体裁都失败关闭）。
        if ref_problems:
            from ttauto.media.supersede import REFERENCE_PROBLEM_CODE
            extra_checks.append(GateCheck(REFERENCE_PROBLEM_CODE, False, "；".join(ref_problems)))

        from .task_review_binding import matches
        bound = (revision is not None and revision.task_id == tid
                 and matches(self.recorder, revision, record))
        extra_checks.append(GateCheck("task_revision_bound", bound,
                                      "" if bound else "审核未绑定当前任务版本，须重新审核"))
        result = self.check(
            content_id=tid,
            content_sha256=sha,
            task_status=str(getattr(task, "status", "") or ""),
            requires_media=requires_media,
            media_ok=media_ok,
            license_ok=license_ok,
            fact_ok=True,
            compliance_ok=(record is not None),
            high_risk=high_risk,
            # V4.0：高风险一律无条件拒绝，不再设"人工确认"；此参数保留仅为接口兼容。
            high_risk_confirmed=False,
            second_review_required=second_required,
            second_review_done=second_done,
            ai_label_required=ai_label_required,
            ai_label_applied=ai_label_applied,
            publish_cap_remaining=cap,
            already_occupied=already_occupied,
            trusted=True,
            _trust_token=_TRUSTED_TOKEN,
            assets=assets,
            _extra_checks=extra_checks,
            _expected_record=record,
        )
        try:
            current = self.task_queue.get_task(tid)
            stable = (revision is not None and current is not None
                      and current.to_dict() == task.to_dict()
                      and self.task_queue.get_content_revision(tid) == revision
                      and matches(self.recorder, revision, record))
        except Exception:
            stable = False
        result.checks.append(GateCheck("task_revision_stable", stable,
                                       "" if stable else "发布复核期间任务版本或绑定无法确认"))
        if not stable:
            result.ok = False
            result.reasons.append("task_revision_stable: 任务版本或绑定无法确认")
        return result


    # ------------------------------------------------------------------
    def check_task(self, task: Any, *, draft: Any = None, **kwargs: Any) -> GateResult:
        """从队列任务对象直接判定。会**重新计算**内容哈希，不采信 payload 里的旧值。

        V4.2-B2-1a：本方法**不采信** ``payload["rights_check"]`` 作为授权结论
        （那是调用方自报）。素材授权固定判为"未通过" —— 它既没有素材库句柄，
        也读不到 12 列台账，给不出结构化结论。需要授权判定请走
        :meth:`check_by_task_id`，那是唯一可放行的入口。
        """
        payload = getattr(task, "payload", None) or {}
        hold = release_hold(getattr(task, "content_type", None), payload,
                            getattr(draft, "content_type", None))
        if hold:
            detail = "成片终审尚未验收或体裁无法核实，禁止发布"
            return GateResult(ok=False, checks=[GateCheck(hold, False, detail)],
                              reasons=[f"{hold}: {detail}"], trusted=False)
        content = payload.get("content") or {}
        content_id = str(getattr(task, "task_id", "") or "")

        sha = ""
        if draft is not None:
            sha = compute_content_hash(draft)
        elif content:
            # 用 payload 里的 content 重建一个"像 draft"的对象来算哈希
            sha = compute_content_hash(_DictDraft(content))

        rights = payload.get("rights_check") or {}
        media_ok = bool(rights.get("ok"))
        return self.check(
            content_id=content_id,
            content_sha256=sha,
            task_status=str(getattr(task, "status", "") or ""),
            media_ok=media_ok,
            # V4.2-B2-1a：**不再**把 payload 里的 ``rights_check.ok`` 当成授权结论。
            #
            # 旧实现是 ``license_ok=media_ok``，等于"任务自己说自己素材没问题就算过"，
            # 与 B-027（拿调用方的自报当事实）同一性质。结构化授权判定必须从
            # 素材库与 12 列台账重新推导，只有 :meth:`check_by_task_id` 做得到；
            # 这条路径给不出结论，就如实给 ``False``，而不是抄一份 payload 的说法。
            license_ok=False,
            **kwargs,
        )

    def assert_release(self, result: GateResult) -> None:
        """不通过就抛 :class:`ReleaseBlockedError`，**携带完整拒绝原因**。

        V4.2-A.4 / N-2：旧实现写的是 ``"；".join(result.reasons[:5])`` ——
        第 6 条之后的原因既不在消息里，也不在异常对象上，等于凭空消失。
        现在消息与 ``.reasons`` / ``.failed_checks`` / ``.result`` 一起给全。
        """
        if result.ok:
            return
        reasons = list(result.reasons)
        failed = [c.to_dict() for c in result.failed_checks()]
        raise ReleaseBlockedError(
            f"放行被拒绝（{len(failed)} 项检查未通过，共 {len(reasons)} 条原因）："
            + format_reasons(reasons),
            reasons=reasons, failed_checks=failed, result=result)


class _DictDraft:
    """把 payload 里的 content dict 包成可算哈希的最小对象。"""

    def __init__(self, data: Dict[str, Any]) -> None:
        self.content_type = data.get("content_type") or ""
        self.title = data.get("title") or ""
        self.body = data.get("body") or ""
        self.summary = data.get("summary") or ""
        self.opening = data.get("opening") or ""
        self.video_caption = data.get("video_caption") or ""
        self.tags = data.get("tags") or []
        self.subheadings = data.get("subheadings") or []
        self.facts = data.get("facts") or []
        self.shots = data.get("shots") or []
        self.subtitles = data.get("subtitles") or []
        self.material_requirements = data.get("material_requirements") or []
        self.cover_requirement = data.get("cover_requirement") or ""

    def text_for_review(self) -> str:
        """用于质量 / 事实 / 重复检查的聚合文本。

        必须覆盖**所有会被受众看到/听到的内容**：正文、标题、小标题、事实依据、
        字幕，以及视频的镜头解说词（``shots[].narration``，即口播文本）与画面建议
        （``shots[].shot``）。V4.1.1 修复：原实现遗漏 ``shots``，导致视频口播文本
        逃逸政策/事实/原创性审核 —— 这是"体裁继承新闻风险"的漏洞。
        """
        parts = [self.title, self.opening, self.summary, self.body,
                 self.video_caption, " ".join(self.tags)]
        for sh in self.subheadings:
            parts.append(str(sh.get("heading") or ""))
            pts = sh.get("points")
            if isinstance(pts, list):
                parts.extend(str(p) for p in pts)
        for f in self.facts:
            parts.append(str(f.get("claim") or ""))
            parts.append(str(f.get("evidence") or ""))
        for sh in self.shots:
            if isinstance(sh, dict):
                parts.append(str(sh.get("shot") or ""))
                parts.append(str(sh.get("narration") or ""))
            else:
                parts.append(str(sh))
        parts.extend(self.subtitles)
        return "\n".join(p for p in parts if p)


__all__ = ["ReleaseGate", "GateResult", "GateCheck", "ReleaseBlockedError",
           "format_reasons", "DISPLAY_REASON_LIMIT", "CHECKER"]
