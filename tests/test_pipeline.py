"""内容流水线测试（阶段 3 · 需求 7.5 队列集成 / 断点恢复）。

验证端到端状态推进（复用阶段 2 状态机）：
    COLLECTED → SELECTED → CONTENT_GENERATED → QUALITY_PASSED → READY
以及：素材闸门拦截、生成失败落 FAILED、非法状态拒绝、批量运行、重启后仍可追溯。
"""
from __future__ import annotations

import pytest

from ttauto.pipeline import ContentPipeline, topic_from_task
from ttauto.queue import (
    COLLECTED,
    CONTENT_GENERATED,
    FAILED,
    QUALITY_PASSED,
    READY,
    SELECTED,
    TaskQueue,
)
from ttauto.writer import ARTICLE, MICRO_POST, VIDEO
from ttauto.writer.model_client import ModelTimeout, ModelNotConfigured
from ttauto.writer.service import ContentGenerationService, PROMPT_VERSION


def _pipe_with_client(env, client) -> ContentPipeline:
    gen = ContentGenerationService(client, timezone="Asia/Shanghai")
    return ContentPipeline(env["config"], env["queue"], gen, env["media"])


# ------------------------------------------------------- 成功：微头条
def test_micro_post_reaches_ready(pipeline_env, seed):
    env = pipeline_env
    task = seed(env["queue"])
    assert task.status == COLLECTED

    outcome = env["pipeline"].run_for_task(task.task_id, MICRO_POST)

    assert outcome.ok is True
    assert outcome.final_status == READY
    assert outcome.stage == "ready"
    assert outcome.generation_ok is True
    assert outcome.model == "mock-model"
    assert outcome.model_status == "MODEL_OK"

    stored = env["queue"].get_task(task.task_id)
    assert stored.status == READY
    assert stored.payload["content"]["body"]
    assert stored.payload["generation"]["is_ai"] is True
    assert stored.payload["content_fingerprint"]


def test_pipeline_records_fingerprint_and_evidence(pipeline_env, seed):
    env = pipeline_env
    task = seed(env["queue"])
    env["pipeline"].run_for_task(task.task_id, MICRO_POST)
    stored = env["queue"].get_task(task.task_id)
    assert stored.payload["generation"]["model"] == "mock-model"
    # 与常量对齐，而不是写死版本号：提示词升版时这条断言不该误报
    assert stored.payload["generation"]["prompt_version"] == PROMPT_VERSION


# ------------------------------------------- 素材闸门：文章/视频被拦
def test_article_blocked_by_media_gate(pipeline_env, seed):
    env = pipeline_env
    task = seed(env["queue"])
    outcome = env["pipeline"].run_for_task(task.task_id, ARTICLE)

    assert outcome.ok is False
    assert outcome.stage == "media"
    assert outcome.final_status == QUALITY_PASSED       # 文案合格，但缺授权素材
    assert outcome.media_ready is False
    assert "unknown" in outcome.reason or "授权" in outcome.reason

    stored = env["queue"].get_task(task.task_id)
    assert stored.status == QUALITY_PASSED              # 不得谎报 READY
    assert stored.payload["quality_check"]["ok"] is True
    assert stored.payload["rights_check"]["required"] is True


def test_video_blocked_by_media_gate(pipeline_env, seed):
    env = pipeline_env
    task = seed(env["queue"])
    outcome = env["pipeline"].run_for_task(task.task_id, VIDEO)
    assert outcome.final_status == QUALITY_PASSED
    assert outcome.ok is False
    assert env["queue"].get_task(task.task_id).status == QUALITY_PASSED


def test_platform_media_registered_link_only(pipeline_env, seed):
    env = pipeline_env
    task = seed(env["queue"], trend_id="t-media-1")
    env["pipeline"].run_for_task(task.task_id, ARTICLE)

    assets = env["registry"].list_by_trend("t-media-1")
    assert len(assets) == 1
    a = assets[0]
    assert a.rights_status == "unknown"
    assert a.local_path is None
    assert a.download_status == "SKIPPED_NO_RIGHTS"
    assert a.publish_candidate is False


