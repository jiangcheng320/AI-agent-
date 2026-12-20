"""发布适配器。

阶段 2 只提供：
    * :class:`BasePublisher` 抽象；
    * :class:`DryRunPublisher` —— 默认发布器，**只记录意图，不产生任何网络请求**；
    * :class:`ToutiaoPublisher` —— 真实发布器占位，通道未验证前一律抛
      :class:`PublishBlockedError`，绝不静默“假装成功”。

阶段 1 结论：今日头条文章 / 微头条 / 视频三类通道均需登录，尚未验证（BLOCKED）。
"""
from __future__ import annotations

import abc
import logging
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from .gate import PublishQuotaGate, ReserveResult

logger = logging.getLogger("ttauto.publisher")


class PublisherError(Exception):
    """发布层错误。"""


class PublishBlockedError(PublisherError):
    """发布通道不可用（未登录 / 未验证 / 账号异常 / 授权缺失）。

    V4.2-A.4 / N-2：当这个异常由**放行闸门拒绝**触发时，除了消息文本之外还挂上
    三个结构化属性，避免"只把前 5 条原因拼进字符串"导致后续原因永久丢失：

    ``reasons``        完整拒绝原因（与 ``GateResult.reasons`` 逐条一致）
    ``failed_checks``  完整未通过检查项（``name`` / ``ok`` / ``detail``）
    ``gate_result``    闸门原始 ``GateResult``（含全部 ``checks``）

    消息文本本身也不再截断 —— 界面想缩略可以调 :meth:`format_reasons`，
    它会明确告知"还有多少条没展示"。
    """

    def __init__(self, message: str, *,
                 reasons: Optional[List[str]] = None,
                 failed_checks: Optional[List[Dict[str, Any]]] = None,
                 gate_result: Any = None) -> None:
        super().__init__(message)
        self.reasons: List[str] = [str(r) for r in (reasons or [])]
        self.failed_checks: List[Dict[str, Any]] = [
            dict(c) for c in (failed_checks or [])]
        self.gate_result = gate_result

    def format_reasons(self, *, limit: Optional[int] = None,
                       sep: str = "；") -> str:
        """完整原因文本；``limit`` 仅供界面摘要，且会标注省略条数。"""
        from content_quality.release_gate import format_reasons as _fmt
        return _fmt(self.reasons, limit=limit, sep=sep)


@dataclass
class PublishResult:
    ok: bool
    status: str                    # PUBLISHED | FAILED | BLOCKED | UNKNOWN | DRY_RUN
    content_type: str
    message: str = ""
    remote_id: Optional[str] = None
    verified: bool = False
    dry_run: bool = False
    extra: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "ok": self.ok,
            "status": self.status,
            "content_type": self.content_type,
            "message": self.message,
            "remote_id": self.remote_id,
            "verified": self.verified,
            "dry_run": self.dry_run,
            "extra": dict(self.extra),
        }


class BasePublisher(abc.ABC):
    name: str = "base"
    #: 真实发布器必须显式声明内容类型支持情况
    supported_types: tuple[str, ...] = ()

    @abc.abstractmethod
    def publish(self, content_type: str, payload: Dict[str, Any]) -> PublishResult:
        ...

    def verify(self, result: PublishResult) -> PublishResult:
        """发布后核验真实作品状态。默认不核验（dry_run）。"""
        return result


class DryRunPublisher(BasePublisher):
    """默认发布器：只记录，不外发。

    V3.3.1 起可选接入闸门：接了就把闸门判定记进 ``extra["gate"]``，
    **但不改变 ok/status**——dry_run 本来就不产生外部动作，
    所以它的 ``DRY_RUN`` 结果不能当作"已放行"的证据，只能当作"当时闸门怎么说"的观测。
    接闸门的价值在于：dry_run 跑批时也能看到真实拦截原因，而不是一片绿。
    """

    name = "dry_run"
    supported_types = ("article", "micro_post", "video")

    def __init__(self, gate: Any = None, task_queue: Any = None) -> None:
        self.calls: List[Dict[str, Any]] = []
        self.gate = gate
        self.task_queue = task_queue

    def publish(self, content_type: str, payload: Dict[str, Any]) -> PublishResult:
        record = {"content_type": content_type, "payload": payload}
        self.calls.append(record)
        gate_info: Dict[str, Any] = {}
        if self.gate is not None and self.task_queue is not None:
            task_id = str(payload.get("task_id") or payload.get("content_id") or "")
            try:
                gr = self.gate.check_by_task_id(task_id)
                reasons = list(getattr(gr, "reasons", []) or [])
                checks = list(getattr(gr, "checks", []) or [])
                # V4.2-A.4 / N-2：dry_run 观测同样不能截断 —— 观测面是排查
                # "为什么这批全被拦"的唯一入口，截断等于把线索丢掉。
                gate_info = {
                    "ok": bool(gr.ok),
                    "trusted": bool(gr.trusted),
                    "reasons": reasons,
                    "reasons_total": len(reasons),
                    "checks_total": len(checks),
                    "failed_checks": [
                        c.name for c in checks if not getattr(c, "ok", False)],
                }
            except Exception as exc:                   # noqa: BLE001
                # 观测失败不能影响 dry_run 本身的可用性
                gate_info = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        logger.info("[dry_run] 拦截发布请求：%s（未产生任何外部请求）", content_type)
        return PublishResult(
            ok=True,
            status="DRY_RUN",
            content_type=content_type,
            message="dry_run 模式：已记录发布意图，未实际发布",
            dry_run=True,
            verified=False,
            extra={"gate": gate_info} if gate_info else {},
        )

    def verify(self, result: PublishResult) -> PublishResult:
        """dry_run 不核验真实作品状态，永不把结果标为已发布。"""
        from .work_status import interpret_publish_result

        ws = interpret_publish_result(result)
        extra = dict(result.extra or {})
        extra["work_status"] = ws.to_dict()
        status = "DRY_RUN" if (result.dry_run or result.status == "DRY_RUN") else result.status
        if result.dry_run:
            status = "DRY_RUN"
        return PublishResult(
            ok=result.ok,
            status=status,
            content_type=result.content_type,
            message=result.message or "dry_run：未核验真实作品状态",
            remote_id=result.remote_id,
            verified=False,
            dry_run=True,
            extra=extra,
        )


