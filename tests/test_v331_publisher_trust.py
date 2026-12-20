"""V3.3.1 §三 B-027：发布器信任边界 —— 攻击测试。

被修掉的缺陷（一句话）
----------------------
旧发布器把 ``payload["status"]`` 当任务状态传给闸门，缺省 ``"READY"``。
也就是说**调用方不写 status，闸门就认为"任务已就绪"**——闸门在替调用方背书。

修法：发布器只接受 ``task_id``；状态、内容、哈希、审核记录、素材授权
全部由闸门 ``check_by_task_id()`` 自己从可信存储里读。payload 里那些
``status`` / ``decision`` / ``review`` / ``rights_check`` 一律**忽略并记日志**。

这组测试的写法约定
------------------
每条攻击用例都**同时**给出"看起来能过"的伪造输入和"实际不该过"的真实状态：
如果只测伪造输入，就成了测"payload 解析"；只有把真实状态设成不该放的，
才能证明放行依据不是 payload。

反向也要测：**正向对照**（READY + 有效 PASS）必须真的能过闸门。
否则上面所有"拒绝"都可能只是因为内容本身烂，证明不了任何事。
"""
from __future__ import annotations

import hashlib
from pathlib import Path
from types import SimpleNamespace

import pytest

from content_quality import AuditRecorder, ReleaseGate, ReviewConfig, review_content
from content_quality.models import DECISION_PASS, compute_content_hash
from ttauto.publisher import PublishBlockedError, ToutiaoPublisher
from ttauto.writer import MICRO_POST, ContentDraft

#: **固定审核时钟**（V4.2 Phase 1-R）：夹具里的 collected_at 写死为 2026-11-01，
#: 本用例集以 2026-11-02 为"现在"，两者固定相差 1 天（新鲜），
#: 过期夹具用 2026-10-11（约 22 天前）。测试结论不再随真实日期漂移。
REVIEW_NOW = "2026-11-02T09:00:00+08:00"

# ---- 新鲜 vs 陈旧：同一份内容，只换采集时间，判定就会翻转 ----
FRESH_TOPIC = {
    "task_id": "t-v331-pass",
    "trend_id": "7695000467810746422",
    "title": "王曼昱横扫佐藤瞳夺冠",
    "source": "toutiao_hot_board",
    "source_url": "https://www.toutiao.com/hot-event/hot-board/?origin=toutiao_pc",
    "hot_value": 16958527,
    "rank": 2,
    "collected_at": "2026-11-01T09:00:00+08:00",
    "extra": {},
}
STALE_TOPIC = dict(FRESH_TOPIC, collected_at="2026-10-11T20:08:26+08:00")

BODY = (
    "王曼昱整场比赛牢牢掌握节奏，进攻端效率一直很高，相持阶段几乎没有给对手机会。\n\n"
    "从技术统计看，她前三板质量明显占优，接发球环节的稳定性也保持得不错。\n\n"
    "这场胜利让她的晋级形势更加明朗，接下来还将面对更强的对手。\n\n"
    "本文由AI生成。"
)


def _draft(body: str = BODY, title: str = "王曼昱以明显优势夺冠") -> ContentDraft:
    return ContentDraft(
        content_type=MICRO_POST, title=title, body=body,
        summary="整场比赛节奏在握。", tags=["国乒"], generated_by="llm:test",
        opening="王曼昱以明显优势夺冠。",
    )


def _content(d: ContentDraft) -> dict:
    """把草稿还原成 ``payload["content"]`` 的形状（与生产写入一致）。"""
    return {
        "content_type": d.content_type, "title": d.title, "body": d.body,
        "summary": d.summary, "opening": d.opening,
        "video_caption": "", "tags": list(d.tags),
        "subheadings": [], "facts": [], "shots": [], "subtitles": [],
        "material_requirements": [], "cover_requirement": "",
    }


def _ctx(content_id: str, topic: dict):
    from content_quality.models import ReviewContext
    d = _draft()
    return ReviewContext(
        content_id=content_id, content_type=MICRO_POST, version=1, draft=d,
        topic=dict(topic),
        generation={"is_ai": True, "model": "deepseek-v4-pro",
                    "provider": "openai_compatible", "prompt_version": "v2"},
        assets=(), media_required=False, mode="dry_run",
        extra={"ai_label_applied": True}, now=REVIEW_NOW,
    )


