"""D-068（负责人 12-04 18:03）：1) 同事件去重（选题/入队阶段、确定性、失败关闭）；2) 配图场景文字改进。

全部离线：不触网、不调模型、不生图、不调视觉。样本标题取自运维 12-04 日跑 summary.json（只读）。
"""
from __future__ import annotations

import itertools
import json
from types import SimpleNamespace as NS

import pytest

from ttauto.queue import event_dedup as ed
from ttauto.queue import topic_review
from ttauto.queue.topic_review import TopicReviewBlocked

# ---- 12-04 日跑 12 个候选（按尝试顺序）；二元组 = (task_id 前缀, 采集标题, 已生成稿件标题)
SAMPLE_12 = [
    ("c05dd951", "草根篮球赛，何以“燃”遍一座城", ""),
    ("21072bcf", "国际乒联混团世界杯 国乒8-2新加坡豪取八连胜", "混团世界杯国乒8-2胜新加坡 豪取八连胜"),
    ("5aa07960", "上海马拉松迎30周年 赛事终点首次调整", ""),
    ("a9179fce", "全国“城超”年度门票总收入超1亿元", ""),
    ("82777df7", "李方慧：伤病不是阻碍，是磨炼心态的过程", ""),
    ("a4bf1b22", "全国15支高校女排齐聚哈尔滨 角逐全国24强赛晋级资格", ""),
    ("ce3d9e33", "NBA-字母哥两双阿德巴约高效 热火击败奇才", ""),
    ("a777e6fe", "NBA-克林根两双亨德森26分 开拓者战胜爵士", ""),
    ("8c7d52c2", "短池游泳世锦赛：张展硕破世界纪录 唐钱婷卫冕", ""),
    ("9f79042a", "斯诺克英锦赛：吴宜泽、张安达晋级八强 丁俊晖、赵心童止步", ""),
    ("e602a3ab", "北京短池世锦赛：中国选手唐钱婷、张展硕摘金", ""),
    ("4995bace", "成都混团世界杯：中国队拿下八连胜 王楚钦称尚未到真正硬仗", "混团世界杯八连胜，国乒稳步前行"),
]


def _ns(tid, title, gen="", status="SELECTED"):
    payload = {"news": {"title": title}}
    if gen:
        payload["content"] = {"title": gen}
    return NS(task_id=tid, title=title, status=status, payload=payload, source_url="https://same.example/list")


def test_sample12_sequential_selection_drops_exactly_the_two_same_event_repeats():
    kept, skipped = [], {}
    for tid, title, gen in SAMPLE_12:
        cand = _ns(tid, title, gen, status="COLLECTED")
        hit = ed.find_duplicate(cand, [("today", p) for p in kept])
        if hit:
            skipped[tid] = hit["task_id"]
        else:
            kept.append(cand)
    assert skipped == {"e602a3ab": "8c7d52c2", "4995bace": "21072bcf"}
    assert len(kept) == 10


def test_sample12_pairwise_only_two_pairs_duplicate():
    dup = set()
    for a, b in itertools.combinations(SAMPLE_12, 2):
        if ed.find_duplicate(_ns(a[0], a[1], a[2]), [("today", _ns(b[0], b[1], b[2]))]):
            dup.add((a[0], b[0]))
    assert dup == {("21072bcf", "4995bace"), ("8c7d52c2", "e602a3ab")}


def test_same_series_different_match_vetoed_by_ordinal_or_score():
    a = "国际乒联混团世界杯 国乒8-2新加坡豪取八连胜"
    assert ed.compare(a, "国际乒联混合团体世界杯 中国队九连胜晋级四强")["duplicate"] is False
    assert ed.compare(a, "国际乒联混合团体世界杯 中国队九连胜晋级四强")["score_veto"] is True
    assert ed.compare("国际乒联混合团体世界杯 中国队九连胜晋级四强",
                      "九连胜！国乒混合团体世界杯小组赛战胜瑞典队")["duplicate"] is True


def test_short_generic_titles_and_same_source_url_do_not_kill():
    # 头条热榜等来源的 source_url 是同一个榜单页：链接不参与判定
    a, b = _ns("a1", "文章标题甲"), _ns("b1", "文章标题乙")
    assert ed.find_duplicate(a, [("today", b)]) is None
    assert ed.compare("NBA-字母哥两双阿德巴约高效 热火击败奇才",
                      "NBA-克林根两双亨德森26分 开拓者战胜爵士")["duplicate"] is False


def test_thresholds_are_hard_coded_constants():
    assert ed.OVERLAP_THRESHOLD == 0.30 and ed.MIN_SHARED == 5
    assert ed.RULE_VERSION.startswith("d068-")


# ---------------------------------------------------------------- 真实队列
T_A = "国际乒联混团世界杯 国乒8-2新加坡豪取八连胜"
T_B = "成都混团世界杯：中国队拿下八连胜 王楚钦称尚未到真正硬仗"
T_X = "上海马拉松迎30周年 赛事终点首次调整"


