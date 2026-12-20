"""AI 文案生成服务测试（阶段 3 · 需求 7.x）。

全部离线：通过 MockModelClient 注入预设响应，验证
    * 三类体裁的结构化产出（article / micro_post / video）；
    * 生成元数据完整（模型 / 时间 / 热点 ID / 状态 / 错误）；
    * 失败显式（超时 / 未配置 / 空响应 / 非法 JSON / 缺字段 / 占位文本）；
    * 提示词内置反编造铁律，且违规表述可被检出。
"""
from __future__ import annotations

import pytest

from ttauto.writer import ARTICLE, MICRO_POST, VIDEO, ContentDraft
from ttauto.writer.model_client import (
    MockModelClient,
    ModelEmptyResponse,
    ModelInvalidResponse,
    ModelNotConfigured,
    ModelTimeout,
)
from ttauto.writer.service import (
    FABRICATION_MARKERS,
    PLACEHOLDER_PATTERNS,
    REQUIRED_KEYS,
    SCHEMAS,
    SYSTEM_PROMPT,
    ContentGenerationService,
    GenerationError,
    build_source_context,
    build_user_prompt,
    contains_placeholder,
    draft_from_payload,
    extract_json_object,
    find_fabrication_markers,
)
from _br_helpers import passing_queue_for


@pytest.fixture
def passing_queue(tmp_path, real_topic):
    """为 real_topic 预置合规 PASS，满足 B-R 的 R 层要求。"""
    q = passing_queue_for(tmp_path, real_topic)
    yield q
    q.close()


# --------------------------------------------------------------- 成功路径
def test_generate_article_success(real_topic, make_mock_client, passing_queue):
    gen = ContentGenerationService(make_mock_client(), timezone="Asia/Shanghai")
    res = gen.generate_article(real_topic, queue=passing_queue)

    assert res.ok is True
    assert res.status == "OK"
    assert res.model_status == "MODEL_OK"
    assert res.draft is not None
    assert res.draft.content_type == ARTICLE
    assert res.draft.title == real_topic["title"]
    assert res.draft.body
    assert res.draft.summary
    assert res.draft.subheadings  # 文章小标题
    assert res.draft.facts        # 可核验事实依据
    assert res.draft.source_url == real_topic["source_url"]


def test_generate_micro_post_success(real_topic, make_mock_client, passing_queue):
    gen = ContentGenerationService(make_mock_client(), timezone="Asia/Shanghai")
    res = gen.generate_micro_post(real_topic, queue=passing_queue)

    assert res.ok is True
    assert res.draft.content_type == MICRO_POST
    assert res.draft.opening            # 开头句
    assert res.draft.title == res.draft.opening
    assert res.draft.body
    assert res.draft.tags


def test_generate_video_script_success(real_topic, make_mock_client, passing_queue):
    gen = ContentGenerationService(make_mock_client(), timezone="Asia/Shanghai")
    res = gen.generate_video_script(real_topic, queue=passing_queue)

    assert res.ok is True
    assert res.draft.content_type == VIDEO
    assert res.draft.title
    assert res.draft.body               # script
    assert res.draft.video_caption      # caption
    assert res.draft.shots              # 镜头建议
    assert res.draft.subtitles
    assert res.draft.material_requirements


def test_dispatch_via_generate_equals_convenience_methods(real_topic, make_mock_client, passing_queue):
    gen = ContentGenerationService(make_mock_client())
    res = gen.generate(real_topic, ARTICLE, queue=passing_queue)
    assert res.draft.content_type == ARTICLE


# --------------------------------------------------------- 元数据完整性
def test_generation_result_records_metadata(real_topic, make_mock_client, passing_queue):
    gen = ContentGenerationService(make_mock_client(), prompt_version="v9")
    res = gen.generate(real_topic, MICRO_POST, queue=passing_queue)

    assert res.model == "mock-model"
    assert res.provider == "openai_compatible"
    assert res.model_source == "mock"
    assert res.prompt_version == "v9"
    assert res.generated_at           # ISO 时间戳
    assert res.trend_id == real_topic["trend_id"]
    assert res.source_url == real_topic["source_url"]
    assert res.latency_ms >= 0
    assert res.usage == {"mock": True}

    d = res.to_dict()
    for key in ("ok", "status", "model_status", "model", "generated_at", "trend_id", "draft"):
        assert key in d
    assert d["draft"]["body"]