def test_article_reaches_ready_when_authorized_media_present(pipeline_env, seed, png_bytes, owned_image_ledger):
    env = pipeline_env
    trend = "t-media-ok"
    # 先放入一份已授权、已校验的素材
    env["media"].import_asset(
        source_url="https://self.example.com/cover.png", media_type="image", trend_id=trend,
        rights_status="owned", data=png_bytes, filename="cover.png",
        license_evidence="自有素材：测试运营方拍摄制作并拥有完整权属", **owned_image_ledger,
    )
    task = seed(env["queue"], trend_id=trend)
    outcome = env["pipeline"].run_for_task(task.task_id, ARTICLE)

    assert outcome.ok is True
    assert outcome.final_status == READY
    assert outcome.media_ready is True
    assert outcome.asset_ids
    assert env["queue"].get_task(task.task_id).status == READY


# ------------------------------------------------ 失败与非法状态
def test_generation_failure_marks_task_failed(pipeline_env, seed):
    env = pipeline_env
    task = seed(env["queue"])
    pipe = _pipe_with_client(env, env["make_client"](error=ModelTimeout("模型超时")))
    outcome = pipe.run_for_task(task.task_id, MICRO_POST)

    assert outcome.ok is False
    assert outcome.final_status == FAILED
    assert outcome.stage == "generate"
    stored = env["queue"].get_task(task.task_id)
    assert stored.status == FAILED
    assert stored.last_error


def test_model_not_configured_marks_failed_and_reports_blocked(pipeline_env, seed):
    env = pipeline_env
    task = seed(env["queue"])
    pipe = _pipe_with_client(env, env["make_client"](error=ModelNotConfigured("无密钥")))
    outcome = pipe.run_for_task(task.task_id, MICRO_POST)
    assert outcome.model_status == "MODEL_BLOCKED"
    assert env["queue"].get_task(task.task_id).status == FAILED


def test_placeholder_content_fails_pipeline(pipeline_env, seed):
    env = pipeline_env
    task = seed(env["queue"])
    bad = {"opening": "开头", "body": "这是一段 placeholder 占位文本。"}
    pipe = _pipe_with_client(env, env["make_client"](micro=bad))
    outcome = pipe.run_for_task(task.task_id, MICRO_POST)
    assert outcome.ok is False
    assert outcome.final_status == FAILED
    assert "Placeholder" in outcome.reason or "生成失败" in outcome.reason


def test_pipeline_rejects_task_in_wrong_state(pipeline_env, seed):
    env = pipeline_env
    task = seed(env["queue"])
    assert env["pipeline"].run_for_task(task.task_id, MICRO_POST).final_status == READY
    # 再次对已 READY 的任务跑文章 → 必须被状态机拒绝
    again = env["pipeline"].run_for_task(task.task_id, ARTICLE)
    assert again.ok is False
    assert again.stage == "select"
    assert "只有 COLLECTED/SELECTED" in again.reason


def test_pipeline_missing_task(pipeline_env):
    outcome = pipeline_env["pipeline"].run_for_task("no-such-task", MICRO_POST)
    assert outcome.ok is False
    assert outcome.stage == "load"
    assert "不存在" in outcome.reason


def test_pipeline_unknown_type_raises(pipeline_env, seed):
    env = pipeline_env
    task = seed(env["queue"])
    with pytest.raises(ValueError):
        env["pipeline"].run_for_task(task.task_id, "podcast")


# ------------------------------------------------------------ 批量
def _distinct_client(content_type):
    """构造「按热点标题产出不同文案」的客户端，用于批量流程验证。"""
    import re

    from ttauto.writer.model_client import MockModelClient

    def router(system: str, user: str):
        m = re.search(r"热点标题：(.+)", user)
        title = m.group(1).strip() if m else "热点"
        if content_type == ARTICLE:
            return {
                "title": title,
                "summary": f"{title}的要点摘要，供读者快速了解。",
                "body": f"{title}相关的背景与影响值得梳理，本文从多个角度展开说明。",
                "tags": ["热点"],
            }
        if content_type == MICRO_POST:
            return {
                "opening": f"{title}值得留意。",
                "body": f"{title}的相关情况正在发展，后续仍需继续观察。",
                "tags": ["热点"],
            }
        return {"title": title, "caption": f"{title}配文",
                "script": f"{title}的视频解说脚本内容。"}

    return MockModelClient([router] * 20)


def _distinct_pipe(env, content_type) -> ContentPipeline:
    gen = ContentGenerationService(_distinct_client(content_type), timezone="Asia/Shanghai")
    return ContentPipeline(env["config"], env["queue"], gen, env["media"])


def test_run_batch_micro_posts_all_ready(pipeline_env, seed):
    env = pipeline_env
    seed(env["queue"], title="热点甲", trend_id="tA")
    seed(env["queue"], title="热点乙", trend_id="tB")
    report = _distinct_pipe(env, MICRO_POST).run_batch(content_types=[MICRO_POST], per_type=2)

    assert report["total"] == 2
    assert report["ok"] == 2
    assert report["by_status"].get(READY) == 2


