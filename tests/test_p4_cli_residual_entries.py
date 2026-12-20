"""P4：官方 CLI run / generate / news collect / official collect 的失败即拒绝锁死测试。

只把已有 dry_run / news.enabled / official.enabled / db_guard 守门前移到实质副作用之前。
不要用 scheduler.enabled 或 collect_enabled 关掉这四个入口。
离线夹具：只用临时测试树，mock HTTP / build_model_client，不以副本或生产为运行目标，
不对真实库设 TTAUTO_DB_ALLOW_PRODUCTION。不改既有 start / serve / run-once / T21
与 publish 模式 / llm.enabled 相关断言，也不改 test_v420b1_news_collect 的采集语义。
"""
from __future__ import annotations

import hashlib
from pathlib import Path

from ttauto.cli import EXIT_ERROR, main
from ttauto.collector.news import NewsCollectResult, NewsSourceOutcome
from ttauto.collector.official import OfficialCollectOutcome, OfficialCollectResult

BASE_CFG = """
app:
  mode: {mode}
  timezone: Asia/Shanghai
  log_level: INFO
collector:
  timeout_seconds: 5
  max_retries: 1
  backoff_base_seconds: 0.0
  max_items_per_source: 100
database:
  path: "{db}"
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
  dir: "{media}"
  download_enabled: false
  default_license: unknown
publisher:
  enabled: false
llm:
  enabled: {llm_enabled}
news:
  enabled: {news_enabled}
  max_items_per_source: 3
  min_interval_seconds: 0.0
  min_content_length: 120
  store_raw_html: false
  registry_enabled: false
  sources:
    - name: fixture_news
      adapter: news_rss
      enabled: true
      url: "https://example.invalid/rss.xml"
      source_name: "夹具新闻"
      domains: ["example.invalid"]
official:
  enabled: {official_enabled}
  max_items_per_source: 3
  max_detail_fetch: 0
  sources:
    - name: ccdi_scdc
      adapter: ccdi_notice
      enabled: true
      url: "https://www.ccdi.gov.cn/scdcn/"
      domains: ["ccdi.gov.cn"]
{scheduler}
"""


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _write_config(
    root: Path,
    *,
    db: Path,
    mode: str = "dry_run",
    llm_enabled: bool = True,
    news_enabled: bool = True,
    official_enabled: bool = True,
    scheduler: str = "scheduler:\n  enabled: false\n  collect_enabled: false\n",
) -> str:
    media = (root / "media").as_posix()
    text = BASE_CFG.format(
        mode=mode,
        db=db.as_posix(),
        media=media,
        llm_enabled=str(llm_enabled).lower(),
        news_enabled=str(news_enabled).lower(),
        official_enabled=str(official_enabled).lower(),
        scheduler=scheduler,
    )
    p = root / "config.yaml"
    p.write_text(text, encoding="utf-8")
    return str(p)


def _unauthored_tree(tmp_path: Path, monkeypatch):
    """把临时目录伪装成一棵代码树的默认生产库，并撤掉测试会话的写库声明。"""
    tree = tmp_path / "tree"
    data = tree / "data"
    logs = tree / "logs"
    media = tree / "media"
    data.mkdir(parents=True)
    logs.mkdir()
    media.mkdir()
    db = data / "tasks.db"

    import ttauto.db_guard as guard
    import ttauto.logging_setup as log_mod
    import ttauto.paths as paths_mod

    monkeypatch.setattr(paths_mod, "PROJECT_ROOT", tree)
    monkeypatch.setattr(paths_mod, "LOGS_DIR", logs)
    monkeypatch.setattr(log_mod, "LOGS_DIR", logs)
    monkeypatch.setattr(guard, "PROJECT_ROOT", tree)
    monkeypatch.setattr(guard, "PRODUCTION_DB", db.resolve())
    monkeypatch.delenv("TTAUTO_DB_ROLE", raising=False)
    monkeypatch.delenv("TTAUTO_DB_ALLOW_PRODUCTION", raising=False)
    monkeypatch.delenv("TTAUTO_DB_ALLOW_UNMARKED", raising=False)
    monkeypatch.delenv("TTAUTO_DB_PATH", raising=False)
    return tree, db, logs


def _redirect_logs(monkeypatch, logs: Path) -> None:
    """避免 setup_logging(to_file=True) 写到副本或生产的 logs/。"""
    import ttauto.logging_setup as log_mod
    import ttauto.paths as paths_mod

    monkeypatch.setattr(paths_mod, "LOGS_DIR", logs)
    monkeypatch.setattr(log_mod, "LOGS_DIR", logs)