class _Task(SimpleNamespace):
    pass


def _task(task_id: str, status: str, *, content: dict | None = None,
          content_type: str = MICRO_POST, trend_id: str | None = None,
          title: str = FRESH_TOPIC["title"]) -> _Task:
    # 夹具补齐采集标题：真实任务行恒带采集时的 title；资质判定只看标题与
    # 采集原文、不再采信模型标签（P5-A），不影响本文件各项断言的意图。
    return _Task(
        task_id=task_id, status=status, content_type=content_type,
        trend_id=trend_id, title=title,
        payload={"content": content or _content(_draft())},
    )


class _Queue:
    """只实现 ``get_task`` 的最小可信存储替身。"""

    def __init__(self, tasks):
        self._tasks = {t.task_id: t for t in tasks}

    def get_task(self, task_id):          # noqa: D401
        return self._tasks.get(str(task_id))


class _Asset(SimpleNamespace):
    pass


class _Registry:
    def __init__(self, assets):
        self._assets = list(assets)

    def list_by_trend(self, trend_id):    # noqa: ARG002
        return list(self._assets)

    def available_license_columns(self):
        """模拟生产库（31 列）：12 个授权扩展列都在。"""
        from ttauto.media.registry import LICENSE_COLUMNS

        return frozenset(LICENSE_COLUMNS)


#: V4.2-B2-1a：一份**完整**的结构化授权台账（自有素材路径）。
#:
#: 旧夹具只写 ``rights_status="owned"``、没有任何台账字段，却期望闸门放行 ——
#: 那正是 A-3 要禁止的"无台账即放行"。现在夹具补齐台账，断言强度与结论都不变，
#: 但"为什么能过"从"恰好没查"变成了真实理由。
_LICENSE_LEDGER = dict(
    rights_holder="本账号运营方",
    license_type="statutory",
    license_source="statutory",
    license_document_path="",
    license_document_sha256="",
    license_valid_from="2025-01-01",
    license_valid_until="perpetual",
    license_territory="worldwide",
    allowed_uses='["editorial", "commercial", "adapt"]',
    attribution_required=0,
    attribution_text="",
    portrait_rights_status="none_applicable",
    license_evidence="自有素材：由本账号运营方拍摄/制作，权属归本账号运营方",
)


def _unknown_asset() -> _Asset:
    """真实库里的样子：rights_status=unknown、无本地文件 → 不是发布候选。"""
    return _Asset(asset_id="a-unknown-1", media_type="image",
                  rights_status="unknown", verification_status="UNVERIFIED",
                  file_present=False, publish_candidate=False, sha256="")


def _verified_asset(path=None) -> _Asset:
    """已授权素材（带完整结构化授权台账）。

    V3.3.1 起，放行前会**重新计算文件哈希**并与登记值比对，
    所以正向对照必须给一个真实文件 —— 只填一个假 sha256 的素材
    在真实链路上本来就过不去（算不出哈希 = 无法证明文件没被换过）。
    """
    if path is None:
        return _Asset(asset_id="a-ok-1", media_type="image",
                      rights_status="owned", verification_status="VERIFIED",
                      file_present=True, publish_candidate=True, sha256="a" * 64,
                      local_path="", **_LICENSE_LEDGER)
    p = Path(path)
    return _Asset(asset_id="a-ok-1", media_type="image",
                  rights_status="owned", verification_status="VERIFIED",
                  file_present=True, publish_candidate=True,
                  sha256=hashlib.sha256(p.read_bytes()).hexdigest(),
                  local_path=str(p), **_LICENSE_LEDGER)


# ---------------------------------------------------------------------------
# 夹具：一条真实 PASS 审核记录（内容新鲜）
# ---------------------------------------------------------------------------
@pytest.fixture(autouse=True)
def _seal_key_present():
    """确保封签密钥**真实存在**（V4.2-A.4 / N-3 后必需）。

    ``seal_key.status()`` 以前内部调 ``load()``，缺文件时会顺手生成一把密钥；
    发布闸门的 ``seal_key_available`` 因此"永远通过"。N-3 把 ``status()``
    改成纯只读之后，这个"顺手生成"没有了 —— 这是**预期中的正确行为**：
    没有封签密钥就签不出、也验不了长期封签，闸门本就该拒绝。

    本文件里的用例检验的是"通道/内容一致性/伪造字段"等，不是"密钥缺失场景"，
    所以在会话级隔离密钥目录里显式建一把。**一条断言都没有减少**：
    ``seal_key_available`` 仍然真实参与终判。
    """
    from content_quality import seal_key
    seal_key.load()