def test_run_batch_articles_wait_for_media(pipeline_env, seed):
    env = pipeline_env
    seed(env["queue"], title="文章标题甲", trend_id="tC")
    seed(env["queue"], title="文章标题乙", trend_id="tD")
    report = _distinct_pipe(env, ARTICLE).run_batch(content_types=[ARTICLE], per_type=2)

    assert report["total"] == 2
    assert report["ok"] == 0
    assert report["by_status"].get(QUALITY_PASSED) == 2


def test_run_batch_detects_duplicate_content(pipeline_env, seed):
    """默认 mock 对同一体裁返回完全相同的文案 → 第 2 条应被查重拦截。"""
    env = pipeline_env
    seed(env["queue"], title="重复甲", trend_id="tG")
    seed(env["queue"], title="重复乙", trend_id="tH")
    report = env["pipeline"].run_batch(content_types=[MICRO_POST], per_type=2)

    assert report["total"] == 2
    assert report["ok"] == 1
    assert report["by_status"].get(READY) == 1
    failed = [o for o in report["outcomes"] if o["final_status"] == FAILED]
    assert len(failed) == 1
    assert any("DUPLICATE_CONTENT" in e for e in failed[0]["validation_errors"])


# -------------------------------------------------- 选题转换 / 断点恢复
def test_topic_from_task_uses_real_fields(pipeline_env, seed):
    env = pipeline_env
    task = seed(env["queue"], title="真实标题", trend_id="tE", hot_value=12345678)
    topic = topic_from_task(task)
    assert topic["title"] == "真实标题"
    assert topic["trend_id"] == "tE"
    assert topic["hot_value"] == 12345678
    assert topic["source_url"]


def test_state_visible_after_reopen(pipeline_env, seed, tmp_path):
    env = pipeline_env
    task = seed(env["queue"])
    env["pipeline"].run_for_task(task.task_id, MICRO_POST)

    # 模拟进程重启：新开一个连接读同一个数据库文件
    q2 = TaskQueue(tmp_path / "q.db", timezone="Asia/Shanghai")
    q2.init_db()
    try:
        stored = q2.get_task(task.task_id)
        assert stored is not None
        assert stored.status == READY
        assert stored.payload["content"]["body"]
        assert stored.payload["content_fingerprint"]
        assert stored.payload["generation"]["is_ai"] is True
    finally:
        q2.close()


def test_run_batch_defaults_to_all_content_types(pipeline_env, seed):
    env = pipeline_env
    seed(env["queue"], title="默认甲", trend_id="tF")
    report = env["pipeline"].run_batch(per_type=1)
    assert set(report["content_types"]) == {ARTICLE, MICRO_POST, VIDEO}


# ======================================================================
# 素材闸门不得因「缺 trend_id」而被跳过（本轮真实事故回归）
# ======================================================================
def test_article_without_trend_id_is_blocked_by_media_gate(pipeline_env, seed):
    """真实事故：采集任务没有 trend_id 时，article 曾绕过素材闸门直接进 READY。

    正确行为：体裁需要素材就必须有「权益检查通过」的素材；拿不出就停在
    QUALITY_PASSED，且 rights_check 必须如实记 ok=False（不能记成 ok=True）。
    """
    env = pipeline_env
    task = seed(env["queue"], title="无 trend_id 的文章热点", trend_id=None)

    outcome = env["pipeline"].run_for_task(task.task_id, ARTICLE)

    assert outcome.final_status == QUALITY_PASSED, "缺素材的文章不得进入 READY"
    assert outcome.stage == "media"
    assert outcome.ok is False
    assert "trend_id" in outcome.reason

    stored = env["queue"].get_task(task.task_id)
    assert stored.status == QUALITY_PASSED
    rights = stored.payload["rights_check"]
    assert rights["required"] is True
    assert rights["ok"] is False, "拿不出合格素材时 rights_check 不能是 true"
    assert rights["readiness_checked"] is False
    assert rights["trend_id"] == ""


def test_video_without_trend_id_is_blocked_by_media_gate(pipeline_env, seed):
    env = pipeline_env
    task = seed(env["queue"], title="无 trend_id 的视频热点", trend_id=None)

    outcome = env["pipeline"].run_for_task(task.task_id, VIDEO)

    assert outcome.final_status == QUALITY_PASSED
    assert outcome.stage == "video_production"
    assert outcome.error_codes == ["VIDEO_RENDER_PENDING"]
    assert env["queue"].get_task(task.task_id).payload["rights_check"]["ok"] is False