def _authorized_tree(tmp_path: Path, monkeypatch):
    """已授权测试库：路径不是树内 data/tasks.db，沿用会话 TTAUTO_DB_ROLE=test。"""
    root = tmp_path / "auth"
    root.mkdir()
    logs = root / "logs"
    logs.mkdir()
    (root / "media").mkdir()
    db = root / "tasks.db"
    _redirect_logs(monkeypatch, logs)
    return root, db, logs


def _install_spies(monkeypatch):
    """记账副作用；被调用的采集/模型/HTTP 不得真正触网。"""
    calls = {
        "setup_logging": 0,
        "build_model_client": 0,
        "load_local_model_config": 0,
        "OpenAIChatClient.chat": 0,
        "CollectorService.collect": 0,
        "NewsCollectorService.collect": 0,
        "collect_official": 0,
        "HttpClient.__init__": 0,
        "HttpClient.get": 0,
        "TaskQueue.init_db": 0,
        "recover_interrupted": 0,
        "Popen": 0,
    }

    import ttauto.cli as cli_mod
    import ttauto.collector.http as http_mod
    import ttauto.collector.news as news_mod
    import ttauto.collector.official as official_mod
    import ttauto.collector.service as collector_mod
    import ttauto.writer.model_client as model_mod
    from ttauto.queue import TaskQueue

    real_setup = cli_mod.setup_logging
    real_build = model_mod.build_model_client
    real_load_local = model_mod.load_local_model_config
    real_chat = model_mod.OpenAIChatClient.chat
    real_collect = collector_mod.CollectorService.collect
    real_news_collect = news_mod.NewsCollectorService.collect
    real_official = official_mod.collect_official
    real_http_init = http_mod.HttpClient.__init__
    real_q_init = TaskQueue.init_db
    real_recover = TaskQueue.recover_interrupted
    real_popen = cli_mod.subprocess.Popen

    def setup_logging(*args, **kwargs):
        calls["setup_logging"] += 1
        return real_setup(*args, **kwargs)

    def build_model_client(*args, **kwargs):
        calls["build_model_client"] += 1
        raise AssertionError("build_model_client must not be called before write authorization")

    def load_local_model_config(*args, **kwargs):
        calls["load_local_model_config"] += 1
        raise AssertionError("load_local_model_config must not be called before write authorization")

    def chat(self, *args, **kwargs):
        calls["OpenAIChatClient.chat"] += 1
        raise AssertionError("OpenAIChatClient.chat must not be called")

    def collect(self, *args, **kwargs):
        calls["CollectorService.collect"] += 1
        raise AssertionError("CollectorService.collect must not be called")

    def news_collect(self, *args, **kwargs):
        calls["NewsCollectorService.collect"] += 1
        raise AssertionError("NewsCollectorService.collect must not be called")

    def collect_official(*args, **kwargs):
        calls["collect_official"] += 1
        raise AssertionError("collect_official must not be called")

    def http_init(self, *args, **kwargs):
        calls["HttpClient.__init__"] += 1
        return real_http_init(self, *args, **kwargs)

    def http_get(self, *args, **kwargs):
        calls["HttpClient.get"] += 1
        raise AssertionError("HttpClient.get must not be called")

    def q_init(self, *args, **kwargs):
        calls["TaskQueue.init_db"] += 1
        return real_q_init(self, *args, **kwargs)

    def recover(self, *args, **kwargs):
        calls["recover_interrupted"] += 1
        return real_recover(self, *args, **kwargs)

    def popen(*args, **kwargs):
        calls["Popen"] += 1
        raise AssertionError("subprocess.Popen must not be called")

    monkeypatch.setattr(cli_mod, "setup_logging", setup_logging)
    monkeypatch.setattr(model_mod, "build_model_client", build_model_client)
    monkeypatch.setattr(model_mod, "load_local_model_config", load_local_model_config)
    monkeypatch.setattr(model_mod.OpenAIChatClient, "chat", chat)
    monkeypatch.setattr(collector_mod.CollectorService, "collect", collect)
    monkeypatch.setattr(news_mod.NewsCollectorService, "collect", news_collect)
    monkeypatch.setattr(official_mod, "collect_official", collect_official)
    monkeypatch.setattr(http_mod.HttpClient, "__init__", http_init)
    monkeypatch.setattr(http_mod.HttpClient, "get", http_get)
    monkeypatch.setattr(TaskQueue, "init_db", q_init)
    monkeypatch.setattr(TaskQueue, "recover_interrupted", recover)
    monkeypatch.setattr(cli_mod.subprocess, "Popen", popen)
    return calls


