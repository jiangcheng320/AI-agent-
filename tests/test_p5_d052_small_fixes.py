"""D-052 第 4 项（授权 16:45）：配图预算计数键回退 task_id；稿件侧来源记录含模型名、提示词、
生成时间；runner 注入配图后端补测试。全部 mock HTTP。"""
from __future__ import annotations

import pytest

from ttauto.media.ai_illustration import IllustrationService
from ttauto.media.ark_image_generator import (
    ArkImageGenerator, ImageCallBudget, reset_default_budget,
)
from ttauto.writer import ARTICLE, ContentDraft

from test_p5_d051_illustration import FakeSession, FakeResp, _ok_payload, _png


@pytest.fixture
def image_env(monkeypatch):
    def reject_network(*args, **kwargs):
        raise AssertionError("offline image fixture attempted network access")
    monkeypatch.setattr("socket.socket.connect", reject_network)
    monkeypatch.setenv("TTAUTO_IMAGE_PAID_CALLS_AUTHORIZED", "1")
    monkeypatch.setenv("TTAUTO_IMAGE_API_KEY", "test-image-key-not-real")
    for k in ("TTAUTO_LLM_API_KEY", "TTAUTO_IMAGE_BASE_URL", "TTAUTO_IMAGE_MODEL",
              "TTAUTO_VISION_MODEL"):
        monkeypatch.delenv(k, raising=False)
    reset_default_budget()
    yield
    reset_default_budget()


class RecordingGen:
    def __init__(self):
        self.contexts = []

    def generate(self, prompt, *, context):
        self.contexts.append(dict(context))
        from ttauto.media.ai_illustration import GenerationRaw
        return GenerationRaw(ok=False, code="X", reason="stop", prompt_used=prompt)


def test_context_carries_bind_id_and_task_id(media_service):
    gen = RecordingGen()
    svc = IllustrationService(gen)
    svc.ensure_for_topic(media_service, {"title": "网球"}, bind_id="b-1", task_id="t-1")
    svc.ensure_for_topic(media_service, {"title": "网球"}, task_id="t-2")
    svc.ensure_for_topic(media_service, {"title": "网球", "task_id": "t-3"})
    assert gen.contexts[0]["bind_id"] == "b-1" and gen.contexts[0]["task_id"] == "t-1"
    assert gen.contexts[1]["bind_id"] == "" and gen.contexts[1]["task_id"] == "t-2"
    assert gen.contexts[2]["task_id"] == "t-3"


def test_budget_key_falls_back_to_task_id_not_underscore(image_env, media_service):
    budget = ImageCallBudget()
    colors = [(10, 20, 30), (40, 50, 60), (70, 80, 90), (100, 110, 120)]
    session = FakeSession([FakeResp(200, _ok_payload(_png(color=c))) for c in colors])
    svc = IllustrationService(ArkImageGenerator(session=session, budget=budget))
    oks = []
    for i in range(4):
        d = ContentDraft(ARTICLE, title="网球赛", body="正文。\n\n本文由AI生成。")
        out = svc.ensure_for_topic(media_service, {"title": "网球"}, draft=d,
                                   task_id=f"task-{i}")
        oks.append(out.ok)
    # 修复前：拿不到 bind_id 时各篇共用「_」键，只有 2 篇能成功
    assert oks == [True, True, True, True]
    assert "_" not in budget.article_calls
    assert budget.article_calls == {f"task-{i}": 1 for i in range(4)}
    assert len(session.calls) == 4


def test_bind_id_still_preferred_for_budget_key(image_env, media_service):
    budget = ImageCallBudget()
    session = FakeSession([FakeResp(200, _ok_payload())])
    svc = IllustrationService(ArkImageGenerator(session=session, budget=budget))
    svc.ensure_for_topic(media_service, {"title": "网球"}, bind_id="trend-9", task_id="task-9")
    assert budget.article_calls == {"trend-9": 1}


def test_provenance_has_model_prompt_and_time(image_env, media_service):
    session = FakeSession([FakeResp(200, _ok_payload())])
    svc = IllustrationService(ArkImageGenerator(session=session, budget=ImageCallBudget()))
    d = ContentDraft(ARTICLE, title="网球赛", body="正文。\n\n本文由AI生成。")
    out = svc.ensure_for_topic(media_service, {"title": "网球"}, draft=d, task_id="task-p")
    assert out.ok is True, out.reason
    for prov in (out.provenance, d.extra["ai_illustration_provenance"]):
        assert prov["model"] == "doubao-seedream-5-0-flash-260915"
        assert prov["prompt"] and "网球场" in prov["prompt"]
        assert prov["generated_at"]
    assert "test-image-key-not-real" not in repr(d.extra) + repr(out.provenance)


# ---------------- runner 注入配图后端 ----------------
def _runner(app_config, queue, media_service, media_registry):
    from ttauto.scheduler import DailyRunner
    from ttauto.writer.model_client import MockModelClient
    from ttauto.writer.service import ContentGenerationService
    return DailyRunner(app_config, queue,
                       ContentGenerationService(MockModelClient([]), timezone="Asia/Shanghai"),
                       media_service=media_service, media_registry=media_registry,
                       worker_id="d052-runner")


def test_runner_no_illustrator_when_image_backend_not_configured(
        monkeypatch, app_config, queue, media_service, media_registry):
    for k in ("TTAUTO_IMAGE_API_KEY", "TTAUTO_IMAGE_BASE_URL", "TTAUTO_IMAGE_MODEL"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("TTAUTO_LLM_API_KEY", "llm-key-not-real")   # 只有 LLM 密钥不注入
    runner = _runner(app_config, queue, media_service, media_registry)
    assert runner.pipeline.illustrator is None


@pytest.mark.parametrize("var", ["TTAUTO_IMAGE_API_KEY", "TTAUTO_IMAGE_BASE_URL",
                                 "TTAUTO_IMAGE_MODEL"])
def test_runner_injects_illustrator_when_image_backend_configured(
        monkeypatch, app_config, queue, media_service, media_registry, var):
    for k in ("TTAUTO_IMAGE_API_KEY", "TTAUTO_IMAGE_BASE_URL", "TTAUTO_IMAGE_MODEL"):
        monkeypatch.delenv(k, raising=False)
    from ttauto.media.ark_image_generator import DEFAULT_BASE_URL, DEFAULT_MODEL
    monkeypatch.setenv(var, {"TTAUTO_IMAGE_API_KEY": "configured-not-real",
                             "TTAUTO_IMAGE_BASE_URL": DEFAULT_BASE_URL,
                             "TTAUTO_IMAGE_MODEL": DEFAULT_MODEL}[var])
    monkeypatch.delenv("TTAUTO_IMAGE_PAID_CALLS_AUTHORIZED", raising=False)
    assert _runner(app_config, queue, media_service, media_registry).pipeline.illustrator is None
    monkeypatch.setenv("TTAUTO_IMAGE_PAID_CALLS_AUTHORIZED", "1")
    runner = _runner(app_config, queue, media_service, media_registry)
    ill = runner.pipeline.illustrator
    assert isinstance(ill, IllustrationService)
    assert isinstance(ill.generator, ArkImageGenerator)