def test_micro_post_without_trend_id_still_reaches_ready(pipeline_env, seed):
    """微头条不需要素材，缺 trend_id 时照常进 READY —— 不能一刀切全拦。"""
    env = pipeline_env
    task = seed(env["queue"], title="无 trend_id 的微头条热点", trend_id=None)

    outcome = env["pipeline"].run_for_task(task.task_id, MICRO_POST)

    assert outcome.final_status == READY
    rights = env["queue"].get_task(task.task_id).payload["rights_check"]
    assert rights["required"] is False
    assert rights["ok"] is True


def test_article_with_trend_id_but_no_asset_is_blocked(pipeline_env, seed):
    """有 trend_id、但该热点没登记任何素材 → 同样拦在素材闸门。"""
    env = pipeline_env
    task = seed(env["queue"], title="有 trend_id 但无素材的热点")

    outcome = env["pipeline"].run_for_task(task.task_id, ARTICLE)

    assert outcome.final_status == QUALITY_PASSED
    rights = env["queue"].get_task(task.task_id).payload["rights_check"]
    assert rights["required"] is True
    assert rights["ok"] is False
    assert rights["readiness_checked"] is True
    assert rights["trend_id"]


# ======================================================================
# 素材闸门不得因「缺 trend_id」而被跳过（本轮真实事故回归）
# ======================================================================
def test_article_without_trend_id_is_blocked_by_media_gate(pipeline_env, seed):
    """真实事故：采集任务没有 trend_id 时，article 曾绕过素材闸门直接进 READY。

    正确行为：体裁需要素材就必须有「权益检查通过」的素材；拿不出就停在
    QUALITY_PASSED，且 rights_check 必须如实记 ok=False（不能记成 ok=True）。
    """
    env = pipeline_env
    task = seed(env["queue"], title="无 trend_id 的文章热点", trend_id=None)

    outcome = env["pipeline"].run_for_task(task.task_id, ARTICLE)

    assert outcome.final_status == QUALITY_PASSED, "缺素材的文章不得进入 READY"
    assert outcome.stage == "media"
    assert outcome.ok is False
    assert "trend_id" in outcome.reason

    stored = env["queue"].get_task(task.task_id)
    assert stored.status == QUALITY_PASSED
    rights = stored.payload["rights_check"]
    assert rights["required"] is True
    assert rights["ok"] is False, "拿不出合格素材时 rights_check 不能是 true"
    assert rights["readiness_checked"] is False
    assert rights["trend_id"] == ""


def test_video_without_trend_id_is_blocked_by_media_gate(pipeline_env, seed):
    env = pipeline_env
    task = seed(env["queue"], title="无 trend_id 的视频热点", trend_id=None)

    outcome = env["pipeline"].run_for_task(task.task_id, VIDEO)

    assert outcome.final_status == QUALITY_PASSED
    assert outcome.stage == "video_production"
    assert outcome.error_codes == ["VIDEO_RENDER_PENDING"]
    assert env["queue"].get_task(task.task_id).payload["rights_check"]["ok"] is False


def test_micro_post_without_trend_id_still_reaches_ready(pipeline_env, seed):
    """微头条不需要素材，缺 trend_id 时照常进 READY —— 不能一刀切全拦。"""
    env = pipeline_env
    task = seed(env["queue"], title="无 trend_id 的微头条热点", trend_id=None)

    outcome = env["pipeline"].run_for_task(task.task_id, MICRO_POST)

    assert outcome.final_status == READY
    rights = env["queue"].get_task(task.task_id).payload["rights_check"]
    assert rights["required"] is False
    assert rights["ok"] is True


def test_article_with_trend_id_but_no_asset_is_blocked(pipeline_env, seed):
    """有 trend_id、但该热点没登记任何素材 → 同样拦在素材闸门。"""
    env = pipeline_env
    task = seed(env["queue"], title="有 trend_id 但无素材的热点")

    outcome = env["pipeline"].run_for_task(task.task_id, ARTICLE)

    assert outcome.final_status == QUALITY_PASSED
    rights = env["queue"].get_task(task.task_id).payload["rights_check"]
    assert rights["required"] is True
    assert rights["ok"] is False
    assert rights["readiness_checked"] is True
    assert rights["trend_id"]