@pytest.fixture()
def pass_case(tmp_path):
    rec = AuditRecorder(tmp_path / "review", timezone="Asia/Shanghai")
    conf = ReviewConfig(second_review_policy="never")
    out = review_content(_ctx("t-v331-pass", FRESH_TOPIC), config=conf, recorder=rec)
    assert out.decision.decision == DECISION_PASS, out.decision.reasons
    return rec, out


@pytest.fixture()
def reject_case(tmp_path):
    """真实 REJECT 审核记录：内容一字不改，只是话题过期 20 天。"""
    rec = AuditRecorder(tmp_path / "review_r", timezone="Asia/Shanghai")
    conf = ReviewConfig(second_review_policy="never")
    out = review_content(_ctx("t-v331-stale", STALE_TOPIC), config=conf, recorder=rec)
    assert out.decision.decision != DECISION_PASS, "用例要求这条必须是 REJECT"
    return rec, out


def _gate(rec, queue=None, registry=None, **kw):
    # 本用例集内容为 AI 生成；由测试装配声明使用平台「引用 AI」。
    # 该标记走闸门构造参数（可信装配），不来自调用方 payload，不改封签记录。
    # 原有断言一条不放宽：伪造 READY、内容不一致、通道未验证等仍按原意检查。
    kw.setdefault("platform_cite_ai", True)
    return ReleaseGate(rec, timezone="Asia/Shanghai",
                       task_queue=queue, media_registry=registry, **kw)


def _failed(res) -> set:
    return {c.name for c in res.checks if not c.ok}


# ---------------------------------------------------------------------------
# 攻击 1：payload 伪造 READY（真实状态是 BLOCKED）
# ---------------------------------------------------------------------------
def test_v331_forged_ready_in_payload_is_rejected(pass_case):
    rec, out = pass_case
    queue = _Queue([_task("t-v331-pass", "BLOCKED")])
    pub = ToutiaoPublisher(enabled=True, gate=_gate(rec, queue), task_queue=queue)

    with pytest.raises(PublishBlockedError) as ei:
        pub.publish(MICRO_POST, {
            "task_id": "t-v331-pass",
            "status": "READY",            # ← 伪造
            "task_status": "READY",       # ← 换个名字再伪造一次
            "content": _content(_draft()),
        })
    assert "task_ready" in str(ei.value) or "BLOCKED" in str(ei.value)

    # 直接用闸门验证：状态取自存储，payload 的 READY 完全不起作用
    res = _gate(rec, queue).check_by_task_id("t-v331-pass")
    assert res.ok is False
    assert "task_ready" in _failed(res)
    assert res.trusted is True


# ---------------------------------------------------------------------------
# 攻击 2：payload 伪造 PASS 判定
# ---------------------------------------------------------------------------
def test_v331_forged_pass_decision_is_rejected(tmp_path):
    rec = AuditRecorder(tmp_path / "review", timezone="Asia/Shanghai")   # 空仓库
    queue = _Queue([_task("t-v331-pass", "READY")])
    pub = ToutiaoPublisher(enabled=True, gate=_gate(rec, queue), task_queue=queue)

    with pytest.raises(PublishBlockedError):
        pub.publish(MICRO_POST, {
            "task_id": "t-v331-pass",
            "decision": "PASS",
            "final_decision": "PASS",
            "review": {"final_decision": "PASS", "completed": True,
                       "blocking_reasons": []},
            "rights_check": {"ok": True, "required": False},
            "content": _content(_draft()),
        })
    res = _gate(rec, queue).check_by_task_id("t-v331-pass")
    assert res.ok is False
    assert "review_record_exists" in _failed(res)


