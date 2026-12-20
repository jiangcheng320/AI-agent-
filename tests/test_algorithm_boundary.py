"""算法备案边界：不对外提供、不做推荐；发布须可核验 AI 标识与平台「引用 AI」。"""
from pathlib import Path

from content_quality.algorithm_boundary import (
    ALG_AI_LABEL_MISSING,
    ALG_EXTERNAL_SERVICE_FORBIDDEN,
    ALG_PLATFORM_CITE_AI_MISSING,
    ALG_RECOMMENDATION_FORBIDDEN,
    EXTERNAL_GENERATION_ALLOWED,
    RECOMMENDATION_DISTRIBUTION_ALLOWED,
    assert_boundary_intact,
    check_publish_ai_marking,
    refuse_external_generation,
    refuse_recommendation,
)


def test_boundaries_are_hard_closed():
    assert EXTERNAL_GENERATION_ALLOWED is False
    assert RECOMMENDATION_DISTRIBUTION_ALLOWED is False
    v = assert_boundary_intact()
    assert v.ok is True


def test_refuse_external_generation_always():
    v = refuse_external_generation(intent="open /v1/generate for third parties")
    assert v.ok is False
    assert ALG_EXTERNAL_SERVICE_FORBIDDEN in v.codes


def test_refuse_recommendation_always():
    v = refuse_recommendation(intent="personalized feed")
    assert v.ok is False
    assert ALG_RECOMMENDATION_FORBIDDEN in v.codes


def test_publish_requires_explicit_label_not_self_report():
    # 只有自报、正文无标识 → 失败关闭
    v = check_publish_ai_marking(
        {"title": "标题", "body": "没有标识的正文", "extra": {"ai_label_applied": True}},
        trusted_record={"platform_cite_ai": True},
    )
    assert v.ok is False
    assert ALG_AI_LABEL_MISSING in v.codes


def test_publish_illustration_credit_alone_not_label_d051():
    """D-051 第 1b 项（反转，原名 ``test_publish_requires_verifiable_label_and_platform_cite``）：
    显式标识只认正文末段单独成段、逐字的「本文由AI生成。」；只有「配图由AI生成」不再算。"""
    v = check_publish_ai_marking(
        {"title": "周末家常菜", "body": "介绍一道菜。\n\n配图由AI生成"},
        trusted_record={"platform_cite_ai": True},
    )
    # D-051：旧断言为 ``v.ok is True`` 与 ``v.details["explicit_label_hit"]`` 为真
    assert v.ok is False
    assert ALG_AI_LABEL_MISSING in v.codes
    assert not v.details["explicit_label_hit"]
    # 正对照：标准末段
    v2 = check_publish_ai_marking(
        {"title": "周末家常菜", "body": "介绍一道菜。\n\n本文由AI生成。"},
        trusted_record={"platform_cite_ai": True},
    )
    assert v2.ok is True
    assert v2.details["explicit_label_hit"] == "本文由AI生成。"


def test_platform_cite_ai_not_trusted_from_caller_payload_alone():
    """不把调用方自报当成已勾选：本函数只看传入的 trusted_record。"""
    v = check_publish_ai_marking(
        {"title": "周末家常菜", "body": "本文由AI生成"},
        trusted_record=None,
    )
    assert v.ok is False
    assert ALG_PLATFORM_CITE_AI_MISSING in v.codes


def test_no_new_external_generation_entrypoint_in_tree(tmp_path):
    """扫描隔离副本源码：不得新增对外生成服务入口（Flask/FastAPI 路由等）。

    本测试在仓库根运行；只作收紧，不放宽。
    """
    root = Path(__file__).resolve().parents[1]
    banned = ("FastAPI(", "Flask(", "@app.route", "add_api_route")
    # 生成式对外服务的可疑组合
    hits = []
    for p in root.rglob("*.py"):
        rel = str(p.relative_to(root)).replace("\\", "/")
        if any(part in rel for part in ("/tests/", "reports/", "__pycache__", "/.venv/")):
            continue
        # 本边界模块允许提到这些词
        if rel.endswith("algorithm_boundary.py"):
            continue
        text = p.read_text(encoding="utf-8", errors="replace")
        if any(b in text for b in banned) and any(
            k in text for k in ("generate", "文生图", "image_generation", "/v1/")
        ):
            hits.append(rel)
    assert hits == [], f"发现疑似对外生成服务入口：{hits}"
