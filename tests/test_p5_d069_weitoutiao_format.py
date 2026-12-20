"""D-069（负责人 12-04 23:15）：article 体裁的 weitoutiao 输出格式。

全部离线：MockModelClient / 桩视觉，不触网、不调真实模型、不生图。
覆盖：格式分支、长度/段落/首句、每道闸门在 weitoutiao 下仍至少有一个拦截用例、article 默认行为不变。
"""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from content_quality import ReleaseGate, ReviewConfig, review_content
from content_quality.config import GENRE_LIMITS
from content_quality.models import DECISION_PASS, DECISION_REJECT, compute_content_hash
import content_quality.structure_checker as sc
import content_quality.title_checker as tc
import content_quality.media_checker as mc
from ttauto.writer import ARTICLE, FORMAT_WEITOUTIAO, OUTPUT_FORMATS, ContentDraft
from ttauto.writer import service as svc

from test_content_quality import FakeAsset, _codes, fresh_topic, make_ctx

LABEL = "本文由AI生成。"
LEAD = "王曼昱在本场比赛中牢牢掌握比赛节奏，最终取得胜利。"
P1 = (LEAD + "她的进攻端效率很高，相持阶段没有给对手太多机会。整场比赛的主动权一直掌握在她自己手里，"
      "几次关键球都处理得很果断。面对对手的变化，她能够及时调整站位和线路，节奏始终没有被打乱。")
P2 = ("从技术统计看，她前三板的质量明显占优，接发球环节的稳定性也保持得不错。整体失误控制得比较好，"
      "相持中的连续进攻也很有威胁。教练组赛前的针对性准备在场上得到了体现，战术执行相当到位。")
P3 = ("这场胜利让她的晋级形势更加明朗，接下来还将面对更强的对手。后续比赛的表现值得继续关注，"
      "队伍整体的状态也在逐步提升，年轻选手的成长同样让人期待。接下来的赛程安排紧凑，体能分配会是新的考验。")
WTT_BODY = "\n\n".join([P1, P2, P3, LABEL])


def wtt_draft(body: str = WTT_BODY, title: str = None, **over) -> ContentDraft:
    d = dict(content_type=ARTICLE, title=sc.weitoutiao_lead(body) if title is None else title,
             body=body, tags=["国乒"], generated_by="llm:test",
             extra={"output_format": FORMAT_WEITOUTIAO})
    d.update(over)
    return ContentDraft(**d)


def _all_codes(out):
    return {c for r in out.checks.values() for c in _codes(r)}


# ================================================================ 格式与配置
def test_formats_and_default():
    assert OUTPUT_FORMATS == ("article", "weitoutiao")
    assert 300 <= len(WTT_BODY) <= 800


def test_config_default_article_and_invalid_rejected(make_config, load_cfg):
    from ttauto.config.loader import ConfigError
    cfg = load_cfg(make_config())
    assert cfg.pipeline.output_format == "article"
    text = make_config().read_text(encoding="utf-8")
    p = make_config(raw_text=text + "\npipeline:\n  output_format: weitoutiao\n", file_name="c2.yaml")
    assert load_cfg(p).pipeline.output_format == "weitoutiao"
    bad = make_config(raw_text=text + "\npipeline:\n  output_format: tweet\n", file_name="c3.yaml")
    with pytest.raises(ConfigError):
        load_cfg(bad)


def test_production_config_yaml_has_no_output_format():
    root = Path(__file__).resolve().parents[1]
    assert "output_format" not in (root / "config.yaml").read_text(encoding="utf-8")


def test_article_prompt_unchanged_by_default():
    topic = fresh_topic()
    assert svc.build_user_prompt(topic, ARTICLE) == svc.build_user_prompt(topic, ARTICLE, output_format="article")
    assert svc.ARTICLE_SCHEMA in svc.build_user_prompt(topic, ARTICLE)
    assert "weitoutiao" not in svc.build_user_prompt(topic, ARTICLE)