# ---------------------------------------------------------------------------
# 攻击 3：任务不存在，但声明 READY
# ---------------------------------------------------------------------------
def test_v331_missing_task_cannot_be_released(pass_case):
    rec, _ = pass_case
    queue = _Queue([])                          # 库里没有这个任务
    pub = ToutiaoPublisher(enabled=True, gate=_gate(rec, queue), task_queue=queue)

    with pytest.raises(PublishBlockedError) as ei:
        pub.publish(MICRO_POST, {"task_id": "ghost", "status": "READY",
                                 "content": _content(_draft())})
    assert "不存在" in str(ei.value)

    res = _gate(rec, queue).check_by_task_id("ghost")
    assert res.ok is False
    assert "TASK_NOT_FOUND" in _failed(res)


# ---------------------------------------------------------------------------
# 攻击 4：READY + 审核判定 REJECT
# ---------------------------------------------------------------------------
def test_v331_ready_with_reject_record_is_rejected(reject_case):
    rec, _out = reject_case
    queue = _Queue([_task("t-v331-stale", "READY")])
    res = _gate(rec, queue).check_by_task_id("t-v331-stale")
    assert res.ok is False
    assert {"decision_pass", "no_blocking_reason"} <= _failed(res)


# ---------------------------------------------------------------------------
# 攻击 5：审核记录对应的是**旧内容**（内容改过 → 旧审核失效）
# ---------------------------------------------------------------------------
def test_v331_review_of_old_content_is_invalidated(pass_case):
    rec, _out = pass_case
    changed = _draft(body=BODY + "\n\n后来这段是改过的，没重新审核。")
    queue = _Queue([_task("t-v331-pass", "READY", content=_content(changed))])
    res = _gate(rec, queue).check_by_task_id("t-v331-pass")
    assert res.ok is False, "内容改过还能放行，说明复核没跟上内容版本"
    assert "review_record_exists" in _failed(res)


# ---------------------------------------------------------------------------
# 攻击 6：待发布内容 ≠ 被审核内容（审核 A、发布 B）
# ---------------------------------------------------------------------------
@pytest.fixture
def bound_pass(tmp_path):
    from ttauto.queue import TaskQueue, topic_review
    from ttauto.timeutil import now_iso
    from content_quality.task_review_binding import bind_review
    rec = AuditRecorder(tmp_path / "bound-review", timezone="Asia/Shanghai")
    with TaskQueue(tmp_path / "bound.db").init_db() as queue:
        tid = "t-v331-pass"
        topic = dict(FRESH_TOPIC, collected_at=now_iso())
        task, _ = queue.create_task(task_id=tid, task_type="hotspot", dedup_key=tid,
                                     source=topic["source"], source_url=topic["source_url"],
                                     title=topic["title"], content_type=MICRO_POST,
                                     status="COLLECTED", payload=topic)
        topic_review.ensure_pass(queue, task)
        queue.update_status(tid, "SELECTED")
        source = queue.get_content_revision(tid)
        ctx = _ctx(tid, topic)
        ctx.now = topic["collected_at"]
        ctx.input_revision_id = source.revision_id
        out = review_content(ctx, config=ReviewConfig(second_review_policy="never"), recorder=rec)
        assert out.decision.decision == DECISION_PASS
        saved = queue.update_status(tid, "CONTENT_GENERATED", expected_revision=source,
                                    payload={"content": _content(_draft())})
        bind_review(rec, queue, source, saved.committed_revision, out)
        queue.update_status(tid, "QUALITY_PASSED")
        queue.update_status(tid, "READY")
        yield rec, out, queue


def test_v331_publish_content_mismatch_is_rejected(bound_pass):
    rec, _out, queue = bound_pass
    pub = ToutiaoPublisher(enabled=True, gate=_gate(rec, queue), task_queue=queue)

    tampered = _content(_draft(body=BODY + "\n\n塞进来的私货。"))
    with pytest.raises(PublishBlockedError) as ei:
        pub.publish(MICRO_POST, {"task_id": "t-v331-pass", "content": tampered})
    assert "不一致" in str(ei.value)

    # 对照：内容一致时，这一步不会因为"不一致"被拒
    with pytest.raises(PublishBlockedError) as ei2:
        pub.publish(MICRO_POST, {"task_id": "t-v331-pass",
                                 "content": _content(_draft())})
    assert "不一致" not in str(ei2.value)