def test_prompt_sent_contains_schema_and_facts(real_topic, make_mock_client, passing_queue):
    client = make_mock_client()
    gen = ContentGenerationService(client)
    gen.generate(real_topic, ARTICLE, queue=passing_queue)

    assert client.calls, "模型应被调用一次"
    call = client.calls[0]
    assert call["system"] == SYSTEM_PROMPT
    assert call["json_mode"] == "True"
    assert "已知事实" in call["user"]
    assert real_topic["title"] in call["user"]
    assert "体裁：article" in call["user"]
    assert "JSON" in call["user"]


def test_system_prompt_forbids_fabrication():
    # 铁律必须显式禁止编造具体信息与采访/独家类表述
    assert "编造" in SYSTEM_PROMPT
    assert "采访" in SYSTEM_PROMPT
    assert "独家" in SYSTEM_PROMPT
    # 三类体裁都有 JSON 结构契约
    for ctype in (ARTICLE, MICRO_POST, VIDEO):
        assert ctype in SCHEMAS
        assert REQUIRED_KEYS[ctype]


# ------------------------------------------------------------- 失败显式
def test_unknown_content_type_raises(real_topic, make_mock_client):
    gen = ContentGenerationService(make_mock_client())
    with pytest.raises(GenerationError):
        gen.generate(real_topic, "podcast")


def test_missing_title_rejected_without_calling_model(make_mock_client, tmp_path):
    client = make_mock_client()
    gen = ContentGenerationService(client)
    topic = {"trend_id": "x", "task_id": "t-missing-title"}
    q = passing_queue_for(tmp_path, topic)
    res = gen.generate(topic, MICRO_POST, queue=q)

    assert res.ok is False
    assert res.status == "FAILED"
    assert res.error_type == "MissingTopic"
    assert client.calls == []      # 不得凭空造题、不得调用模型


def test_model_timeout_is_reported(real_topic, passing_queue):
    gen = ContentGenerationService(MockModelClient([ModelTimeout("超时了")]))
    res = gen.generate(real_topic, ARTICLE, queue=passing_queue)

    assert res.ok is False
    assert res.status == "FAILED"
    assert res.error_type == "ModelTimeout"
    assert res.draft is None


def test_model_not_configured_is_blocked(real_topic, passing_queue):
    gen = ContentGenerationService(MockModelClient([ModelNotConfigured("没有密钥")]))
    res = gen.generate(real_topic, ARTICLE, queue=passing_queue)

    assert res.ok is False
    assert res.status == "BLOCKED"
    assert res.error_type == "ModelNotConfigured"


def test_empty_text_marks_status_empty(real_topic, passing_queue):
    gen = ContentGenerationService(MockModelClient(["   "]))
    res = gen.generate(real_topic, ARTICLE, queue=passing_queue)

    assert res.ok is False
    assert res.status == "EMPTY"
    assert res.error_type == "ModelEmptyResponse"


def test_invalid_json_marks_status_invalid(real_topic, passing_queue):
    gen = ContentGenerationService(MockModelClient(["这根本不是 JSON"]))
    res = gen.generate(real_topic, ARTICLE, queue=passing_queue)

    assert res.ok is False
    assert res.status == "INVALID"
    assert res.error_type == "ModelInvalidResponse"


def test_missing_required_field_marks_invalid(real_topic, passing_queue):
    # body 为必填，缺失应判 INVALID 而不是静默通过
    gen = ContentGenerationService(MockModelClient([{"title": "只有标题"}]))
    res = gen.generate(real_topic, ARTICLE, queue=passing_queue)

    assert res.ok is False
    assert res.status == "INVALID"
    assert res.error_type == "ModelInvalidResponse"