def test_weitoutiao_prompt_branch():
    p = svc.build_user_prompt(fresh_topic(), ARTICLE, output_format="weitoutiao")
    assert svc.WEITOUTIAO_SCHEMA in p and svc.ARTICLE_SCHEMA not in p
    assert '"title"' not in svc.WEITOUTIAO_SCHEMA
    for k in ("300-800", "2-4", "事实导语", "不夸张"):
        assert k in p
    # 三段材料与 SYSTEM 铁律不变
    assert svc.UNTRUSTED_BEGIN in p or "【A. 已知事实】" in p


def _client(payload, seen):
    from ttauto.writer.model_client import MockModelClient

    def router(system, user):
        seen.append((system, user))
        return payload
    return MockModelClient([router] * 4)


def test_generate_weitoutiao_draft_title_is_lead_and_label_appended(monkeypatch):
    monkeypatch.setattr(svc, "_review_gate", lambda *a, **k: None)
    monkeypatch.setattr(svc, "evidence_gate", lambda *a, **k: {"blocked": False, "codes": [], "reasons": []})
    body = "\n\n".join([P1, P2, P3])
    seen = []
    g = svc.ContentGenerationService(_client(json.dumps({"body": body, "title": "震惊！模型自带标题"}), seen))
    res = g.generate(fresh_topic(), ARTICLE, output_format="weitoutiao")
    assert res.ok, res.error
    d = res.draft
    assert d.content_type == ARTICLE and d.extra["output_format"] == "weitoutiao"
    assert d.title == LEAD                      # 模型给的 title 不用，标题=首句
    assert d.subheadings == [] and d.summary == ""
    assert d.body.endswith("\n\n" + LABEL)
    assert seen[0][0] == svc.SYSTEM_PROMPT       # 铁律不变
    assert "体裁：article" in seen[0][1] and svc.WEITOUTIAO_SCHEMA in seen[0][1]


def test_generate_rejects_format_on_non_article_and_unknown():
    g = svc.ContentGenerationService(_client("{}", []))
    with pytest.raises(svc.GenerationError):
        g.generate(fresh_topic(), "micro_post", output_format="weitoutiao")
    with pytest.raises(svc.GenerationError):
        g.generate(fresh_topic(), ARTICLE, output_format="tweet")


def test_weitoutiao_missing_body_invalid():
    with pytest.raises(svc.ModelInvalidResponse):
        svc.draft_from_payload(ARTICLE, {"title": "x"}, topic={}, model_label="m", output_format="weitoutiao")


# ================================================================ 长度/结构（只收紧）
def test_limits_weitoutiao_tighter_body_and_not_looser_min():
    w, a = GENRE_LIMITS["weitoutiao"], GENRE_LIMITS["article"]
    assert (w.body_min, w.body_max, w.paragraph_min) == (300, 800, 2)
    assert w.body_min >= a.body_min and w.body_max <= a.body_max and w.title_min >= a.title_min
    assert (a.title_min, a.title_max, a.body_min, a.body_max) == (8, 30, 300, 4000)


def test_valid_weitoutiao_structure_and_title_pass():
    ctx = make_ctx(wtt_draft())
    s = sc.check(ctx)
    assert s.status == "PASS", [f.code for f in s.findings]
    assert s.data["output_format"] == "weitoutiao" and s.data["content_paragraph_count"] == 3
    t = tc.check(ctx)
    assert not ({f.code for f in t.findings} & {"TITLE_TOO_LONG", "TITLE_TOO_SHORT"})