# ---------------------------------------------------------------------------
# 攻击 7：UNKNOWN 素材尝试放行
# ---------------------------------------------------------------------------
def test_v331_unknown_asset_blocks_release(pass_case, tmp_path):
    rec, out = pass_case
    queue = _Queue([_task("t-v331-pass", "READY",
                          trend_id=FRESH_TOPIC["trend_id"])])

    # 有素材、但授权 unknown → 必须拦
    bad = _gate(rec, queue, _Registry([_unknown_asset()]),
                require_media_types=(MICRO_POST,))
    res_bad = bad.check_by_task_id("t-v331-pass")
    assert res_bad.ok is False
    assert {"media_ok", "license_ok"} & _failed(res_bad)

    # 正向对照：同一份内容、同一个任务，素材换成已授权（真实文件 + 哈希一致）→ 放过
    img = tmp_path / "ok.jpg"
    img.write_bytes(b"\xff\xd8\xff\xe0v331-real-asset")
    good = _gate(rec, queue, _Registry([_verified_asset(img)]),
                 require_media_types=(MICRO_POST,))
    res_good = good.check_by_task_id("t-v331-pass")
    assert {"media_ok", "license_ok"} & _failed(res_good) == set(), \
        [c.name for c in res_good.checks if not c.ok]


def test_v331_swapped_asset_file_after_review_is_rejected(pass_case, tmp_path):
    """审核后把素材文件换掉 → 放行前重算哈希必须发现。

    这是 §六 的**时序缺口**：``publish_candidate`` 是登记表里的字段，
    文件被换了它不会自己变。如果只在审核时算一次哈希，绑定就在最需要
    生效的时刻失效了 —— 与 B-027 是同一类错误（信任了一个会过期的标记）。
    """
    rec, _ = pass_case
    img = tmp_path / "swap.jpg"
    img.write_bytes(b"\xff\xd8\xff\xe0original")
    asset = _verified_asset(img)          # 登记的是原文件哈希
    img.write_bytes(b"\xff\xd8\xff\xe0swapped")  # 审核之后被换掉

    queue = _Queue([_task("t-v331-pass", "READY",
                          trend_id=FRESH_TOPIC["trend_id"])])
    gate = _gate(rec, queue, _Registry([asset]), require_media_types=(MICRO_POST,))
    res = gate.check_by_task_id("t-v331-pass")
    assert res.ok is False
    assert "license_ok" in _failed(res)
    assert res.assets[0]["hash_recheck"] == "HASH_MISMATCH"


# ---------------------------------------------------------------------------
# 攻击 8：真实世界的 READY + 陈旧话题（20 天前采集）
# ---------------------------------------------------------------------------
def test_v331_stale_topic_ready_is_rejected(reject_case):
    rec, out = reject_case
    queue = _Queue([_task("t-v331-stale", "READY")])
    res = _gate(rec, queue).check_by_task_id("t-v331-stale")
    assert res.ok is False
    assert "no_blocking_reason" in _failed(res)
    detail = " ".join(r for r in res.reasons)
    assert "TOPIC_STALE" in detail, detail


# ---------------------------------------------------------------------------
# 正向对照：READY + 有效 PASS 必须真的能过闸门
# ---------------------------------------------------------------------------
def test_v331_positive_control_valid_pass_passes_gate(bound_pass):
    rec, out, queue = bound_pass
    res = _gate(rec, queue).check_by_task_id("t-v331-pass")
    assert res.ok is True, [(c.name, c.detail) for c in res.checks if not c.ok]
    assert res.trusted is True
    assert res.content_sha256 == out.sha256
    assert res.review_version >= 1


def test_v331_positive_control_still_refused_for_channel_reason(bound_pass):
    """闸门放行 ≠ 能发布。通道本身未验证时，发布器仍必须拒绝。

    这一条防的是另一种误读：把"闸门过了"读成"可以发了"。
    """
    rec, _, queue = bound_pass
    pub = ToutiaoPublisher(enabled=True, gate=_gate(rec, queue), task_queue=queue)
    with pytest.raises(PublishBlockedError) as ei:
        pub.publish(MICRO_POST, {"task_id": "t-v331-pass",
                                 "content": _content(_draft())})
    assert "通道未验证" in str(ei.value)