#: 调用方**可能用来伪造放行**的字段。发布器一律忽略，并在日志里点名。
#: 列出来的目的是"能看见有人试过"，而不是"防住这一次"——真正防住靠的是
#: 发布器根本不读它们（V3.3.1 B-027）。
UNTRUSTED_PAYLOAD_KEYS = (
    "status", "task_status", "state", "decision", "final_decision",
    "review", "review_record", "rights_check", "media_ok", "license_ok",
    "high_risk_confirmed", "second_review_done", "ai_label_applied",
    "gate", "release_ok", "trusted",
)


class ToutiaoPublisher(BasePublisher):
    """今日头条真实发布器（阶段 4 实现，当前不可用）。

    V3.2 增加了一道**前置闸门**：即使将来 ``enabled=True``，``publish()`` 的第一件事
    也是重新执行 ``content_quality.release_gate``。数据库里那条 ``READY`` 不算数——
    内容可能已经改过、审核记录可能已过期、素材授权可能已到期。

    V3.3.1（B-027）再收紧一层：**闸门的入参不再由调用方提供**。
    旧实现里发布器把 ``payload["status"]`` 当任务状态传给闸门，缺省 ``"READY"``——
    调用方不写 status 就能让"任务已就绪"自动通过。现在发布器只接受 ``task_id``，
    任务状态、内容、哈希、审核记录、素材授权全部由闸门自己去存储里读。

    未注入闸门**或**未接任务存储时**直接拒绝**（fail closed），
    不存在"忘了接闸门就放行"的可能。
    """

    name = "toutiao"
    supported_types = ("article", "micro_post", "video")

    def __init__(self, *, session_state: Optional[str] = None, enabled: bool = False,
                 gate: Any = None, task_queue: Any = None) -> None:
        self.session_state = session_state
        self.enabled = enabled
        self.gate = gate
        self.task_queue = task_queue

    def publish(self, content_type: str, payload: Dict[str, Any]) -> PublishResult:
        # ---- V3.2：先过放行闸门，再做任何别的事 ----
        self._enforce_release_gate(content_type, payload)
        reason = (
            "今日头条发布通道未验证（阶段 1 结论：三类内容均需登录且无可用官方接口）。"
            "需先完成合法登录与会话验证，并按 PROJECT_STATUS.md 解除 BLOCKED。"
        )
        if not self.enabled:
            reason = "publisher.enabled=false，" + reason
        logger.error("拒绝发布：%s", reason)
        raise PublishBlockedError(reason)

    def verify(self, result: PublishResult) -> PublishResult:
        """发布后核验真实作品状态：只解析回执/夹具，不发网、不打开后台。"""
        from .work_status import interpret_publish_result

        ws = interpret_publish_result(result)
        extra = dict(result.extra or {})
        extra["work_status"] = ws.to_dict()
        return PublishResult(
            ok=ws.ok,
            status=ws.status,
            content_type=result.content_type,
            message=ws.message,
            remote_id=ws.remote_id or result.remote_id,
            verified=ws.verified,
            dry_run=False,
            extra=extra,
        )

    # ------------------------------------------------------------------
    def _enforce_release_gate(self, content_type: str,
                              payload: Dict[str, Any]) -> None:
        if self.gate is None:
            raise PublishBlockedError(
                "未注入放行闸门（ReleaseGate），拒绝发布：无法证明该内容已通过审核")
        if self.task_queue is None:
            raise PublishBlockedError(
                "未接任务存储，拒绝发布：无法核实任务真实状态"
                "（不接受调用方自报的 status）")

        forged = [k for k in UNTRUSTED_PAYLOAD_KEYS if k in payload]
        if forged:
            logger.warning(
                "payload 携带自报字段 %s —— 已全部忽略，任务状态以存储为准", forged)

        task_id = str(payload.get("task_id") or payload.get("content_id") or "").strip()
        if not task_id:
            raise PublishBlockedError(
                "payload 未提供 task_id，拒绝发布：无法定位任务，也就无法核实状态")

        # ---- 唯一可信判定：闸门自己读状态/内容/审核记录/素材 ----
        result = self.gate.check_by_task_id(task_id)
        if not getattr(result, "trusted", False):
            raise PublishBlockedError(
                "闸门返回的结果不是可信路径产出（trusted=False），拒绝发布")
        if not result.ok:
            # ---- V4.2-A.4 / N-2：完整拒绝原因，不再只给前 5 条 ----
            #
            # 旧写法 ``"；".join(result.reasons[:5])`` 有三个问题：
            #   ① 第 6 条之后的原因在异常消息里消失；
            #   ② 异常对象上没有任何结构化字段可以回捞；
            #   ③ 日志虽然打了完整列表，但和抛出的错误是两份，容易被分别对待。
            # 现在：日志打完整列表 + 异常消息不截断 + 异常带完整结构化字段。
            try:
                failed_items = [c.to_dict() for c in result.failed_checks()]
            except AttributeError:                     # 替身 GateResult（测试用）
                failed_items = [
                    {"name": getattr(c, "name", ""), "ok": False,
                     "detail": getattr(c, "detail", "")}
                    for c in (getattr(result, "checks", None) or [])
                    if not getattr(c, "ok", False)]
            reasons = [str(r) for r in (getattr(result, "reasons", None) or [])]
            try:
                reason_text = result.format_reasons()   # 完整，不截断
            except AttributeError:
                reason_text = "；".join(reasons)
            logger.error(
                "放行闸门拒绝：%d 项检查未通过 / 共 %d 项，%d 条原因（完整）：%s",
                len(failed_items), len(getattr(result, "checks", None) or []),
                len(reasons), reasons)
            raise PublishBlockedError(
                f"放行闸门拒绝发布（{len(failed_items)} 项检查未通过，"
                f"共 {len(reasons)} 条原因）：{reason_text}",
                reasons=reasons, failed_checks=failed_items,
                gate_result=result)

        # ---- 待发布内容必须与"被审核的那份内容"逐字节一致 ----
        # 闸门算的是**存储里**那份内容的哈希；如果调用方另给一份 content，
        # 不比对就会出现"审核 A、发布 B"。这一条不在闸门里，因为闸门看不到 payload。
        supplied = payload.get("content")
        if isinstance(supplied, dict) and supplied:
            try:
                from content_quality.models import compute_content_hash
                supplied_sha = compute_content_hash(_ContentView(supplied))
            except Exception as exc:                   # noqa: BLE001
                raise PublishBlockedError(
                    f"无法计算待发布内容哈希，拒绝发布：{exc}") from exc
            if supplied_sha != result.content_sha256:
                raise PublishBlockedError(
                    "待发布内容与已审核内容不一致，拒绝发布："
                    f"审核版本 {str(result.content_sha256)[:16]}… / "
                    f"待发布 {str(supplied_sha)[:16]}…")

        # ---- 体裁必须与任务登记的一致；视频终审未验收前保持关闭 ----
        task = self.task_queue.get_task(task_id)
        from content_quality.video_release_hold import release_hold
        hold = release_hold(getattr(task, "content_type", None),
                            getattr(task, "payload", None), content_type)
        if hold:
            raise PublishBlockedError(f"{hold}: 成片终审尚未验收或体裁无法核实，禁止发布")
        real_type = str(getattr(task, "content_type", "") or "")
        if real_type and content_type and real_type != content_type:
            raise PublishBlockedError(
                f"体裁不一致，拒绝发布：payload 声明 {content_type}，任务实际 {real_type}")


