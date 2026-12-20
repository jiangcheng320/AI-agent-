"""配置数据结构、YAML 加载与环境变量覆盖。"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import yaml

from ..paths import CONFIG_FILE, ENV_FILE, resolve_project_path
from ..timeutil import today as shanghai_today

VALID_MODES = ("dry_run", "publish")
VALID_JOURNAL_MODES = ("WAL", "DELETE", "TRUNCATE", "PERSIST", "MEMORY", "OFF")


class ConfigError(Exception):
    """配置文件缺失、格式错误或取值非法。"""


@dataclass
class AppSection:
    mode: str = "dry_run"
    timezone: str = "Asia/Shanghai"
    log_level: str = "INFO"
    log_dir: str = "logs"


@dataclass
class SourceConfig:
    name: str
    adapter: str
    url: str
    enabled: bool = True


@dataclass
class OfficialSourceConfig:
    """官方通报来源（V4.1.3）。

    与 :class:`SourceConfig` 分开定义，因为官方来源多一个 ``domains``：
    **代码里声明的官方域名白名单，配置只能收窄不能扩大**。
    把两者合并成一个 dataclass 会导致"改一行配置就把转载站变成官方来源"。
    """

    name: str
    adapter: str
    url: str
    enabled: bool = True
    domains: Tuple[str, ...] = ()


@dataclass
class OfficialSection:
    """官方通报采集配置。

    ``enabled`` 只控制 ``official-collect`` 命令是否允许联网取数；
    它**不会**被每日调度自动调用——证据采集是显式动作，不做隐式联网。
    """

    enabled: bool = True
    max_items_per_source: int = 30
    #: 单次最多取多少条详情页（每条一次 HTTP 请求，控制对官方站点的压力）
    max_detail_fetch: int = 15
    sources: List[OfficialSourceConfig] = field(default_factory=list)


@dataclass
class CollectorSection:
    timeout_seconds: int = 15
    max_retries: int = 3
    backoff_base_seconds: float = 1.0
    max_items_per_source: int = 100
    hot_value_descending: bool = True
    sources: List[SourceConfig] = field(default_factory=list)


@dataclass
class NewsSourceConfig:
    """公开新闻来源（V4.2-B1）。

    与 :class:`SourceConfig`（热榜）和 :class:`OfficialSourceConfig`（官方通报）
    三足分立，因为三者的**证据语义不同**：

    * 热榜：只证明"这件事在热"，不提供正文；
    * 官方通报：进入 `official_notices` 证据库，参与 L1 指纹 + L2 封签；
    * 新闻文章：提供**原文正文**用于核验，只进任务载荷，不进证据库。

    合并成一个 dataclass 会让"把转载站配成新闻源""把新闻源当官方证据"
    这两类越界行为在配置层面变得合法。
    """

    name: str
    adapter: str
    url: str
    enabled: bool = True
    #: 展示用来源名（"中国新闻网"），与 name（实例键）分离
    source_name: str = ""
    #: 允许的正文页域名（代码声明 + 配置只能收窄）
    domains: Tuple[str, ...] = ()
    #: 正文容器 XPath 候选，按顺序尝试，取最长命中
    content_xpath: Tuple[str, ...] = ()
    #: 原文发布时间取法：rss_pubdate | page_meta | none
    published_at_source: str = "rss_pubdate"

    # ---- V4.2-B1.2：来源准入（``registry`` 段）----
    #
    # 这些字段回答**一个**问题：这家媒体值不值得把它写的东西当作待核验的
    # 证据材料。它们**不**回答"这篇报道说的对不对"。
    #
    # 红线：``approval_status`` 是来源准入，不是内容审核。任何代码不得用
    # ``SOURCE_APPROVED`` 直接产生 ``fact_verified=True`` 或 ``decision=PASS``。
    #
    # 默认值刻意是 ``SOURCE_UNKNOWN``：**不加这一段的来源默认不获批**（fail closed）。
    #: 描述性标签，不参与判定：state_media|news_agency|portal|reprint_hub|unknown
    source_type: str = "unknown"
    #: SOURCE_UNKNOWN | SOURCE_KNOWN | SOURCE_APPROVED | SOURCE_REJECTED
    approval_status: str = "SOURCE_UNKNOWN"
    #: 审批依据（APPROVED 时必填且 ≥10 字，防止"点一下通过"）
    approval_basis: str = ""
    #: 检查日期 YYYY-MM-DD（APPROVED 时必填，不得晚于今天）
    checked_at: str = ""
    #: 谁签的字（APPROVED 时必填，不留空否则无法追责）
    approved_by: str = ""
    #: 自由备注（≤200 字）
    registry_notes: str = ""


@dataclass
class NewsSection:
    """公开新闻采集配置。

    ``enabled`` 控制是否允许联网采集新闻正文（``news collect`` 与
    ``DailyRunner._collect()`` 的新闻分支共用）。默认调度器关闭
    （``scheduler.enabled=false`` / ``collect_enabled=false``）；
    未启动调度器时不会自动采集。受控验证走 ``scheduler run-once --collect``。
    """

    enabled: bool = True
    max_items_per_source: int = 10
    #: 同一来源相邻两次请求的最小间隔（秒），主动限流
    min_interval_seconds: float = 1.5
    #: 低于此长度判 TOO_SHORT，不算"已取得正文"
    min_content_length: int = 120
    #: 最小化存储：默认不保存原始 HTML
    store_raw_html: bool = False
    #: V4.2-B1.2：来源准入机制总开关。``False`` = **忽略注册表，全部按
    #: SOURCE_UNKNOWN 处理**。这是**回滚方向**，永远比现状更严格——
    #: 不存在"关掉开关就变宽松"。默认开（开也不代表任何来源被批准：
    #: 没写 ``registry`` 段的来源仍然是 SOURCE_UNKNOWN）。
    registry_enabled: bool = True
    sources: List[NewsSourceConfig] = field(default_factory=list)


@dataclass
class DatabaseSection:
    path: str = "data/tasks.db"
    busy_timeout_ms: int = 5000
    journal_mode: str = "WAL"


@dataclass
class QueueSection:
    max_attempts: int = 3
    recover_running_to: str = "READY"
    recover_publishing_to: str = "UNKNOWN"
    #: D-065 第 3 项：每任务重排次数上限（``ttauto.queue.requeue.resolve_max_requeues`` 读取）；缺省 1
    requeue_max_per_task: int = 1


@dataclass
class LimitsSection:
    daily_target: int = 15
    article_target: int = 10
    micro_post_target: int = 2
    video_target: int = 5
    #: 每日**真实发布**硬上限（全体裁共用）。与上面的"运营目标"是两个独立约束：
    #: 目标决定"每天想产出几条"，硬上限决定"每天最多真正发出去几条"。
    #: 超过上限仍可采集/审核/生成草稿，但不得继续正式发布。
    publish_daily_cap: int = 10


@dataclass
class MediaSection:
    dir: str = "data/media"
    download_enabled: bool = False
    default_license: str = "unknown"
    max_file_size_mb: int = 50
    allowed_image_ext: List[str] = field(
        default_factory=lambda: ["jpg", "jpeg", "png", "webp", "gif"]
    )
    allowed_video_ext: List[str] = field(
        default_factory=lambda: ["mp4", "mov", "webm", "mkv"]
    )
    require_media_for: List[str] = field(default_factory=lambda: ["article", "video"])
    #: FFmpeg 可执行文件或其 bin 目录。留空则自动在 PATH / 常见安装目录里找。
    ffmpeg_path: str = ""


@dataclass
class LLMSection:
    """AI 模型配置。注意：这里**永远不存密钥**，只存密钥所在的环境变量名。"""

    enabled: bool = True
    provider: str = "openai_compatible"
    base_url: str = ""
    model: str = ""
    api_key_env: str = "TTAUTO_LLM_API_KEY"
    base_url_env: str = "TTAUTO_LLM_BASE_URL"
    model_env: str = "TTAUTO_LLM_MODEL"
    allow_local_model_config: bool = True
    local_model_config: str = "~/.workbuddy/models.json"
    timeout_seconds: int = 300
    max_tokens: int = 4096
    temperature: float = 0.7
    prompt_version: str = "v1"
    forbid_unverified_specifics: bool = True
    #: 火山方舟思考模式（请求体 ``thinking.type``）。空字符串表示不传该字段。
    thinking_type: str = ""


@dataclass
class PipelineSection:
    require_quality_check: bool = True
    require_rights_check: bool = True
    require_fact_check: bool = True
    #: D-069：article 输出格式（article | weitoutiao）。默认 article；生产 config.yaml 不改。
    output_format: str = "article"


@dataclass
class SchedulerSection:
    """定时调度配置（阶段 3.5）。

    时区**不在这里单独配置**：统一复用 ``app.timezone``（默认 Asia/Shanghai），
    避免同一次运行里出现两个时区。
    """

    enabled: bool = False
    #: 每日执行时刻，格式 HH:MM（24 小时制，按 app.timezone 解释）
    daily_time: str = "09:00"
    #: 是否在每日循环里顺带做一次热点采集（默认关闭以免意外联网）
    collect_on_daily: bool = True
    #: 独立的热点采集频率（分钟）；collect_enabled=false 时不启用
    collect_enabled: bool = False
    collect_interval_minutes: int = 30
    #: 单次运行允许的最大模型调用次数（成本闸门）
    max_model_calls_per_run: int = 15
    #: 心跳间隔（秒）
    heartbeat_seconds: int = 15
    #: 超过该时长没有心跳即认为实例已死，可被接管（秒）
    lock_stale_seconds: int = 180
    #: 单个作业的硬超时（秒）
    job_timeout_seconds: int = 1800
    #: 作业失败后的有限重试次数（不含首次）
    max_run_retries: int = 1
    #: 重试退避基数（秒）
    backoff_base_seconds: float = 5.0
    #: APScheduler misfire 容忍（秒）
    misfire_grace_seconds: int = 300
    #: 单次运行最多处理多少条任务（安全上限）
    max_tasks_per_run: int = 10


@dataclass
class PublisherSection:
    enabled: bool = False
    verify_after_publish: bool = True
    #: 登录会话文件（相对 data/ 或绝对路径）。为空表示尚未登录，通道必然 BLOCKED。
    session_state: str = ""


@dataclass
class QualitySection:
    """V3.2 内容审核中心配置。

    关于 ``enabled`` 的默认值（决策 D-027）：
        库级默认 False，随包发布的 ``config.yaml`` 显式设为 true。
        这样既不会因为"忘了开"而在生产里静默失去审核，也不会让每一个
        只 import 配置的单元测试都被迫跑完整审核。
        **真正不可绕过的关卡是 ``content_quality.release_gate`` —— 它不看这个开关。**
    """

    enabled: bool = False
    #: 审核记录落盘目录（append-only，见 §14）
    audit_dir: str = "data/review"
    #: 是否做网络取证（可达性/发布时间/多源）。离线环境必须 false（D-026）
    network_verification: bool = False
    http_timeout_seconds: int = 8
    #: 超过 N 天视为旧闻重炒
    stale_news_days: int = 7
    similarity_fail: float = 0.85
    similarity_warn: float = 0.60
    score_pass_min: int = 90
    max_review_calls: int = 2
    max_revision_rounds: int = 2
    total_call_cap: int = 6
    #: never | high_risk | high_risk_or_low_score | always
    second_review_policy: str = "high_risk"
    require_ai_label: bool = True
    high_risk_requires_human: bool = True

    def to_review_config(self) -> Any:
        """转成 ``content_quality.ReviewConfig``（延迟导入避免循环依赖）。"""
        from content_quality.config import ReviewConfig

        return ReviewConfig(
            enabled=self.enabled,
            network_verification=self.network_verification,
            http_timeout_seconds=self.http_timeout_seconds,
            stale_news_days=self.stale_news_days,
            similarity_fail=self.similarity_fail,
            similarity_warn=self.similarity_warn,
            score_pass_min=self.score_pass_min,
            max_review_calls=self.max_review_calls,
            max_revision_rounds=self.max_revision_rounds,
            total_call_cap=self.total_call_cap,
            second_review_policy=self.second_review_policy,
            require_ai_label=self.require_ai_label,
            high_risk_requires_human=self.high_risk_requires_human,
        )


@dataclass
class NotifySection:
    """出站通知（webhook 推送）。默认关闭，且只允许 https。

    本项目**不开放任何监听端口**，也不提供无认证的远程管理入口；
    手机端只能「看」摘要，写操作（暂停/恢复）必须走有认证的通道。
    """

    enabled: bool = False
    webhook_url: str = ""
    timeout_seconds: int = 10
    #: 什么时候推：daily_summary（每日摘要）/ severe_error（严重错误）
    events: List[str] = field(default_factory=lambda: ["daily_summary"])


@dataclass
class AppConfig:
    app: AppSection = field(default_factory=AppSection)
    collector: CollectorSection = field(default_factory=CollectorSection)
    official: OfficialSection = field(default_factory=OfficialSection)
    news: NewsSection = field(default_factory=NewsSection)
    database: DatabaseSection = field(default_factory=DatabaseSection)
    queue: QueueSection = field(default_factory=QueueSection)
    limits: LimitsSection = field(default_factory=LimitsSection)
    media: MediaSection = field(default_factory=MediaSection)
    llm: LLMSection = field(default_factory=LLMSection)
    pipeline: PipelineSection = field(default_factory=PipelineSection)
    scheduler: SchedulerSection = field(default_factory=SchedulerSection)
    publisher: PublisherSection = field(default_factory=PublisherSection)
    quality: QualitySection = field(default_factory=QualitySection)
    notify: NotifySection = field(default_factory=NotifySection)
    source_file: Optional[Path] = None
    raw: Dict[str, Any] = field(default_factory=dict)

    # ---- 便捷属性 ----
    @property
    def mode(self) -> str:
        return self.app.mode

    @property
    def is_dry_run(self) -> bool:
        """默认必须是 dry_run；只有显式配置 publish 才返回 False。"""
        return self.app.mode != "publish"

    @property
    def db_path(self) -> Path:
        """数据库路径。

        V4.1.4 / P0-5：支持 ``TTAUTO_DB_PATH`` 覆盖（由 CLI ``--db`` 写入）。
        覆盖值是**显式给出**的；为空时才回落到配置文件 —— 不存在"读不到就
        默认用生产库"的静默行为，非法路径交由 ``db_guard.resolve_db_path`` 抛错。
        """
        override = str(os.environ.get("TTAUTO_DB_PATH", "") or "").strip()
        return resolve_project_path(override or self.database.path)

    @property
    def media_dir(self) -> Path:
        return resolve_project_path(self.media.dir)

    @property
    def enabled_sources(self) -> List[SourceConfig]:
        return [s for s in self.collector.sources if s.enabled]

    @property
    def enabled_official_sources(self) -> List[OfficialSourceConfig]:
        return [s for s in self.official.sources if s.enabled]

    @property
    def enabled_news_sources(self) -> List[NewsSourceConfig]:
        return [s for s in self.news.sources if s.enabled]

    def target_total(self) -> int:
        return self.limits.article_target + self.limits.micro_post_target + self.limits.video_target


def _as_output_format(value: Any) -> str:
    """D-069：pipeline.output_format。缺省/空 = article；其它非法值直接报错（不静默回退）。"""
    from ..writer import FORMAT_ARTICLE, OUTPUT_FORMATS
    if value is None or (isinstance(value, str) and not value.strip()):
        return FORMAT_ARTICLE
    if not isinstance(value, str) or value.strip().lower() not in OUTPUT_FORMATS:
        raise ConfigError(f"pipeline.output_format 只能是 {'/'.join(OUTPUT_FORMATS)}，实际：{value!r}")
    return value.strip().lower()


def _as_bool(value: Any, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    return str(value).strip().lower() in ("1", "true", "yes", "on", "y")


def _as_positive_int_strict(value: Any, default: int, *, key: str) -> int:
    """D-065：只接受正整数（``int`` 且 > 0，``bool`` / 浮点 / 字符串都不算）；缺省取 ``default``；
    其余一律 :class:`ConfigError`，不做任何宽松转换。"""
    if value is None:
        return default
    if type(value) is not int:
        raise ConfigError(f"{key} 必须是正整数，收到 {value!r}")
    if value <= 0:
        raise ConfigError(f"{key} 必须是正整数（>= 1），收到 {value}")
    return value


def _as_int(value: Any, default: int, *, minimum: Optional[int] = None) -> int:
    if value is None:
        return default
    try:
        out = int(value)
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"期望整数，收到 {value!r}") from exc
    if minimum is not None and out < minimum:
        raise ConfigError(f"取值必须 >= {minimum}，收到 {out}")
    return out


def _as_float(value: Any, default: float, *, minimum: Optional[float] = None) -> float:
    if value is None:
        return default
    try:
        out = float(value)
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"期望数字，收到 {value!r}") from exc
    if minimum is not None and out < minimum:
        raise ConfigError(f"取值必须 >= {minimum}，收到 {out}")
    return out


#: 火山方舟 ``thinking.type`` 的合法取值；空值表示请求体不传该字段。
THINKING_TYPES = ("enabled", "disabled", "auto")


def _as_thinking_type(value: Any) -> str:
    """D-048：可选思考模式。缺省 / 空 / None → 空串（不传）；非法值失败关闭。"""
    if value is None:
        return ""
    text = str(value).strip().lower()
    if not text:
        return ""
    if text not in THINKING_TYPES:
        raise ConfigError(
            f"llm.thinking_type 只允许 {', '.join(THINKING_TYPES)} 或留空，收到 {value!r}"
        )
    return text


def _as_str_list(value: Any, default: List[str]) -> List[str]:
    """把配置项规范为去重的小写字符串列表。"""
    if value is None:
        return list(default)
    if isinstance(value, str):
        items = [v.strip() for v in value.split(",")]
    elif isinstance(value, (list, tuple)):
        items = [str(v).strip() for v in value]
    else:
        raise ConfigError(f"期望字符串列表，收到 {value!r}")
    seen = set()
    out: List[str] = []
    for it in items:
        low = it.lower()
        if low and low not in seen:
            seen.add(low)
            out.append(low)
    return out or list(default)


_DAILY_TIME_RE = re.compile(r"^\s*(\d{1,2})\s*:\s*(\d{1,2})\s*$")


def parse_daily_time(value: Any, default: str = "09:00") -> Tuple[int, int]:
    """把 ``"HH:MM"`` 解析成 ``(hour, minute)``；非法取值抛 :class:`ConfigError`。"""
    text = str(value if value is not None else default).strip()
    m = _DAILY_TIME_RE.match(text)
    if not m:
        raise ConfigError(f"scheduler.daily_time 必须是 HH:MM 格式，收到 {value!r}")
    hour, minute = int(m.group(1)), int(m.group(2))
    if not (0 <= hour <= 23) or not (0 <= minute <= 59):
        raise ConfigError(f"scheduler.daily_time 取值越界：{value!r}（小时 0-23，分钟 0-59）")
    return hour, minute


def adapter_key_by_name(config: "AppConfig") -> Dict[str, str]:
    """按「实例名 → 适配器类型」建映射（用于回填历史任务缺失的 adapter_key）。

    背景（V4.1.1 缺陷 1）：可信来源按**稳定适配器类型**判断（``adapter_key``），
    而实例名（``source``）可被改名。历史任务在 ``adapter_key`` 字段引入前采集，
    payload 里没有该字段；发布/筛选时需要用本映射从实例名回填适配器类型。
    映射的权威来源是 ``config.collector.sources``，不硬编码任何实例名。
    """
    return {s.name: s.adapter for s in config.collector.sources}


DEFAULT_SOURCES = [
    SourceConfig(
        name="douyin_billboard_word",
        adapter="douyin_billboard",
        url="https://www.iesdouyin.com/web/api/v2/hotsearch/billboard/word/",
    ),
    SourceConfig(
        name="douyin_web_hot",
        adapter="douyin_web_hot",
        url="https://www.douyin.com/aweme/v1/web/hot/search/list/",
    ),
    SourceConfig(
        name="toutiao_hot_board",
        adapter="toutiao_hot_board",
        url="https://www.toutiao.com/hot-event/hot-board/?origin=toutiao_pc",
    ),
]


def _parse_sources(raw: Any) -> List[SourceConfig]:
    if raw is None:
        return [SourceConfig(**vars(s)) for s in DEFAULT_SOURCES]
    if not isinstance(raw, list):
        raise ConfigError("collector.sources 必须是列表")
    out: List[SourceConfig] = []
    seen = set()
    for i, item in enumerate(raw):
        if not isinstance(item, dict):
            raise ConfigError(f"collector.sources[{i}] 必须是字典")
        name = str(item.get("name") or "").strip()
        adapter = str(item.get("adapter") or "").strip()
        url = str(item.get("url") or "").strip()
        if not name or not adapter or not url:
            raise ConfigError(f"collector.sources[{i}] 缺少 name/adapter/url")
        if name in seen:
            raise ConfigError(f"采集源名称重复：{name}")
        seen.add(name)
        if not url.lower().startswith(("http://", "https://")):
            raise ConfigError(f"采集源 URL 必须为 http(s)：{url}")
        out.append(
            SourceConfig(
                name=name,
                adapter=adapter,
                url=url,
                enabled=_as_bool(item.get("enabled"), True),
            )
        )
    return out


DEFAULT_OFFICIAL_SOURCES = [
    OfficialSourceConfig(
        name="ccdi_scdc",
        adapter="ccdi_notice",
        url="https://www.ccdi.gov.cn/scdcn/",
        domains=("ccdi.gov.cn",),
    ),
]


def _parse_official_sources(raw: Any) -> List[OfficialSourceConfig]:
    """解析 ``official.sources``。

    这里**只做格式校验，不做域名白名单校验**——白名单校验必须发生在适配器里，
    因为那是唯一能同时看到"代码声明范围"和"配置约束"的地方。
    """
    if raw is None:
        return [OfficialSourceConfig(**vars(s)) for s in DEFAULT_OFFICIAL_SOURCES]
    if not isinstance(raw, list):
        raise ConfigError("official.sources 必须是列表")
    out: List[OfficialSourceConfig] = []
    seen = set()
    for i, item in enumerate(raw):
        if not isinstance(item, dict):
            raise ConfigError(f"official.sources[{i}] 必须是字典")
        name = str(item.get("name") or "").strip()
        adapter = str(item.get("adapter") or "").strip()
        url = str(item.get("url") or "").strip()
        if not name or not adapter or not url:
            raise ConfigError(f"official.sources[{i}] 缺少 name/adapter/url")
        if name in seen:
            raise ConfigError(f"官方来源名称重复：{name}")
        seen.add(name)
        if not url.lower().startswith("https://"):
            # 官方来源强制 https：http 会被中间人替换内容，而这里采的是"证据"
            raise ConfigError(f"官方来源 URL 必须为 https：{url}")
        domains = tuple(
            str(d).strip().lower() for d in (item.get("domains") or ()) if str(d).strip()
        )
        out.append(OfficialSourceConfig(
            name=name, adapter=adapter, url=url,
            enabled=_as_bool(item.get("enabled"), True), domains=domains,
        ))
    return out


#: ``news.sources[].adapter`` 的合法取值。**加载阶段**就校验：服务层把未知
#: 适配器一律按 RSS 去请求，拼错的名字（如 ``cctv_jsonpp``）会绕过央视入口
#: 守门（频道白名单 / robots 禁区）并真的发出请求，所以必须在这里直接报错。
#: 与 ``ttauto.collector.cctv`` 中的同名常量保持一致（有测试锁住）。
NEWS_ADAPTER_RSS = "news_rss"
NEWS_ADAPTER_CCTV_JSONP = "cctv_jsonp"
NEWS_ADAPTER_CCTV_SPORTS = "cctv_sports_list"
NEWS_ADAPTERS = frozenset({NEWS_ADAPTER_RSS, NEWS_ADAPTER_CCTV_JSONP, NEWS_ADAPTER_CCTV_SPORTS})
#: 央视 JSONP 本期获批频道（负责人 2026-11-22 04:18）
CCTV_JSONP_ALLOWED_TYPES = frozenset({"tech", "ent", "society"})
_CCTV_JSONP_URL_RE = re.compile(
    r"^https://news\.cctv\.com/2019/07/gaiban/cmsdatainterface/page/"
    r"(?P<type>[a-z]+)_1\.jsonp(?:\?[^#]*)?$")
_CCTV_SPORTS_LIST_HOST = "sports.cctv.com"


def _check_news_adapter(adapter: str, url: str, *, name: str, index: int) -> None:
    """适配器名称与央视入口地址的加载期校验；不合格直接 :class:`ConfigError`。"""
    if adapter not in NEWS_ADAPTERS:
        raise ConfigError(
            f"news.sources[{index}]（{name}）adapter 未知：{adapter!r}"
            f"（只能是 {sorted(NEWS_ADAPTERS)}）")
    if adapter == NEWS_ADAPTER_CCTV_JSONP:
        m = _CCTV_JSONP_URL_RE.match(url)
        if not m:
            raise ConfigError(
                f"news.sources[{index}]（{name}）不是央视官方 JSONP 列表地址：{url}")
        if m.group("type") not in CCTV_JSONP_ALLOWED_TYPES:
            raise ConfigError(
                f"news.sources[{index}]（{name}）JSONP 频道 {m.group('type')!r} 未获批"
                f"（只能是 {sorted(CCTV_JSONP_ALLOWED_TYPES)}）")
    elif adapter == NEWS_ADAPTER_CCTV_SPORTS:
        from urllib.parse import unquote, urlparse

        p = urlparse(url)
        if (p.scheme or "").lower() != "https" or \
                (p.hostname or "").lower() != _CCTV_SPORTS_LIST_HOST or p.username \
                or p.password or p.port:
            raise ConfigError(
                f"news.sources[{index}]（{name}）体育列表只允许 https://{_CCTV_SPORTS_LIST_HOST}：{url}")
        if "/program/" in unquote(p.path or "").lower():
            raise ConfigError(
                f"news.sources[{index}]（{name}）体育列表落入 robots 禁区 /program/：{url}")


def _parse_news_sources(raw: Any) -> List[NewsSourceConfig]:
    """解析 ``news.sources``。

    只做**格式**校验；域名白名单与正文抽取的可用性由适配器在运行时校验
    （那里同时能看到代码声明范围与配置约束）。

    V4.2-B1.2 起同时校验 ``registry``（来源准入）段，校验原则与既有风格一致：
    **配置错在启动时就报错**，不留到运行时才发现"这条其实没获批"。
    """
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ConfigError("news.sources 必须是列表")
    out: List[NewsSourceConfig] = []
    seen = set()
    for i, item in enumerate(raw):
        if not isinstance(item, dict):
            raise ConfigError(f"news.sources[{i}] 必须是字典")
        name = str(item.get("name") or "").strip()
        adapter = str(item.get("adapter") or "").strip()
        url = str(item.get("url") or "").strip()
        if not name or not adapter or not url:
            raise ConfigError(f"news.sources[{i}] 缺少 name/adapter/url")
        if name in seen:
            raise ConfigError(f"新闻来源名称重复：{name}")
        seen.add(name)
        if not url.lower().startswith(("http://", "https://")):
            # 新闻源允许 http（部分党媒站点仍为 http），但必须记录最终 URL，
            # 由适配器在跳转后复核主机名，防止 302 换站。
            raise ConfigError(f"新闻来源 URL 必须是 http(s)：{url}")
        _check_news_adapter(adapter, url, name=name, index=i)
        domains = tuple(
            str(d).strip().lower() for d in (item.get("domains") or ()) if str(d).strip())
        xpaths = tuple(
            str(x).strip() for x in (item.get("content_xpath") or ()) if str(x).strip())
        pas = str(item.get("published_at_source") or "rss_pubdate").strip().lower()
        if pas not in ("rss_pubdate", "page_meta", "none"):
            raise ConfigError(
                f"news.sources[{i}].published_at_source 非法：{pas}"
                "（只能是 rss_pubdate / page_meta / none）")
        reg = _parse_source_registry(item.get("registry"), name=name, index=i)
        out.append(NewsSourceConfig(
            name=name, adapter=adapter, url=url,
            enabled=_as_bool(item.get("enabled"), True),
            source_name=str(item.get("source_name") or "").strip(),
            domains=domains, content_xpath=xpaths, published_at_source=pas,
            **reg,
        ))
    return out


#: 来源准入的合法取值（与 ``content_quality.source_registry`` 保持一致；
#: 这里用字面量而不是 import，避免 ``ttauto.config`` 依赖 ``content_quality``）
_VALID_SOURCE_TYPES = ("state_media", "news_agency", "portal", "reprint_hub", "unknown")
_VALID_APPROVAL_STATUS = ("SOURCE_UNKNOWN", "SOURCE_KNOWN", "SOURCE_APPROVED",
                          "SOURCE_REJECTED")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _parse_source_registry(raw: Any, *, name: str, index: int) -> Dict[str, Any]:
    """解析并校验 ``news.sources[].registry``。

    | 字段 | 必须 | 校验 |
    |---|---|---|
    | ``source_type`` | 否 | 枚举外 → ``unknown``（不报错，只是失去标签） |
    | ``approval_status`` | 否 | 枚举外 → **报错**（拼错会导致"以为批了其实没批"） |
    | ``approval_basis`` | APPROVED 时必填 | 非空且 ≥10 字 |
    | ``checked_at`` | APPROVED 时必填 | ``YYYY-MM-DD`` 且不得晚于今天 |
    | ``approved_by`` | APPROVED 时必填 | 非空 |
    | ``notes`` | 否 | ≤200 字 |

    默认 ``approval_status=SOURCE_UNKNOWN``：**不写这一段就等于不获批**。
    """
    empty = {"source_type": "unknown", "approval_status": "SOURCE_UNKNOWN",
             "approval_basis": "", "checked_at": "", "approved_by": "",
             "registry_notes": ""}
    if raw is None:
        return empty
    if not isinstance(raw, dict):
        raise ConfigError(f"news.sources[{index}].registry 必须是字典")

    stype = str(raw.get("source_type") or "unknown").strip().lower()
    if stype not in _VALID_SOURCE_TYPES:
        stype = "unknown"

    status = str(raw.get("approval_status") or "SOURCE_UNKNOWN").strip().upper()
    if status not in _VALID_APPROVAL_STATUS:
        raise ConfigError(
            f"news.sources[{index}].registry.approval_status 非法：{status}"
            f"（只能是 {'/'.join(_VALID_APPROVAL_STATUS)}）")

    basis = str(raw.get("approval_basis") or "").strip()
    checked = str(raw.get("checked_at") or "").strip()
    by = str(raw.get("approved_by") or "").strip()
    notes = str(raw.get("notes") or "").strip()[:200]

    if status == "SOURCE_APPROVED":
        # 三条"必须留下签字痕迹"的检查。缺一条就不允许标记为获批——
        # 否则"随手写个 APPROVED"与"真的审过"在配置里长得一模一样。
        if len(basis) < 10:
            raise ConfigError(
                f"news.sources[{index}].registry.approval_basis 至少 10 字"
                "（必须写清基于什么批准，不允许空着或一句话了事）")
        if not _DATE_RE.match(checked):
            raise ConfigError(
                f"news.sources[{index}].registry.checked_at 必须是 YYYY-MM-DD：{checked!r}")
        from datetime import date as _date
        try:
            checked_date = _date.fromisoformat(checked)
        except ValueError as exc:
            raise ConfigError(
                f"news.sources[{index}].registry.checked_at 不是合法日期：{checked!r}") from exc
        if checked_date > shanghai_today("Asia/Shanghai"):
            raise ConfigError(
                f"news.sources[{index}].registry.checked_at 不得晚于今天：{checked}")
        if not by:
            raise ConfigError(
                f"news.sources[{index}].registry.approved_by 不能为空"
                "（必须记录谁签的字，否则无法追责）")

    return {"source_type": stype, "approval_status": status,
            "approval_basis": basis, "checked_at": checked, "approved_by": by,
            "registry_notes": notes}


def _load_dotenv(path: Path) -> None:
    """把 .env 读入环境变量（不覆盖已存在的真实环境变量）。"""
    if not path.is_file():
        return
    try:
        from dotenv import load_dotenv

        load_dotenv(path, override=False)
        return
    except Exception:  # pragma: no cover - dotenv 缺失时退化手写解析
        pass
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, val = line.partition("=")
        key = key.strip()
        val = val.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = val


def load_config(path: Optional[str | Path] = None, *, use_env: bool = True) -> AppConfig:
    """加载配置。

    - 文件不存在：使用内置默认值（仍是 dry_run），不抛错。
    - 文件存在但 YAML 非法 / 取值非法：抛 :class:`ConfigError`。
    - 环境变量可覆盖 mode / timezone / log_level / db path。
    """
    if use_env:
        _load_dotenv(ENV_FILE)

    cfg_path = Path(path) if path else CONFIG_FILE
    raw: Dict[str, Any] = {}

    if cfg_path.is_file():
        try:
            loaded = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
        except yaml.YAMLError as exc:
            raise ConfigError(f"配置文件解析失败：{cfg_path} -> {exc}") from exc
        if loaded is None:
            loaded = {}
        if not isinstance(loaded, dict):
            raise ConfigError(f"配置文件根节点必须是字典：{cfg_path}")
        raw = loaded
    elif path is not None:
        raise ConfigError(f"指定的配置文件不存在：{cfg_path}")

    app_raw = raw.get("app") or {}
    col_raw = raw.get("collector") or {}
    db_raw = raw.get("database") or {}
    q_raw = raw.get("queue") or {}
    lim_raw = raw.get("limits") or {}
    med_raw = raw.get("media") or {}
    llm_raw = raw.get("llm") or {}
    pipe_raw = raw.get("pipeline") or {}
    sch_raw = raw.get("scheduler") or {}
    pub_raw = raw.get("publisher") or {}
    qi_raw = raw.get("quality") or {}
    off_raw = raw.get("official") or {}

    for section, val in (("app", app_raw), ("collector", col_raw), ("database", db_raw),
                         ("queue", q_raw), ("limits", lim_raw), ("media", med_raw),
                         ("llm", llm_raw), ("pipeline", pipe_raw),
                         ("scheduler", sch_raw), ("publisher", pub_raw),
                         ("quality", qi_raw), ("official", off_raw)):
        if not isinstance(val, dict):
            raise ConfigError(f"配置节 {section} 必须是字典")

    # ---- app ----
    mode = str(os.environ.get("TTAUTO_MODE") or app_raw.get("mode") or "dry_run").strip().lower()
    if mode not in VALID_MODES:
        raise ConfigError(f"app.mode 必须是 {VALID_MODES} 之一，收到 {mode!r}")
    app_sec = AppSection(
        mode=mode,
        timezone=str(os.environ.get("TTAUTO_TIMEZONE") or app_raw.get("timezone") or "Asia/Shanghai"),
        log_level=str(os.environ.get("TTAUTO_LOG_LEVEL") or app_raw.get("log_level") or "INFO").upper(),
        log_dir=str(app_raw.get("log_dir") or "logs"),
    )

    # ---- collector ----
    col_sec = CollectorSection(
        timeout_seconds=_as_int(col_raw.get("timeout_seconds"), 15, minimum=1),
        max_retries=_as_int(col_raw.get("max_retries"), 3, minimum=0),
        backoff_base_seconds=_as_float(col_raw.get("backoff_base_seconds"), 1.0, minimum=0.0),
        max_items_per_source=_as_int(col_raw.get("max_items_per_source"), 100, minimum=1),
        hot_value_descending=_as_bool(col_raw.get("hot_value_descending"), True),
        sources=_parse_sources(col_raw.get("sources")),
    )

    # ---- database ----
    journal = str(db_raw.get("journal_mode") or "WAL").upper()
    if journal not in VALID_JOURNAL_MODES:
        raise ConfigError(f"database.journal_mode 非法：{journal}")
    db_sec = DatabaseSection(
        path=str(os.environ.get("TTAUTO_DB_PATH") or db_raw.get("path") or "data/tasks.db"),
        busy_timeout_ms=_as_int(db_raw.get("busy_timeout_ms"), 5000, minimum=0),
        journal_mode=journal,
    )

    # ---- queue ----
    q_sec = QueueSection(
        max_attempts=_as_int(q_raw.get("max_attempts"), 3, minimum=1),
        recover_running_to=str(q_raw.get("recover_running_to") or "READY").upper(),
        recover_publishing_to=str(q_raw.get("recover_publishing_to") or "UNKNOWN").upper(),
        requeue_max_per_task=_as_positive_int_strict(
            q_raw.get("requeue_max_per_task"), 1, key="queue.requeue_max_per_task"),
    )

    # ---- limits ----
    lim_sec = LimitsSection(
        daily_target=_as_int(lim_raw.get("daily_target"), 15, minimum=0),
        article_target=_as_int(lim_raw.get("article_target"), 10, minimum=0),
        micro_post_target=_as_int(lim_raw.get("micro_post_target"), 2, minimum=0),
        video_target=_as_int(lim_raw.get("video_target"), 5, minimum=0),
        publish_daily_cap=_as_int(lim_raw.get("publish_daily_cap"), 10, minimum=0),
    )

    # ---- media ----
    med_sec = MediaSection(
        dir=str(med_raw.get("dir") or "data/media"),
        download_enabled=_as_bool(med_raw.get("download_enabled"), False),
        default_license=str(med_raw.get("default_license") or "unknown"),
        max_file_size_mb=_as_int(med_raw.get("max_file_size_mb"), 50, minimum=1),
        allowed_image_ext=_as_str_list(
            med_raw.get("allowed_image_ext"), ["jpg", "jpeg", "png", "webp", "gif"]),
        allowed_video_ext=_as_str_list(
            med_raw.get("allowed_video_ext"), ["mp4", "mov", "webm", "mkv"]),
        require_media_for=_as_str_list(
            med_raw.get("require_media_for"), ["article", "video"]),
        ffmpeg_path=str(med_raw.get("ffmpeg_path") or "").strip(),
    )

    # ---- llm（注意：不解析、不存储任何密钥本体）----
    llm_sec = LLMSection(
        enabled=_as_bool(llm_raw.get("enabled"), True),
        provider=str(llm_raw.get("provider") or "openai_compatible"),
        base_url=str(llm_raw.get("base_url") or "").strip(),
        model=str(llm_raw.get("model") or "").strip(),
        api_key_env=str(llm_raw.get("api_key_env") or "TTAUTO_LLM_API_KEY").strip(),
        base_url_env=str(llm_raw.get("base_url_env") or "TTAUTO_LLM_BASE_URL").strip(),
        model_env=str(llm_raw.get("model_env") or "TTAUTO_LLM_MODEL").strip(),
        allow_local_model_config=_as_bool(llm_raw.get("allow_local_model_config"), True),
        local_model_config=str(
            llm_raw.get("local_model_config") or "~/.workbuddy/models.json"),
        timeout_seconds=_as_int(llm_raw.get("timeout_seconds"), 300, minimum=1),
        max_tokens=_as_int(llm_raw.get("max_tokens"), 4096, minimum=1),
        temperature=_as_float(llm_raw.get("temperature"), 0.7, minimum=0.0),
        thinking_type=_as_thinking_type(llm_raw.get("thinking_type")),
        prompt_version=str(llm_raw.get("prompt_version") or "v1"),
        forbid_unverified_specifics=_as_bool(
            llm_raw.get("forbid_unverified_specifics"), True),
    )

    # ---- pipeline ----
    pipe_sec = PipelineSection(
        require_quality_check=_as_bool(pipe_raw.get("require_quality_check"), True),
        require_rights_check=_as_bool(pipe_raw.get("require_rights_check"), True),
        require_fact_check=_as_bool(pipe_raw.get("require_fact_check"), True),
        output_format=_as_output_format(pipe_raw.get("output_format")),
    )

    # ---- scheduler ----
    daily_time = str(sch_raw.get("daily_time") or "09:00").strip()
    parse_daily_time(daily_time)          # 非法格式立刻报错
    sch_sec = SchedulerSection(
        enabled=_as_bool(sch_raw.get("enabled"), False),
        daily_time=daily_time,
        collect_on_daily=_as_bool(sch_raw.get("collect_on_daily"), True),
        collect_enabled=_as_bool(sch_raw.get("collect_enabled"), False),
        collect_interval_minutes=_as_int(
            sch_raw.get("collect_interval_minutes"), 30, minimum=1),
        max_model_calls_per_run=_as_int(
            sch_raw.get("max_model_calls_per_run"), 15, minimum=0),
        heartbeat_seconds=_as_int(sch_raw.get("heartbeat_seconds"), 15, minimum=1),
        lock_stale_seconds=_as_int(sch_raw.get("lock_stale_seconds"), 180, minimum=5),
        job_timeout_seconds=_as_int(sch_raw.get("job_timeout_seconds"), 1800, minimum=10),
        max_run_retries=_as_int(sch_raw.get("max_run_retries"), 1, minimum=0),
        backoff_base_seconds=_as_float(
            sch_raw.get("backoff_base_seconds"), 5.0, minimum=0.0),
        misfire_grace_seconds=_as_int(
            sch_raw.get("misfire_grace_seconds"), 300, minimum=0),
        max_tasks_per_run=_as_int(sch_raw.get("max_tasks_per_run"), 10, minimum=1),
    )

    # ---- publisher ----
    pub_sec = PublisherSection(
        enabled=_as_bool(pub_raw.get("enabled"), False),
        verify_after_publish=_as_bool(pub_raw.get("verify_after_publish"), True),
        session_state=str(pub_raw.get("session_state") or "").strip(),
    )

    # ---- quality（V3.2 审核中心）----
    _policy = str(qi_raw.get("second_review_policy") or "high_risk").strip().lower()
    if _policy not in ("never", "high_risk", "high_risk_or_low_score", "always"):
        raise ConfigError(
            f"quality.second_review_policy 非法：{_policy!r}，"
            "允许 never/high_risk/high_risk_or_low_score/always")
    qi_sec = QualitySection(
        enabled=_as_bool(qi_raw.get("enabled"), False),
        audit_dir=str(qi_raw.get("audit_dir") or "data/review"),
        network_verification=_as_bool(qi_raw.get("network_verification"), False),
        http_timeout_seconds=_as_int(qi_raw.get("http_timeout_seconds"), 8, minimum=1),
        stale_news_days=_as_int(qi_raw.get("stale_news_days"), 7, minimum=1),
        similarity_fail=_as_float(qi_raw.get("similarity_fail"), 0.85, minimum=0.0),
        similarity_warn=_as_float(qi_raw.get("similarity_warn"), 0.60, minimum=0.0),
        score_pass_min=_as_int(qi_raw.get("score_pass_min"), 90, minimum=90),
        max_review_calls=_as_int(qi_raw.get("max_review_calls"), 2, minimum=0),
        max_revision_rounds=_as_int(qi_raw.get("max_revision_rounds"), 2, minimum=0),
        total_call_cap=_as_int(qi_raw.get("total_call_cap"), 6, minimum=0),
        second_review_policy=_policy,
        require_ai_label=_as_bool(qi_raw.get("require_ai_label"), True),
        high_risk_requires_human=_as_bool(qi_raw.get("high_risk_requires_human"), True),
    )

    # ---- notify（出站推送，默认关闭）----
    ntf_raw = raw.get("notify") or {}
    ntf_sec = NotifySection(
        enabled=_as_bool(ntf_raw.get("enabled"), False),
        webhook_url=str(ntf_raw.get("webhook_url") or "").strip(),
        timeout_seconds=_as_int(ntf_raw.get("timeout_seconds"), 10, minimum=1),
        events=_as_str_list(ntf_raw.get("events"), ["daily_summary"]),
    )

    # ---- official（V4.1.3 官方通报来源）----
    off_sec = OfficialSection(
        enabled=_as_bool(off_raw.get("enabled"), True),
        max_items_per_source=_as_int(
            off_raw.get("max_items_per_source"), 30, minimum=1),
        max_detail_fetch=_as_int(off_raw.get("max_detail_fetch"), 15, minimum=0),
        sources=_parse_official_sources(off_raw.get("sources")),
    )

    # ---- news（V4.2-B1 公开新闻正文来源）----
    news_raw = raw.get("news") or {}
    news_sec = NewsSection(
        enabled=_as_bool(news_raw.get("enabled"), True),
        max_items_per_source=_as_int(
            news_raw.get("max_items_per_source"), 10, minimum=1),
        min_interval_seconds=float(
            news_raw.get("min_interval_seconds", 1.5) or 0.0),
        min_content_length=_as_int(
            news_raw.get("min_content_length"), 120, minimum=1),
        store_raw_html=_as_bool(news_raw.get("store_raw_html"), False),
        registry_enabled=_as_bool(news_raw.get("registry_enabled"), True),
        sources=_parse_news_sources(news_raw.get("sources")),
    )

    return AppConfig(
        app=app_sec,
        collector=col_sec,
        official=off_sec,
        news=news_sec,
        database=db_sec,
        queue=q_sec,
        limits=lim_sec,
        media=med_sec,
        llm=llm_sec,
        pipeline=pipe_sec,
        scheduler=sch_sec,
        publisher=pub_sec,
        quality=qi_sec,
        notify=ntf_sec,
        source_file=cfg_path if cfg_path.is_file() else None,
        raw=raw,
    )
