"""D-048 第 4 项：中新网正文应在「(完)」处结束，不得含推荐栏。

不改抽取代码。夹具是演练 /workspace/rehearsal/d047/d047b 提供的抽取前后
文本快照（样本 id：a13c441b、0fa2b126），仓库内无对应原始 HTML，因此本文件
对「新」快照的正文性质做回归，并锁定当前配置的 content_xpath 为
``//div[contains(@class,'left_zw')]``（正是当时能截在「(完)」的那条）。

夹具目录 ``tests/fixtures/chinanews_d047b/.gitattributes`` 已设 ``* -text``；
文本快照本身不含图片/视频，无需再跑 strip_media.py。
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from ttauto.config import load_config

ROOT = Path(__file__).resolve().parents[1]
SNAP = ROOT / "tests" / "fixtures" / "chinanews_d047b"
MANIFEST = json.loads((SNAP / "MANIFEST.json").read_text(encoding="utf-8"))
BY_NAME = {f["name"]: f for f in MANIFEST["files"]}

REC_MARKERS = ("领导人", "拖堂的气候大会", "拖堂")
SAMPLES = ("a13c441b", "0fa2b126")


def _bytes(name: str) -> bytes:
    return (SNAP / name).read_bytes()


def _text(name: str) -> str:
    return _bytes(name).decode("utf-8")


@pytest.mark.parametrize("name", list(BY_NAME))
def test_fixture_bytes_and_sha256_match_manifest(name):
    raw = _bytes(name)
    meta = BY_NAME[name]
    assert len(raw) == meta["bytes"]
    assert hashlib.sha256(raw).hexdigest() == meta["sha256"]


@pytest.mark.parametrize("sid", SAMPLES)
def test_new_body_ends_at_wan_and_excludes_recommendation(sid):
    new = _text(f"{sid}_new.txt")
    old = _text(f"{sid}_old.txt")
    assert new.rstrip().endswith("(完)")
    assert "(完)" in old
    # 新文本在第一个「(完)」处结束，其后不得再有推荐栏
    assert new.rstrip().endswith("(完)")
    tail = new.split("(完)", 1)[1]
    assert tail.strip() == ""
    for marker in REC_MARKERS:
        assert marker not in new, marker
    # 旧文本的漏洞性质：推荐栏出现在「(完)」之后
    old_tail = old.split("(完)", 1)[1]
    assert "拖堂" in old_tail
    assert "领导人" in old


@pytest.mark.parametrize("sid", SAMPLES)
def test_new_is_prefix_of_old_before_recommendation(sid):
    new = _text(f"{sid}_new.txt")
    old = _text(f"{sid}_old.txt")
    assert old.startswith(new) or new.replace("\r\n", "\n") in old.replace("\r\n", "\n")


def test_chinanews_content_xpath_is_left_zw_not_outer_content():
    """锁定：配置里中新网正文 XPath 以 left_zw 打头，而不是宽泛的 div.content。"""
    sources = {s.name: s for s in load_config(ROOT / "config.yaml", use_env=False).news.sources}
    for name in ("chinanews_sports", "chinanews_life", "chinanews_scroll"):
        xp = list(sources[name].content_xpath)
        assert xp, name
        # 配置顺序优先：left_zw 必须是第一条。后面可以保留 div.content 作兜底，
        # 抽取器取第一条命中，因而不会再吞进推荐栏。
        assert xp[0] == "//div[contains(@class,'left_zw')]", (name, xp)
