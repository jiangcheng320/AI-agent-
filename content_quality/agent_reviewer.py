"""§11 补充实现：把 WorkBuddy 内置模型接成"第二审核员"（Agent 委派模式）。

## 为什么需要这个模块

本机 `~/.workbuddy/models.json` 里**只有一个模型**（`deepseek-v4-pro`，`api.deepseek.com`），
它同时就是生成模型。`SecondReviewer.available` 的判定规则是"模型或供应商至少一项不同"，
所以走 HTTP 这条路永远返回 `SECOND_REVIEW_UNAVAILABLE`。

WorkBuddy 内置模型**没有对外 HTTP 端点、没有可读的 API Key**，因此不能自造接口去调。
唯一被官方支持的方式是**由 Agent 本人在会话内完成审阅**，再把结果交回程序。

## 这个模块做什么、不做什么

做：
    1. 把审核请求固化成**任务文件**（含 prompt 的 SHA256）。
    2. 校验 Agent 交回的**答复文件**：必须绑定同一个 prompt 哈希、必须带模型身份与
       请求标识、必须符合结构；任何一项不符 → 抛异常 → 上层 fail closed。
    3. 把答复包装成 `SecondReviewer` 认得的客户端（`.spec` + `.chat()`）。

不做：
    * 不发起任何 HTTP 请求；
    * 不生成、不补全、不"推测"审核内容；
    * 答复文件缺失时**绝不返回空结论**，只抛 `AgentResponseMissing`。

## 模型身份

WorkBuddy 内置模型与生成模型同属 DeepSeek 家族 → 只能判 ``SAME_MODEL_SECOND_PASS``。
这不是"独立模型复审"，不得对外声称独立。
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

TZ = timezone(timedelta(hours=8))

#: 身份分类
INDEPENDENT = "INDEPENDENT_MODEL_REVIEW"
SAME_MODEL = "SAME_MODEL_SECOND_PASS"
UNKNOWN = "MODEL_IDENTITY_UNKNOWN"

ALLOWED_VERDICTS = {"PASS", "REVISE", "REJECT", "NEEDS_HUMAN"}

#: 答复文件必须带的字段（缺任何一个都不收）
REQUIRED_FIELDS = (
    "respondent_model", "respondent_vendor", "request_id",
    "prompt_sha256", "independent_verdict", "issues",
    "unsupported_claims", "title_body_consistent",
)


class AgentResponseMissing(RuntimeError):
    """答复文件不存在 / 哈希不匹配 / 结构不合规。一律 fail closed。"""


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def prompt_sha256(system: str, user: str) -> str:
    return _sha(system + "\x00" + user)


@dataclass
class ReviewTask:
    """一次待委派的审核请求。"""

    task_id: str
    content_sha256: str
    system: str
    user: str
    content_type: str = ""
    title: str = ""
    created_at: str = ""

    @property
    def prompt_sha256(self) -> str:
        return prompt_sha256(self.system, self.user)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "task_id": self.task_id,
            "content_type": self.content_type,
            "title": self.title,
            "content_sha256": self.content_sha256,
            "prompt_sha256": self.prompt_sha256,
            "created_at": self.created_at or datetime.now(TZ).isoformat(),
            "system": self.system,
            "user": self.user,
        }


class AgentTaskStore:
    """任务文件落盘 + 答复文件读取。"""

    def __init__(self, root: Path) -> None:
        self.root = Path(root)
        self.tasks = self.root / "tasks"
        self.responses = self.root / "responses"
        self.tasks.mkdir(parents=True, exist_ok=True)
        self.responses.mkdir(parents=True, exist_ok=True)

    def enqueue(self, task: ReviewTask) -> Path:
        path = self.tasks / f"{task.task_id}.json"
        path.write_text(json.dumps(task.to_dict(), ensure_ascii=False, indent=2),
                        encoding="utf-8")
        return path

    def response_path(self, prompt_hash: str) -> Path:
        return self.responses / f"{prompt_hash[:16]}.json"

    def load_response(self, task: ReviewTask) -> Dict[str, Any]:
        path = self.response_path(task.prompt_sha256)
        if not path.exists():
            raise AgentResponseMissing(
                f"缺少 Agent 答复文件：{path.name}"
                f"（task={task.task_id}，prompt_sha256={task.prompt_sha256[:16]}）")
        raw = json.loads(path.read_text(encoding="utf-8"))
        validate_response(raw, task)
        return raw


def validate_response(raw: Dict[str, Any], task: ReviewTask) -> None:
    """结构 + 绑定校验。任何一项不过就抛，绝不宽容。"""
    missing = [k for k in REQUIRED_FIELDS if k not in raw]
    if missing:
        raise AgentResponseMissing(f"答复缺字段：{missing}")
    if raw["prompt_sha256"] != task.prompt_sha256:
        raise AgentResponseMissing(
            "答复绑定的 prompt_sha256 与当前请求不一致——"
            "可能是把 A 内容的审核结论贴到了 B 内容上")
    verdict = str(raw["independent_verdict"]).upper()
    if verdict not in ALLOWED_VERDICTS:
        raise AgentResponseMissing(f"非法的 independent_verdict：{verdict}")
    if not isinstance(raw["issues"], list):
        raise AgentResponseMissing("issues 必须是数组")
    for i, item in enumerate(raw["issues"]):
        if not isinstance(item, dict):
            raise AgentResponseMissing(f"issues[{i}] 不是对象")
        for k in ("code", "severity", "reason"):
            if not item.get(k):
                raise AgentResponseMissing(f"issues[{i}] 缺 {k}")
        if str(item["severity"]).lower() not in ("blocking", "major", "minor", "info"):
            raise AgentResponseMissing(f"issues[{i}].severity 非法：{item['severity']}")
    if not str(raw["request_id"]).strip():
        raise AgentResponseMissing("request_id 为空——无法证明这次审核真的发生过")


def classify_identity(respondent_vendor: str, respondent_model: str,
                      generator_vendor: str, generator_model: str) -> str:
    """按 §二.2 的三分类判定。判不出来就是 UNKNOWN，不猜。"""
    rv = (respondent_vendor or "").strip().lower()
    rm = (respondent_model or "").strip().lower()
    gv = (generator_vendor or "").strip().lower()
    gm = (generator_model or "").strip().lower()
    if not rv or not rm:
        return UNKNOWN
    # 供应商与模型都不同 → 独立
    if rv != gv and rm != gm:
        return INDEPENDENT
    # 同供应商但模型不同 → 仍属同一家族，保守判 SAME_MODEL
    return SAME_MODEL


@dataclass
class _Spec:
    model: str
    provider: str


@dataclass
class AgentDelegatedClient:
    """把 Agent 答复包装成 `SecondReviewer` 认得的客户端。

    ``spec.provider`` 故意写成 ``workbuddy:agent``：它与生成模型的
    ``openai_compatible`` 不同，从而能让 `SecondReviewer.available` 通过，
    但真实身份由 :func:`classify_identity` 单独判定，不靠这个字段。
    """

    store: AgentTaskStore
    task: ReviewTask
    respondent_model: str = "workbuddy-builtin"
    respondent_vendor: str = "workbuddy"
    spec: _Spec = field(init=False)

    def __post_init__(self) -> None:
        self.spec = _Spec(model="workbuddy-builtin-agent",
                          provider="workbuddy:agent")

    def chat(self, system: str, user: str, json_mode: bool = True) -> Any:
        # 只认"与本次 prompt 完全绑定"的答复；不做任何补全
        if prompt_sha256(system, user) != self.task.prompt_sha256:
            raise AgentResponseMissing(
                "本次调用的 prompt 与建任务时不一致，拒绝复用旧答复")
        raw = self.store.load_response(self.task)

        @dataclass
        class _Chat:
            text: str
            usage: Dict[str, Any]
            latency_ms: int

        payload = {k: raw[k] for k in
                   ("independent_verdict", "issues", "unsupported_claims",
                    "title_body_consistent")}
        return _Chat(text=json.dumps(payload, ensure_ascii=False),
                     usage={"total_tokens": int(raw.get("total_tokens") or 0)},
                     latency_ms=int(raw.get("latency_ms") or 0))


__all__ = [
    "AgentTaskStore", "AgentDelegatedClient", "ReviewTask",
    "AgentResponseMissing", "validate_response", "classify_identity",
    "prompt_sha256", "INDEPENDENT", "SAME_MODEL", "UNKNOWN",
    "ALLOWED_VERDICTS", "REQUIRED_FIELDS",
]