@pytest.mark.parametrize(argnames="body,code", ids=["too_long", "one_para", "five_para", "question_lead", "too_short"], argvalues=[
    ("\n\n".join([P1, P2 + "".join(f"补充说明第{i}项细节在这里展开叙述。" for i in range(40)), P3, LABEL]),
     "STRUCT_WTT_BODY_TOO_LONG"),
    ("\n\n".join([P1 + P2 + P3, LABEL]), "STRUCT_WTT_PARAGRAPH_COUNT"),
    ("\n\n".join([P1[:40] + "。", P1[40:], P2, P3, "另起一段简短补充。", LABEL]), "STRUCT_WTT_PARAGRAPH_COUNT"),
    ("\n\n".join(["王曼昱为何能赢下这场比赛？" + P1, P2, P3, LABEL]), "STRUCT_WTT_LEAD_NOT_DECLARATIVE"),
    ("\n\n".join([P1[:60], P3, LABEL]), "STRUCT_BODY_TOO_SHORT"),
])
def test_weitoutiao_structure_blocks(body, code):
    s = sc.check(make_ctx(wtt_draft(body)))
    assert s.status == "FAIL" and code in {f.code for f in s.findings}


def test_lead_mismatch_after_body_change_blocks():
    s = sc.check(make_ctx(wtt_draft(WTT_BODY, title="被改过的旧导语句子。")))
    assert "STRUCT_WTT_LEAD_MISMATCH" in {f.code for f in s.findings}


def test_article_default_structure_unchanged():
    d = ContentDraft(ARTICLE, "王曼昱横扫佐藤瞳夺冠", "\n\n".join([P1 + P2 + P3, LABEL]), "摘要",
                     subheadings=[{"heading": "a", "points": []}])
    s = sc.check(make_ctx(d))
    assert not any(f.code.startswith("STRUCT_WTT") for f in s.findings)
    assert "output_format" not in s.data
    assert make_ctx(d).limits_key == "article"


# ================================================================ 每道闸门在 weitoutiao 下仍拦
def test_c2_fact_checker_blocks_unverified_number():
    body = WTT_BODY.replace(P3, P3 + "本场共有 123456 名观众到场。")
    out = review_content(make_ctx(wtt_draft(body)))
    assert "FACT_NUMBER_UNVERIFIED" in _all_codes(out)
    assert out.releases is False


def test_c2_fake_quote_blocks():
    body = WTT_BODY.replace(P3, P3 + "“我一定会拿到冠军”，她在赛后这样说。")
    out = review_content(make_ctx(wtt_draft(body)))
    assert "FACT_FAKE_QUOTE" in _all_codes(out) and out.releases is False


def test_c3_validator_blocks_unverified_specific():
    from ttauto.validator import validate_generated_content
    body = WTT_BODY.replace(P3, P3 + "本场共有 123456 名观众到场。")
    gen = {"ok": True, "status": "OK", "is_ai": True, "model": "m", "generated_at": "2026-12-04T10:00:00+08:00",
           "prompt_version": "v2"}
    res = validate_generated_content(wtt_draft(body), fresh_topic(), gen)
    assert "UNVERIFIED_SPECIFIC_CLAIM" in {i.code for i in res.errors}


def test_review_title_checks_lead_clickbait_rejected():
    body = WTT_BODY.replace(LEAD, "震惊，王曼昱史上最强夺冠。", 1)
    d = wtt_draft(body)
    assert d.title == "震惊，王曼昱史上最强夺冠。"
    out = review_content(make_ctx(d))
    assert _all_codes(out) & {"TITLE_EXAGGERATED", "TITLE_CLICKBAIT"}
    assert out.decision.decision == DECISION_REJECT


def test_release_gate_hash_binding_under_weitoutiao(tmp_path):
    from content_quality import AuditRecorder, ReviewOrchestrator
    rec = AuditRecorder(tmp_path / "review", timezone="Asia/Shanghai")
    ctx = make_ctx(wtt_draft())
    out = ReviewOrchestrator(config=ReviewConfig(), recorder=rec, timezone="Asia/Shanghai").review(ctx)
    gate = ReleaseGate(rec)
    changed = wtt_draft(WTT_BODY.replace(P3, P3 + "后来内容被改了。"))
    bad = gate.check(content_id=ctx.content_id, content_sha256=compute_content_hash(changed), task_status="READY")
    assert bad.ok is False


# ================================================================ 导出目录
def _img(tmp_path):
    from PIL import Image
    p = tmp_path / "src.png"
    Image.new("RGB", (64, 64), (1, 2, 3)).save(p, format="PNG")
    return p