class _ContentView:
    """把 payload 里的 content dict 包成可算哈希的对象。"""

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


def get_publisher(config: Any, *, gate: Any = None,
                  task_queue: Any = None) -> BasePublisher:
    """按配置返回发布器。

    默认（dry_run）恒返回 :class:`DryRunPublisher`；只有显式 mode=publish 且
    publisher.enabled=true 才返回真实发布器。

    ``gate`` 与 ``task_queue`` 必须一起给：真实发布器只接受 task_id，
    任务状态由它自己从队列读；缺任一项都会 fail closed。
    """
    if getattr(config, "is_dry_run", True):
        return DryRunPublisher(gate=gate, task_queue=task_queue)
    if not getattr(config.publisher, "enabled", False):
        return DryRunPublisher(gate=gate, task_queue=task_queue)
    session_state = None
    pub_cfg = getattr(config, "publisher", None)
    if pub_cfg is not None:
        session_state = str(getattr(pub_cfg, "session_state", "") or "").strip() or None
    return ToutiaoPublisher(
        enabled=True, gate=gate, task_queue=task_queue, session_state=session_state,
    )


__all__ = [
    "PublisherError", "PublishBlockedError", "PublishResult",
    "BasePublisher", "DryRunPublisher", "ToutiaoPublisher", "get_publisher",
    "PublishQuotaGate", "ReserveResult", "UNTRUSTED_PAYLOAD_KEYS",
]