def _mk(queue, title, status="COLLECTED", key=None):
    t, _ = queue.create_task(task_type="hotspot", dedup_key=key or ("k-" + title), title=title,
                             source="chinanews", source_url="https://same.example/list",
                             payload={"news": {"title": title}}, status=status)
    return t


def _set(queue, task_id, **cols):
    sets = ", ".join(f"{k} = ?" for k in cols)
    queue.conn.execute(f"UPDATE tasks SET {sets} WHERE task_id = ?", (*cols.values(), task_id))
    queue.conn.commit()


def _block(queue, cand):
    with pytest.raises(TopicReviewBlocked) as ei:
        topic_review._assert_not_duplicate_event(queue, cand, {"status": "PASS"})
    return ei.value


def test_today_ready_peer_blocks_and_records_reason(queue):
    peer = _mk(queue, T_A, "READY")
    cand = _mk(queue, T_B)
    exc = _block(queue, cand)
    assert exc.record["finding_codes"] == [ed.CODE_DUPLICATE]
    assert exc.record["event_dedup"]["task_id"] == peer.task_id
    assert exc.record["event_dedup"]["set"] == "today"
    assert peer.task_id[:8] in exc.reason and ed.CODE_DUPLICATE in exc.reason
    assert queue.get_task(cand.task_id).status == "COLLECTED"     # 只跳过，不改状态


def test_unrelated_today_peer_passes(queue):
    _mk(queue, T_A, "READY")
    topic_review._assert_not_duplicate_event(queue, _mk(queue, T_X), {"status": "PASS"})


@pytest.mark.parametrize("status", ["FAILED", "BLOCKED", "REJECTED", "FAIL_CLOSED", "COLLECTED"])
def test_inactive_peers_do_not_block(queue, status):
    _mk(queue, T_A, status)
    topic_review._assert_not_duplicate_event(queue, _mk(queue, T_B), {"status": "PASS"})


def test_cross_day_published_blocks_but_cross_day_unpublished_does_not(queue):
    old = _mk(queue, T_A, "READY")
    _set(queue, old.task_id, updated_at="2026-11-30T10:00:00+08:00", created_at="2026-11-30T09:00:00+08:00")
    cand = _mk(queue, T_B)
    topic_review._assert_not_duplicate_event(queue, cand, {"status": "PASS"})   # 旧 READY 不算
    _set(queue, old.task_id, status="PUBLISHED")
    exc = _block(queue, cand)
    assert exc.record["event_dedup"]["set"] == "published"


def test_publish_ledger_done_counts_as_published(queue):
    old = _mk(queue, T_A, "QUALITY_PASSED")
    _set(queue, old.task_id, updated_at="2026-11-30T10:00:00+08:00")
    queue.conn.execute("CREATE TABLE publish_ledger (entry_id TEXT, task_id TEXT, day TEXT, content_type TEXT,"
                       " status TEXT, created_at TEXT, updated_at TEXT, note TEXT)")
    queue.conn.execute("INSERT INTO publish_ledger VALUES ('e1', ?, '2026-11-30', 'article', 'DONE', '', '', '')",
                       (old.task_id,))
    queue.conn.commit()
    assert _block(queue, _mk(queue, T_B)).record["event_dedup"]["set"] == "published"


def test_missing_publish_ledger_table_is_empty_not_error(queue):
    assert queue.conn.execute("SELECT name FROM sqlite_master WHERE name='publish_ledger'").fetchone() is None
    topic_review._assert_not_duplicate_event(queue, _mk(queue, T_X), {"status": "PASS"})


def test_unreadable_peer_set_fails_closed():
    class BadConn:
        def execute(self, *a, **k):
            raise RuntimeError("disk I/O error")
    q = NS(conn=BadConn(), timezone="Asia/Shanghai")
    exc = _block(q, _ns("c1", T_B, status="COLLECTED"))
    assert exc.record["finding_codes"] == [ed.CODE_UNAVAILABLE]


def test_ledger_read_error_other_than_missing_table_fails_closed(queue):
    queue.conn.execute("CREATE TABLE publish_ledger (entry_id TEXT)")   # 缺列 → 读取异常
    queue.conn.commit()
    assert _block(queue, _mk(queue, T_X)).record["finding_codes"] == [ed.CODE_UNAVAILABLE]


def test_corrupt_payload_in_peer_set_fails_closed_but_irrelevant_row_ignored(queue):
    junk = _mk(queue, "无关旧任务", "COLLECTED")
    _set(queue, junk.task_id, payload_json="{not json")
    topic_review._assert_not_duplicate_event(queue, _mk(queue, T_X), {"status": "PASS"})
    _set(queue, junk.task_id, status="READY")
    assert _block(queue, _mk(queue, T_B)).record["finding_codes"] == [ed.CODE_UNAVAILABLE]


def test_selected_candidate_ignores_selected_peers_collected_candidate_does_not(queue):
    peer = _mk(queue, T_A)
    _set(queue, peer.task_id, status="SELECTED")
    cand = _mk(queue, T_B)
    _block(queue, cand)                                   # COLLECTED 候选：已入选的同侪计入
    _set(queue, cand.task_id, status="SELECTED")
    topic_review._assert_not_duplicate_event(queue, queue.get_task(cand.task_id), {"status": "PASS"})