def _assert_no_side_effects(calls, logs: Path, db: Path, *, existed_before: bool, before_hash=None):
    assert calls["setup_logging"] == 0
    assert calls["build_model_client"] == 0
    assert calls["load_local_model_config"] == 0
    assert calls["OpenAIChatClient.chat"] == 0
    assert calls["CollectorService.collect"] == 0
    assert calls["NewsCollectorService.collect"] == 0
    assert calls["collect_official"] == 0
    assert calls["HttpClient.__init__"] == 0
    assert calls["HttpClient.get"] == 0
    assert calls["TaskQueue.init_db"] == 0
    assert calls["recover_interrupted"] == 0
    assert calls["Popen"] == 0
    leftover = [p for p in logs.rglob("*") if p.is_file()]
    assert leftover == []
    if existed_before:
        assert db.is_file()
        assert _sha256(db) == before_hash
    else:
        assert not db.exists()


def _run_main(argv, capsys):
    rc = main(argv)
    captured = capsys.readouterr()
    return rc, captured.out, captured.err


def test_run_refuses_unauthored_tree_db_before_logging_or_collect(tmp_path, monkeypatch, capsys):
    tree, db, logs = _unauthored_tree(tmp_path, monkeypatch)
    cfg = _write_config(tree, db=db)
    calls = _install_spies(monkeypatch)
    rc, out, err = _run_main(["run", "--config", cfg], capsys)
    assert rc == EXIT_ERROR
    assert "数据库安全守卫拒绝执行" in err
    _assert_no_side_effects(calls, logs, db, existed_before=False)


def test_generate_refuses_unauthored_tree_db_before_model_or_logging(tmp_path, monkeypatch, capsys):
    tree, db, logs = _unauthored_tree(tmp_path, monkeypatch)
    cfg = _write_config(tree, db=db, llm_enabled=True)
    calls = _install_spies(monkeypatch)
    rc, out, err = _run_main(["generate", "--config", cfg], capsys)
    assert rc == EXIT_ERROR
    assert "数据库安全守卫拒绝执行" in err
    _assert_no_side_effects(calls, logs, db, existed_before=False)


def test_news_collect_refuses_unauthored_tree_db_before_http(tmp_path, monkeypatch, capsys):
    tree, db, logs = _unauthored_tree(tmp_path, monkeypatch)
    cfg = _write_config(tree, db=db, news_enabled=True)
    calls = _install_spies(monkeypatch)
    rc, out, err = _run_main(["news", "collect", "--config", cfg], capsys)
    assert rc == EXIT_ERROR
    assert "数据库安全守卫拒绝执行" in err
    _assert_no_side_effects(calls, logs, db, existed_before=False)

    rc2, out2, err2 = _run_main(["news", "collect", "--config", cfg, "--dry"], capsys)
    assert rc2 == EXIT_ERROR
    assert "数据库安全守卫拒绝执行" in err2
    _assert_no_side_effects(calls, logs, db, existed_before=False)


def test_official_collect_refuses_unauthored_tree_db_before_http(tmp_path, monkeypatch, capsys):
    tree, db, logs = _unauthored_tree(tmp_path, monkeypatch)
    cfg = _write_config(tree, db=db, official_enabled=True)
    calls = _install_spies(monkeypatch)
    rc, out, err = _run_main(["official", "collect", "--config", cfg], capsys)
    assert rc == EXIT_ERROR
    assert "数据库安全守卫拒绝执行" in err
    _assert_no_side_effects(calls, logs, db, existed_before=False)


def test_news_collect_refuses_when_news_disabled_before_queue_or_http(tmp_path, monkeypatch, capsys):
    root, db, logs = _authorized_tree(tmp_path, monkeypatch)
    cfg = _write_config(root, db=db, news_enabled=False)
    calls = _install_spies(monkeypatch)
    rc, out, err = _run_main(["news", "collect", "--config", cfg], capsys)
    assert rc == EXIT_ERROR
    assert "news.enabled=false，拒绝联网采集新闻正文。" in err
    assert "数据库安全守卫拒绝执行" not in err
    assert "scheduler.enabled=false" not in err
    _assert_no_side_effects(calls, logs, db, existed_before=False)