def test_export_weitoutiao_layout(tmp_path):
    from ttauto.publisher.bundle import export_bundle
    m = export_bundle(tmp_path / "out", "2026-12-04", 3, task_id="t1", content=wtt_draft().to_dict(),
                      gate={"ok": True, "content_sha256": "abc", "review_version": 2},
                      image_path=_img(tmp_path), asset_id="a1", source="cctv_sports",
                      source_url="https://sports.cctv.com/x.shtml", status="READY")
    dest = tmp_path / "out" / "2026-12-04" / "03"
    assert sorted(p.name for p in dest.iterdir()) == ["body.txt", "cover.png", "manifest.json"]
    man = json.loads((dest / "manifest.json").read_text(encoding="utf-8"))
    assert man["format"] == "weitoutiao" and man["char_count"] == len(WTT_BODY)
    assert man["sources"][0]["source_url"] == "https://sports.cctv.com/x.shtml"
    assert man["image"]["asset_id"] == "a1" and "title" not in man and man["lead"] == LEAD
    assert (dest / "body.txt").read_text(encoding="utf-8").rstrip().endswith(LABEL)
    assert m["dir"] == str(dest)


def test_export_article_keeps_title_txt(tmp_path):
    from ttauto.publisher.bundle import export_bundle
    d = ContentDraft(ARTICLE, "王曼昱横扫佐藤瞳夺冠", WTT_BODY, "")
    export_bundle(tmp_path / "out", "2026-12-04", 1, task_id="t1", content=d.to_dict(),
                  gate={"ok": True}, image_path=_img(tmp_path))
    dest = tmp_path / "out" / "2026-12-04" / "01"
    assert (dest / "title.txt").read_text(encoding="utf-8") == "王曼昱横扫佐藤瞳夺冠\n"
    assert json.loads((dest / "manifest.json").read_text(encoding="utf-8"))["format"] == "article"


@pytest.mark.parametrize("over,msg", [
    ({"gate": None}, "闸门"), ({"gate": {"ok": False}}, "闸门"),
    ({"content": {"body": "无标识正文", "extra": {"output_format": "weitoutiao"}}}, "收尾"),
    ({"content": {"body": "短。\n\n" + LABEL, "extra": {"output_format": "weitoutiao"}}}, "300"),
    ({"image_path": None}, "配图"),
])
def test_export_refuses_fail_closed(tmp_path, over, msg):
    from ttauto.publisher.bundle import BundleRefused, export_bundle
    kw = dict(task_id="t1", content=wtt_draft().to_dict(), gate={"ok": True}, image_path=_img(tmp_path))
    kw.update(over)
    with pytest.raises(BundleRefused) as ei:
        export_bundle(tmp_path / "out", "2026-12-04", 1, **kw)
    assert msg in str(ei.value)
    assert not (tmp_path / "out").exists()


def test_pipeline_passes_format_only_when_configured(pipeline_env, seed, monkeypatch):
    env = pipeline_env
    calls = []
    real = env["generator"].generate

    def spy(*a, **k):
        calls.append(dict(k))
        return real(*a, **k)
    monkeypatch.setattr(env["generator"], "generate", spy)
    t1 = seed(env["queue"], title="热点甲", trend_id="tA")
    env["pipeline"].run_for_task(t1.task_id, ARTICLE)
    assert calls and "output_format" not in calls[0]          # 默认：调用签名不变
    env["config"].pipeline.output_format = "weitoutiao"
    t2 = seed(env["queue"], title="完全不同的另一件事", trend_id="tB")
    env["pipeline"].run_for_task(t2.task_id, ARTICLE)
    assert calls[-1].get("output_format") == "weitoutiao"
    t3 = seed(env["queue"], title="第三件事情", trend_id="tC")
    env["pipeline"].run_for_task(t3.task_id, "micro_post")
    assert "output_format" not in calls[-1]                    # 非 article 不受影响