def test_ensure_pass_runs_dedup_only_before_enqueue(queue, monkeypatch):
    monkeypatch.setattr(topic_review, "ensure", lambda *a, **k: {})
    monkeypatch.setattr(topic_review, "require_pass", lambda *a, **k: {"status": "PASS"})
    _mk(queue, T_A, "READY")
    cand = _mk(queue, T_B)
    with pytest.raises(TopicReviewBlocked):
        topic_review.ensure_pass(queue, cand)
    _set(queue, cand.task_id, status="CONTENT_GENERATED")
    assert topic_review.ensure_pass(queue, queue.get_task(cand.task_id)) == {"status": "PASS"}


def test_pipeline_skips_duplicate_before_generation(pipeline_env, seed, monkeypatch):
    env = pipeline_env
    q = env["queue"]
    peer = seed(q, title=T_A, trend_id="tA")
    _set(q, peer.task_id, status="READY")
    cand = seed(q, title=T_B, trend_id="tB")
    calls = []
    monkeypatch.setattr(env["generator"], "generate", lambda *a, **k: calls.append(1) or (_ for _ in ()).throw(AssertionError("不应生成")))
    out = env["pipeline"].run_for_task(cand.task_id, "article")
    assert out.stage == "topic_review"
    assert ed.CODE_DUPLICATE in out.error_codes
    assert peer.task_id[:8] in out.reason
    assert calls == []
    assert q.get_task(cand.task_id).status == "COLLECTED"


# ---------------------------------------------------------------- 配图场景文字
from ttauto.media import ai_illustration as ai  # noqa: E402

OLD_SCENES = ("一只篮球与空置的篮架，简洁几何地板纹理", "一条空旷的环形跑道与起跑线，简洁几何背景",
              "一方空旷的泳池与泳道分隔线，平静水面", "抽象的运动器材图标与几何场地线条组成的构图")
HEADER = "为新闻评述文章绘制一幅平面信息示意图。"
SNOW = "一条空旷的雪山雪道与远山，现场没有任何人物"


def _scene(key):
    return {k: s for k, _t, s in ai._CATEGORY_SCENES["sports"]}[key]


def test_prompt_version_bumped_and_old_abstract_scenes_gone():
    assert ai.PROMPT_RULE_VERSION.startswith("d068-")
    src = open(ai.__file__, encoding="utf-8").read()
    for old in OLD_SCENES:
        assert old not in src


@pytest.mark.parametrize("key,must", [("basketball", "篮筐"), ("running", "马拉松"), ("swimming", "泳道")])
def test_new_scenes_name_recognisable_competition_elements(key, must):
    s = _scene(key)
    assert must in s and "没有人物" in s
    for bad in ("运动员", "明星", "球星", "logo", "商标", "招牌字", "标语", "文字", "新闻现场", "照片", "抽象", "空旷", "空置"):
        assert bad not in s


def test_generic_sports_scene_is_concrete_and_peopleless():
    s = ai._CATEGORY_GENERIC_SCENE["sports"]
    assert "奖牌" in s and "没有人物" in s and "抽象" not in s


def test_snow_header_and_exclusion_unchanged():
    assert _scene("snow") == SNOW
    sel = ai.select_prompt({"title": "滑雪公开赛开幕"}, title="滑雪公开赛开幕")
    assert sel.prompt == f"{HEADER}画面：{SNOW}。\n" + ai._PROMPT_EXCLUSION


@pytest.mark.parametrize("title,key", [
    ("上海马拉松迎30周年 赛事终点首次调整", "running"),               # 5aa07960
    ("NBA-克林根两双亨德森26分 开拓者战胜爵士", "basketball"),         # a777e6fe
    ("短池游泳世锦赛：张展硕破世界纪录 唐钱婷卫冕", "generic"),        # 8c7d52c2
    ("北京短池世锦赛：中国选手唐钱婷、张展硕摘金", "generic"),          # e602a3ab
])
def test_off_topic_samples_now_get_new_scene_text(title, key):
    sel = ai.select_prompt({"title": title}, title=title)
    assert sel.ok and sel.category == "sports" and sel.scene_key == key
    scene = ai._CATEGORY_GENERIC_SCENE["sports"] if key == "generic" else _scene(key)
    assert sel.prompt == f"{HEADER}画面：{scene}。\n" + ai._PROMPT_EXCLUSION
    for old in OLD_SCENES:
        assert old not in sel.prompt
    assert title not in sel.prompt


@pytest.mark.parametrize("title,cat", [("央行宣布下调存款准备金率", "economy"), ("新冠疫苗接种新规发布", "health")])
def test_restricted_categories_still_fail_closed(title, cat):
    sel = ai.select_prompt({"title": title}, title=title)
    assert sel.ok is False and sel.code == ai.AI_ILLUST_CATEGORY_RESTRICTED and sel.prompt == ""
