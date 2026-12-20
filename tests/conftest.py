"""测试公共夹具。全部离线，不依赖真实网络。"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest
import requests

# V4.1.4 / P0-5：在**导入任何项目模块之前**把测试上下文钉死为 test。
# 放在模块级而不是 fixture 里，是因为 ``load_config()`` 会在 .env 里读到
# ``TTAUTO_DB_ROLE``（``load_dotenv(override=False)``）。若生产部署的 .env 写了
# ``production``，等到 fixture 执行时就晚了 —— 配置已在 import 期加载完毕。
os.environ["TTAUTO_DB_ROLE"] = "test"
os.environ.pop("TTAUTO_DB_ALLOW_PRODUCTION", None)

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from ttauto.config import AppConfig, SourceConfig, load_config  # noqa: E402
from ttauto.queue import TaskQueue  # noqa: E402
from ttauto.timeutil import now_iso  # noqa: E402

SAMPLES_DIR = PROJECT_ROOT / ".workbuddy" / "_samples"


# ------------------------------------------------- 数据库隔离（V4.1.4 / P0-5）
@pytest.fixture
def owned_image_ledger():
    return dict(rights_holder="测试运营方", license_type="statutory",
                license_source="statutory", license_valid_from="2025-01-01",
                license_valid_until="perpetual", license_territory="worldwide",
                allowed_uses='["editorial", "commercial", "adapt"]',
                attribution_required=0, portrait_rights_status="none_applicable")


@pytest.fixture
def isolated_production_schema(tmp_path, monkeypatch, request):
    """Build a disposable full schema before assigning the protected role."""
    from ttauto import db_guard
    from ttauto.media import MediaRegistry
    from ttauto.queue import TaskQueue

    path = tmp_path / "protected.sqlite"
    with monkeypatch.context() as setup:
        setup.setenv(db_guard.ENV_ROLE, "test")
        with TaskQueue(path).init_db():
            pass
        reg = MediaRegistry(path)
        try:
            reg.init_db()
        finally:
            reg.close()
    monkeypatch.setattr(db_guard, "PRODUCTION_DB", path)
    if hasattr(request.module, "PRODUCTION_DB"):
        monkeypatch.setattr(request.module, "PRODUCTION_DB", path)
    assert db_guard.role_of(path) == db_guard.ROLE_PRODUCTION
    return path


@pytest.fixture(autouse=True, scope="session")
def _force_test_db_role():
    """整个测试会话强制处于"测试库"上下文。

    没有这一步，临时库的角色是 ``unknown``，``db_guard`` 会按默认策略拒绝写入，
    几百个依赖写入的测试会一起失败。声明 ``TTAUTO_DB_ROLE=test`` 只对**非生产
    路径**生效：真实库 ``data/tasks.db`` 的判定优先级更高，仍然是只读。
    """
    prev_role = os.environ.get("TTAUTO_DB_ROLE")
    prev_path = os.environ.get("TTAUTO_DB_PATH")
    os.environ["TTAUTO_DB_ROLE"] = "test"
    os.environ.pop("TTAUTO_DB_PATH", None)
    try:
        yield
    finally:
        if prev_role is None:
            os.environ.pop("TTAUTO_DB_ROLE", None)
        else:
            os.environ["TTAUTO_DB_ROLE"] = prev_role
        if prev_path is not None:
            os.environ["TTAUTO_DB_PATH"] = prev_path


@pytest.fixture(autouse=True, scope="session")
def _production_db_untouched():
    """会话前后比对真实库的文件指纹：跑完测试若被改过，直接让会话失败。

    这是"测试绝不写真实库"的最后一道外部证据 —— 不依赖任何被测代码的自觉。
    """
    import hashlib

    prod = PROJECT_ROOT / "data" / "tasks.db"

    def _sig() -> str:
        if not prod.is_file():
            return "MISSING"
        h = hashlib.sha256()
        with prod.open("rb") as fh:
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                h.update(chunk)
        return f"{h.hexdigest()}:{prod.stat().st_size}"

    before = _sig()
    yield
    after = _sig()
    assert before == after, (
        "测试期间真实数据库 data/tasks.db 被修改了！\n"
        f"  测试前：{before}\n  测试后：{after}\n"
        "说明有代码路径绕过了 db_guard，必须定位并修复。")



# ----------------------------------------------------------------- 配置文件
@pytest.fixture
def make_config(tmp_path):
    """写一份临时 config.yaml，**只返回路径**（加载交给测试自己决定，
    以便测试非法配置时的异常）。"""

    def _make(
        *,
        mode: str = "dry_run",
        db_name: str = "tasks.db",
        raw_text: Optional[str] = None,
        sources: Optional[List[Dict[str, Any]]] = None,
        file_name: str = "config.yaml",
    ) -> Path:
        db_path = (tmp_path / db_name).as_posix()
        if raw_text is not None:
            text = raw_text
        else:
            src_block = ""
            if sources:
                lines = ["  sources:"]
                for s in sources:
                    lines.append(f"    - name: {s['name']}")
                    lines.append(f"      adapter: {s['adapter']}")
                    lines.append(f'      url: "{s["url"]}"')
                    lines.append(f"      enabled: {str(s.get('enabled', True)).lower()}")
                src_block = "\n".join(lines)
            text = f"""