# ---------------------------------------------------------------------------
# fail closed：闸门/存储没接全，一律拒绝
# ---------------------------------------------------------------------------
def test_v331_gate_without_task_store_fails_closed(pass_case):
    rec, _ = pass_case
    res = ReleaseGate(rec, timezone="Asia/Shanghai").check_by_task_id("t-v331-pass")
    assert res.ok is False
    assert "TASK_STORE_UNAVAILABLE" in _failed(res)


def test_v331_publisher_without_task_store_fails_closed(pass_case):
    rec, _ = pass_case
    pub = ToutiaoPublisher(enabled=True, gate=_gate(rec), task_queue=None)
    with pytest.raises(PublishBlockedError) as ei:
        pub.publish(MICRO_POST, {"task_id": "t-v331-pass",
                                 "content": _content(_draft())})
    assert "任务存储" in str(ei.value)


def test_v331_publisher_without_gate_fails_closed():
    pub = ToutiaoPublisher(enabled=True, gate=None, task_queue=_Queue([]))
    with pytest.raises(PublishBlockedError) as ei:
        pub.publish(MICRO_POST, {"task_id": "x", "content": _content(_draft())})
    assert "闸门" in str(ei.value)


# ---------------------------------------------------------------------------
# 诊断路径必须自报门第：trusted=False 的结果不得当放行依据
# ---------------------------------------------------------------------------
def test_v331_diagnostic_check_is_marked_untrusted(pass_case):
    rec, out = pass_case
    res = ReleaseGate(rec, timezone="Asia/Shanghai").check(
        content_id="t-v331-pass", content_sha256=out.sha256, task_status="READY")
    assert res.ok is True          # 诊断路径确实能判"看起来没问题"
    assert res.trusted is False    # 但必须标明"入参是调用方给的"


def test_v331_caller_supplied_status_is_ignored_by_trusted_path(pass_case):
    """同一个任务，存储里是 BLOCKED，谁来说 READY 都没用。"""
    rec, _ = pass_case
    queue = _Queue([_task("t-v331-pass", "BLOCKED")])
    res = _gate(rec, queue).check_by_task_id("t-v331-pass")
    assert res.ok is False
    assert "task_ready" in _failed(res)


# ---------------------------------------------------------------------------
# §十.2 ReleaseGate 不能被绕过：trusted 不是可以自报的开关
# ---------------------------------------------------------------------------
def test_v331_check_rejects_caller_setting_trusted(pass_case):
    """直接 ``check(trusted=True)`` 必须抛错，而不是返回一个"可信"结果。

    这是 B-027 的同一个坑换了个位置：如果 ``trusted`` 是公开可传的布尔量，
    调用方照样能让闸门替自己背书。令牌让这条路彻底断掉。
    """
    rec, out = pass_case
    gate = ReleaseGate(rec, timezone="Asia/Shanghai")
    with pytest.raises(PermissionError):
        gate.check(content_id="t-v331-pass", content_sha256=out.sha256,
                   task_status="READY", trusted=True)


def test_v331_check_task_cannot_be_forced_trusted(pass_case):
    """``check_task`` 的 ``**kwargs`` 是另一个可以偷渡 trusted 的缝。"""
    rec, _ = pass_case
    gate = ReleaseGate(rec, timezone="Asia/Shanghai")
    task = _task("t-v331-pass", "READY")
    with pytest.raises(PermissionError):
        gate.check_task(task, trusted=True)


def test_v331_trusted_flag_only_from_documented_entries(pass_case):
    """可信结果只能出自 check_by_task_id；其它入口一律 trusted=False。"""
    rec, out = pass_case
    gate = ReleaseGate(rec, timezone="Asia/Shanghai")
    # 可信入口
    trusted_res = gate.check_by_task_id("t-v331-pass")
    assert trusted_res.trusted is True
    # 诊断入口（参数由调用方给）
    diag = gate.check(content_id="t-v331-pass", content_sha256=out.sha256,
                      task_status="READY")
    assert diag.trusted is False
    # 任务对象入口（任务对象由调用方构造，因此不可信）
    obj_res = gate.check_task(_task("t-v331-pass", "READY"))
    assert obj_res.trusted is False