def test_placeholder_content_is_rejected(real_topic, make_mock_client, passing_queue):
    payload = {
        "title": "标题",
        "body": "这里是一段 placeholder 占位文本，不能当作正式内容。",
    }
    gen = ContentGenerationService(make_mock_client(article=payload))
    res = gen.generate(real_topic, ARTICLE, queue=passing_queue)

    assert res.ok is False
    assert res.status == "INVALID"
    assert res.error_type == "PlaceholderContent"


# ------------------------------------------------------------ 工具函数
def test_extract_json_object_strips_fence():
    assert extract_json_object('```json\n{"a": 1}\n```') == {"a": 1}
    assert extract_json_object('```\n{"b": 2}\n```') == {"b": 2}


def test_extract_json_object_tolerates_surrounding_text():
    assert extract_json_object('前缀 {"a": 1} 后缀') == {"a": 1}


def test_extract_json_object_empty_raises():
    with pytest.raises(ModelEmptyResponse):
        extract_json_object("   ")


def test_extract_json_object_invalid_raises():
    with pytest.raises(ModelInvalidResponse):
        extract_json_object("no json here")
    with pytest.raises(ModelInvalidResponse):
        extract_json_object("[1, 2, 3]")   # 顶层不是对象


def test_build_source_context_excludes_hot_value_d046(real_topic):
    """D-046（反转，原名 ``test_build_source_context_includes_hot_value``）：
    A 段只保留可引用事实，榜单热度值不再写进 A 段（改在 B 段定性描述、不写数字）。"""
    text = build_source_context(real_topic)
    assert real_topic["title"] in text
    # D-046：旧断言为 ``str(hot_value) in text``
    assert str(real_topic["hot_value"]) not in text
    assert "热度" not in text
    assert real_topic["source_url"] in text


def test_build_user_prompt_has_schema(real_topic):
    prompt = build_user_prompt(real_topic, VIDEO)
    assert "体裁：video" in prompt
    assert "已知事实" in prompt
    assert SCHEMAS[VIDEO].strip().splitlines()[0] in prompt


def test_prompts_forbid_rounding_known_numbers(real_topic):
    """回归：模型会把 hot_value 四舍五入成「1300万」，被事实校验判为编造。

    护栏不能放松（不能接受取整后的数字），所以必须由提示词约束模型原样照抄。
    这条测试锁住「提示词里真的有这条禁令」，避免以后改提示词时又漏掉。
    """
    prompt = build_user_prompt(real_topic, ARTICLE)
    assert "原样照抄" in prompt
    assert "1300万" in prompt          # 反面示例写在提示词里
    assert "禁止换算" in prompt or "不得换算" in prompt

    assert "原样照抄" in SYSTEM_PROMPT
    assert "1300万" in SYSTEM_PROMPT


def test_contains_placeholder_detects_markers():
    assert contains_placeholder("这里有 placeholder 字样") == "placeholder"
    assert contains_placeholder("待 AI 生成") is not None
    assert contains_placeholder("完全正常的正文内容") is None
    assert PLACEHOLDER_PATTERNS


def test_find_fabrication_markers():
    text = "记者了解到，该选手状态良好。" + "笔者亲历" + "现场"
    found = find_fabrication_markers(text)
    assert "记者了解到" in found
    assert "笔者亲历" in found
    assert find_fabrication_markers("正常的事实陈述") == []
    assert FABRICATION_MARKERS


def test_draft_from_payload_requires_keys(real_topic):
    with pytest.raises(ModelInvalidResponse):
        draft_from_payload(ARTICLE, {"title": "只有标题"}, topic=real_topic, model_label="llm:x")
    with pytest.raises(ModelInvalidResponse):
        draft_from_payload(VIDEO, {"title": "无脚本"}, topic=real_topic, model_label="llm:x")


def test_draft_from_payload_video_maps_fields(real_topic, video_payload):
    draft = draft_from_payload(VIDEO, video_payload, topic=real_topic, model_label="llm:x")
    assert isinstance(draft, ContentDraft)
    assert draft.body == video_payload["script"]
    assert draft.video_caption == video_payload["caption"]
    assert draft.material_requirements == video_payload["material_requirements"]