app:
  mode: {mode}
  timezone: Asia/Shanghai
  log_level: INFO
collector:
  timeout_seconds: 5
  max_retries: 2
  backoff_base_seconds: 0.0
  max_items_per_source: 100
{src_block}
database:
  path: "{db_path}"
  busy_timeout_ms: 3000
  journal_mode: WAL
queue:
  max_attempts: 3
limits:
  daily_target: 5
  article_target: 2
  micro_post_target: 2
  video_target: 1
media:
  download_enabled: false
  default_license: unknown
publisher:
  enabled: false
"""
        cfg_path = tmp_path / file_name
        cfg_path.write_text(text, encoding="utf-8")
        return cfg_path

    return _make


@pytest.fixture
def load_cfg():
    """按给定路径加载配置（不走 .env）。"""

    def _load(path):
        return load_config(path, use_env=False)

    return _load


@pytest.fixture
def app_config(make_config, load_cfg):
    return load_cfg(make_config())


# --------------------------------------------------------------------- 队列
@pytest.fixture
def queue(tmp_path):
    q = TaskQueue(tmp_path / "q.db", busy_timeout_ms=2000)
    q.init_db()
    yield q
    q.close()


@pytest.fixture
def fresh_queue(tmp_path):
    """工厂：每次调用返回一个新的 TaskQueue（用于重开数据库测试）。"""

    def _make(db_name: str = "q.db", **kwargs):
        q = TaskQueue(tmp_path / db_name, **kwargs)
        q.init_db()
        return q

    return _make


# --------------------------------------------------------------- HTTP 假件
class FakeResponse:
    def __init__(self, *, status_code: int = 200, content: bytes = b"",
                 headers: Optional[Dict[str, str]] = None, text: str = "") -> None:
        self.status_code = status_code
        self.content = content if content else text.encode("utf-8")
        self.headers = headers or {"Content-Type": "application/json; charset=utf-8"}
        self.text = text or self.content.decode("utf-8", errors="replace")


class FakeSession:
    """按调用顺序返回预设响应/异常的假 session。"""

    def __init__(self, sequence: List[Any]) -> None:
        self.sequence = list(sequence)
        self.calls = 0
        self.urls: List[str] = []

    def get(self, url, headers=None, timeout=None):  # noqa: D401
        self.urls.append(url)
        item = self.sequence[min(self.calls, len(self.sequence) - 1)]
        self.calls += 1
        if isinstance(item, BaseException):
            raise item
        return item


@pytest.fixture
def fake_session_cls():
    return FakeSession


@pytest.fixture
def fake_response_cls():
    return FakeResponse


@pytest.fixture
def sleep_recorder():
    calls: List[float] = []

    def _sleep(seconds: float) -> None:
        calls.append(seconds)

    _sleep.calls = calls  # type: ignore[attr-defined]
    return _sleep


# --------------------------------------------------------------- 真实样本
@pytest.fixture
def douyin_billboard_sample() -> Dict[str, Any]:
    p = SAMPLES_DIR / "hotsearch_billboard.json"
    if p.is_file():
        return json.loads(p.read_text(encoding="utf-8"))
    return {
        "active_time": "2026-10-11 18:51:32",
        "status_code": 0,
        "word_list": [
            {"word": "王曼昱横扫佐藤瞳夺冠", "hot_value": 12104292, "label": 1},
            {"word": "当北方人第一次闻桂花香", "hot_value": 11845698, "label": 3},
        ],
    }


@pytest.fixture
def toutiao_sample() -> Dict[str, Any]:
    return {
        "data": [
            {
                "ClusterId": 1,
                "ClusterIdStr": "7695000467810746422",
                "Title": "王曼昱横扫佐藤瞳夺冠",
                "HotValue": 18543530,
                "Url": "https://www.toutiao.com/trending/1/",
                "Image": {"url": "https://p3-sign.toutiaoimg.com/x.jpeg"},
                "LabelDesc": "热",
            },
            {
                "ClusterId": 2,
                "ClusterIdStr": "7695000467810746423",
                "Title": "全国秋粮收获进度过半",
                "HotValue": "11387670",
                "Url": "https://www.toutiao.com/trending/2/",
                "Image": {"url": "https://p3-sign.toutiaoimg.com/y.jpeg"},
                "LabelDesc": "",
            },
        ]
    }


@pytest.fixture
def requests_module():
    return requests


# ------------------------------------------------------- 阶段 3：生成与素材
@pytest.fixture
def real_topic() -> Dict[str, Any]:
    """一条来自阶段 2 真实采集结构的热点（不联网重建）。"""
    return {
        "task_id": "t-real-1",
        "trend_id": "7695000467810746422",
        "title": "王曼昱横扫佐藤瞳夺冠",
        "source": "toutiao_hot_board",
        "source_url": "https://www.toutiao.com/hot-event/hot-board/?origin=toutiao_pc",
        "hot_value": 16958527,
        "rank": 2,
        "collected_at": now_iso("Asia/Shanghai"),
        "extra": {"image": "https://p3-sign.toutiaoimg.com/demo-cover.jpeg"},
    }


@pytest.fixture
def article_payload() -> Dict[str, Any]:
    return {
        "title": "王曼昱横扫佐藤瞳夺冠",
        "summary": "王曼昱在本次比赛中表现强势，最终夺冠，相关话题热度位居前列。",
        "body": (
            "王曼昱在本场比赛中展现出良好的竞技状态，最终取得胜利。\n\n"
            "从技术层面看，她的进攻质量与相持稳定性都保持在较高水准。\n\n"
            "该话题在头条热榜上获得较高关注度，说明公众对国乒赛事保持高度热情。"
        ),
        "subheadings": [{"heading": "比赛概况", "points": ["取得胜利", "发挥稳定"]}],
        "facts": [{"claim": "该话题为头条热榜热点", "evidence": "来源为头条热榜接口返回"}],
        "tags": ["国乒", "体育"],
        "cover_requirement": "比赛现场图片",
    }


@pytest.fixture
def micro_payload() -> Dict[str, Any]:
    return {
        "opening": "王曼昱以明显优势拿下这场比赛。",
        "body": "整场比赛她牢牢掌握节奏，进攻端效率很高，最终顺利胜出。",
        "tags": ["国乒", "体育"],
    }


@pytest.fixture
def video_payload() -> Dict[str, Any]:
    return {
        "title": "王曼昱强势夺冠",
        "caption": "国乒再添一胜，王曼昱表现稳健。",
        "script": "镜头一：赛场全景。解说：本场比赛王曼昱状态出色，最终取得胜利。",
        "shots": [{"index": 1, "shot": "赛场全景", "narration": "本场比赛开始"}],
        "subtitles": ["王曼昱强势夺冠"],
        "material_requirements": ["比赛现场图片"],
    }


@pytest.fixture
def make_mock_client(article_payload, micro_payload, video_payload):
    """构造按体裁返回固定 JSON 的 MockModelClient。"""
    from ttauto.writer.model_client import MockModelClient

    def _make(*, article=None, micro=None, video=None, error=None):
        mapping = {
            "article": article if article is not None else article_payload,
            "micro_post": micro if micro is not None else micro_payload,
            "video": video if video is not None else video_payload,
        }
        responses = []
        # 顺序无关：按 prompt 内容路由
        def router(system: str, user: str):
            if error is not None:
                raise error
            for key, value in mapping.items():
                if f"体裁：{key}" in user:
                    return value
            return article_payload

        client = MockModelClient([router] * 20)
        return client

    return _make


@pytest.fixture
def media_registry(tmp_path):
    from ttauto.media import MediaRegistry

    reg = MediaRegistry(tmp_path / "media.db", timezone="Asia/Shanghai")
    reg.init_db()
    yield reg
    reg.close()


@pytest.fixture
def media_service(media_registry, tmp_path):
    from ttauto.media import MediaService

    return MediaService(
        media_registry,
        media_dir=tmp_path / "media",
        require_media_for=["article", "video"],
    )


def make_png(width: int = 4, height: int = 4) -> bytes:
    """生成一张真实可解码的小 PNG。"""
    from PIL import Image
    import io

    buf = io.BytesIO()
    Image.new("RGB", (width, height), (200, 30, 30)).save(buf, format="PNG")
    return buf.getvalue()


def make_jpeg(width: int = 8, height: int = 8) -> bytes:
    from PIL import Image
    import io

    buf = io.BytesIO()
    Image.new("RGB", (width, height), (30, 120, 200)).save(buf, format="JPEG")
    return buf.getvalue()


def make_fake_mp4(size: int = 2048) -> bytes:
    """构造一个带合法 ftyp 魔数的 MP4 容器头（内容为填充字节）。"""
    header = (size).to_bytes(4, "big") + b"ftypisom" + b"\x00\x00\x02\x00"
    header += b"isomiso2avc1mp41"
    pad = b"\x00" * max(0, size - len(header))
    return header + pad


@pytest.fixture
def png_bytes():
    return make_png()


@pytest.fixture
def jpeg_bytes():
    return make_jpeg()


@pytest.fixture
def mp4_bytes():
    return make_fake_mp4()


@pytest.fixture
def corrupted_png():
    """合法 PNG 头 + 垃圾数据 → 无法解码。"""
    return b"\x89PNG\r\n\x1a\n" + b"\x00" * 600


# ------------------------------------------------------------ FFmpeg 隔离
@pytest.fixture(autouse=True)
def _no_real_ffmpeg(monkeypatch):
    """默认把 FFmpeg 判定为「不可用」。

    否则同一套测试在「装了 FFmpeg」的机器上会走真实 ffprobe，行为与结论都变，
    测试就不可复现了。想验证「有 FFmpeg」的分支，用 ``fake_ffmpeg`` fixture 显式打开。
    """
    from ttauto.media import ffmpeg as ff

    def _unavailable(configured_path="", *, use_cache=True,
                     timezone="Asia/Shanghai"):
        return ff.FfmpegCapability(
            available=False,
            error="测试环境：FFmpeg 探测已禁用（用 fake_ffmpeg 打开）",
            checked_at="1970-01-01T00:00:00+08:00",
        )

    monkeypatch.setattr(ff, "detect", _unavailable)
    ff.reset_cache()
    yield
    ff.reset_cache()


@pytest.fixture
def fake_ffmpeg(monkeypatch):
    """装上「假 FFmpeg」：探测报可用，解析结果由测试指定。

    用法::

        fake_ffmpeg(duration_seconds=12.5, width=1080, height=1920, ok=True)

    返回 :class:`~ttauto.media.ffmpeg.VideoProbeResult`，便于断言。
    """
    from ttauto.media import ffmpeg as ff

    state = {"probe": None}

    def _detect(configured_path="", *, use_cache=True,
                timezone="Asia/Shanghai"):
        return ff.FfmpegCapability(
            available=True,
            ffmpeg_path="C:/fake/ffmpeg/bin/ffmpeg.exe",
            ffprobe_path="C:/fake/ffmpeg/bin/ffprobe.exe",
            version="9.0.2-test",
            version_line="ffmpeg version 9.0.2-test Copyright (c) fake",
            source="configured",
            checked_at="1970-01-01T00:00:00+08:00",
        )

    def _probe(path, *, timezone="Asia/Shanghai", ffmpeg_path=""):
        assert state["probe"] is not None, "先调用 fake_ffmpeg(...) 指定解析结果"
        return state["probe"]

    monkeypatch.setattr(ff, "detect", _detect)
    monkeypatch.setattr(ff, "probe_video", _probe)

    def _install(**kwargs):
        kwargs.setdefault("ok", True)
        kwargs.setdefault("duration_seconds", 12.5)
        kwargs.setdefault("width", 1080)
        kwargs.setdefault("height", 1920)
        kwargs.setdefault("video_codec", "h264")
        kwargs.setdefault("has_video_stream", True)
        state["probe"] = ff.VideoProbeResult(**kwargs)
        return state["probe"]

    return _install


# ------------------------------------------------------------ 流水线夹具
@pytest.fixture
def pipeline_env(make_config, load_cfg, queue, media_registry, media_service, make_mock_client):
    """一个不触网的完整流水线环境。"""
    from ttauto.pipeline import ContentPipeline
    from ttauto.writer.service import ContentGenerationService

    cfg_path = make_config()
    cfg = load_cfg(cfg_path)
    generator = ContentGenerationService(make_mock_client(), timezone="Asia/Shanghai")
    pipeline = ContentPipeline(cfg, queue, generator, media_service)
    return {
        "config": cfg,
        "queue": queue,
        "registry": media_registry,
        "media": media_service,
        "generator": generator,
        "pipeline": pipeline,
        "make_client": make_mock_client,
    }


def write_topic_pass(queue, task):
    """给测试任务预置一条**合规的**选题审核 PASS 记录（V4.1.2 / F-01）。

    实现见 ``tests/_seed_helpers.py``。这里只做薄封装，方便直接当夹具用。
    """
    from _seed_helpers import write_topic_pass as _impl
    return _impl(queue, task)


def seed_task(queue, *, title="王曼昱横扫佐藤瞳夺冠", trend_id="7695000467810746422",
              source="toutiao_hot_board",
              source_url="https://www.toutiao.com/hot-event/hot-board/?origin=toutiao_pc",
              hot_value=16958527, extra=None, topic_review_passed=True):
    """往队列里塞一条「真实结构」的热点任务。

    ``topic_review_passed=True``（默认）会顺带写入一条选题审核 PASS 记录，
    让调度链路能正常走到生成；需要验证"未审核不得进入生产"的测试请传 False。
    """
    from ttauto.collector import make_dedup_key
    from ttauto.queue import COLLECTED

    task, _ = queue.create_task(
        task_type="hotspot",
        dedup_key=make_dedup_key(title),
        title=title,
        source=source,
        source_url=source_url,
        trend_id=trend_id,
        payload={"title": title, "source": source, "source_url": source_url,
                 "trend_id": trend_id, "hot_value": hot_value, "rank": 2,
                 "collected_at": now_iso("Asia/Shanghai"),
                 "extra": extra or {"image": "https://p3-sign.toutiaoimg.com/demo.jpeg"}},
        status=COLLECTED,
    )
    if topic_review_passed:
        write_topic_pass(queue, task)
    return task


@pytest.fixture
def topic_pass():
    """暴露 :func:`write_topic_pass` 给需要手动预置记录的测试。"""
    return write_topic_pass


@pytest.fixture
def seed():
    return seed_task


@pytest.fixture(autouse=True)
def _isolate_report_dirs(tmp_path, monkeypatch):
    """把所有报告输出重定向到临时目录。

    没有这一步，`main.py status` / `scheduler run-once` 的测试会往项目真实的
    ``reports/`` 里不断写 ``status-*.md`` / ``scheduler-*.md``，越跑越脏，
    还会让 ``latest_report`` 之类的断言读到别的测试留下的文件。
    """
    import ttauto.cli as cli_mod
    import ttauto.reports as reports_pkg
    import ttauto.reports.generator as gen

    out = tmp_path / "reports"
    out.mkdir(parents=True, exist_ok=True)
    for mod, attr in ((cli_mod, "REPORTS_DIR"),
                      (gen, "REPORTS_DIR"),
                      (reports_pkg, "REPORTS_DIR")):
        if hasattr(mod, attr):
            monkeypatch.setattr(mod, attr, out)
    return out