def test_official_collect_refuses_when_official_disabled_before_queue_or_http(tmp_path, monkeypatch, capsys):
    root, db, logs = _authorized_tree(tmp_path, monkeypatch)
    cfg = _write_config(root, db=db, official_enabled=False)
    calls = _install_spies(monkeypatch)
    rc, out, err = _run_main(["official", "collect", "--config", cfg], capsys)
    assert rc == EXIT_ERROR
    assert "official.enabled=false，拒绝联网采集官方通报。" in err
    assert "数据库安全守卫拒绝执行" not in err
    assert "scheduler.enabled=false" not in err
    _assert_no_side_effects(calls, logs, db, existed_before=False)


def test_news_collect_does_not_use_scheduler_enabled_gate(tmp_path, monkeypatch, capsys):
    root, db, logs = _authorized_tree(tmp_path, monkeypatch)
    cfg = _write_config(
        root,
        db=db,
        news_enabled=True,
        scheduler="scheduler:\n  enabled: false\n  collect_enabled: false\n",
    )
    calls = _install_spies(monkeypatch)

    import ttauto.collector.news as news_mod

    def fake_news_collect(self, sources, *, limit=0):
        calls["NewsCollectorService.collect"] += 1
        return NewsCollectResult(
            outcomes=[NewsSourceOutcome(
                name="fixture_news", adapter="news_rss",
                feed_url="https://example.invalid/rss.xml", ok=True,
            )],
        )

    monkeypatch.setattr(news_mod.NewsCollectorService, "collect", fake_news_collect)
    rc, out, err = _run_main(["news", "collect", "--config", cfg, "--dry"], capsys)
    assert "scheduler.enabled=false" not in err
    assert "数据库安全守卫拒绝执行" not in err
    assert calls["NewsCollectorService.collect"] == 1
    assert calls["HttpClient.get"] == 0
    assert calls["Popen"] == 0
    assert rc != EXIT_ERROR or "scheduler.enabled=false" not in err
    # dry 路径在采集后应正常结束（假会话、无条目）
    assert rc in (0, 2)


def test_official_collect_does_not_use_scheduler_enabled_gate(tmp_path, monkeypatch, capsys):
    root, db, logs = _authorized_tree(tmp_path, monkeypatch)
    cfg = _write_config(
        root,
        db=db,
        official_enabled=True,
        scheduler="",  # 省略 scheduler 段，默认 enabled=false
    )
    calls = _install_spies(monkeypatch)

    import ttauto.collector.official as official_mod

    def fake_collect_official(*args, **kwargs):
        calls["collect_official"] += 1
        return OfficialCollectResult(
            outcomes=[OfficialCollectOutcome(
                name="ccdi_scdc", adapter="ccdi_notice", ok=True,
            )],
        )

    monkeypatch.setattr(official_mod, "collect_official", fake_collect_official)
    rc, out, err = _run_main(["official", "collect", "--config", cfg], capsys)
    assert "scheduler.enabled=false" not in err
    assert "数据库安全守卫拒绝执行" not in err
    assert calls["collect_official"] == 1
    assert calls["HttpClient.get"] == 0
    assert calls["Popen"] == 0
    assert rc in (0, 2)


def test_run_still_refuses_publish_mode_before_logging(tmp_path, monkeypatch, capsys):
    root, db, logs = _authorized_tree(tmp_path, monkeypatch)
    cfg = _write_config(root, db=db, mode="publish")
    calls = _install_spies(monkeypatch)
    rc, out, err = _run_main(["run", "--config", cfg], capsys)
    assert rc == EXIT_ERROR
    assert "只允许 dry_run" in err
    assert "数据库安全守卫拒绝执行" not in err
    _assert_no_side_effects(calls, logs, db, existed_before=False)


def test_generate_still_blocks_when_llm_disabled_after_write_authorized(tmp_path, monkeypatch, capsys):
    root, db, logs = _authorized_tree(tmp_path, monkeypatch)
    cfg = _write_config(root, db=db, llm_enabled=False)

    import ttauto.writer.model_client as model_mod

    real_build_fn = model_mod.build_model_client
    calls = _install_spies(monkeypatch)

    def counting_build(*args, **kwargs):
        calls["build_model_client"] += 1
        return real_build_fn(*args, **kwargs)

    monkeypatch.setattr(model_mod, "build_model_client", counting_build)
    rc, out, err = _run_main(["generate", "--config", cfg], capsys)
    assert rc == EXIT_ERROR
    assert "BLOCKED" in err
    assert calls["OpenAIChatClient.chat"] == 0
    assert calls["HttpClient.get"] == 0
    assert calls["Popen"] == 0
    assert "数据库安全守卫拒绝执行" not in err
