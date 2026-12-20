# 公开代码副本提醒

> 此分支来自用户原私有仓库的**筛选快照**；已排除部分测试文件、原始新闻快照、生产数据及历史资料；无法在此复现完整私有仓库的所有测试。真实平台发布、结算与30天稳定运行仍未验收。参见 `PUBLIC_COPY_NOTICE.md`。

# 今日头条自动化 V2

开发接续请先读 [AGENTS.md](AGENTS.md) 和 [当前接续点](docs/DEVELOPMENT_TASKS_V2.md#当前接续点)。

**开发状态 · 2026-12-18**　已完成一篇历史体育微头条的离线全链路回放（模型替身，真实审核、复核和导出），并验证本地账单复盘。第147轮可用人工核对的作品ID把草稿版本与同任务成本关联；第148轮接通本地预算账单与历史任务版本的期间成本归集，未结算或日期未知时不报完整利润。第149轮将既有隔离预算适配器接入实际微头条生成与必要独立复审流水线，验证预算阻断、重启去重及规则修订零额外模型调用。第150轮实现独立、默认不执行的授权单篇真实模型试跑命令；仅通过离线拦截HTTP验证，实际供应商未调用。第151轮新增单条央视体育隔离采集入口；本轮获准列表 GET 实际遇 DNS 失败，未取得正文或入库候选。第153轮在 GitHub Actions 实际完成锁定依赖安装及央视体育单条 HTTP 采集；正文75字低于120字门槛，候选0，模型0、发布0，云环境通过而业务验收未通过。缺少真实平台数据时只输出声明结果。发布器仍拒绝外发，尚无真实发文、自动结算回流和连续运营的验收证据。

[第153轮真实云端验收](docs/ITERATION_153_CLOUD_ACCEPTANCE.md) · [第152轮调度总量约束](docs/ITERATION_152_DAILY_GENERATION_CAP.md) · [第151轮单条采集与网络验收](docs/ITERATION_151_SINGLE_SPORTS_COLLECTION.md) · [第150轮单篇模型试跑入口](docs/ITERATION_150_SINGLE_MODEL_TRIAL.md) · [第149轮流水线预算接入](docs/ITERATION_149_TASK_BUDGET_PIPELINE.md) · [第148轮账单费用归集](docs/ITERATION_148_SPEND_COST_IMPORT.md) · [第147轮渠道与任务成本关联](docs/ITERATION_147_WORK_ATTRIBUTION.md) · [第146轮实测](docs/ITERATION_146_SPORTS_REPLAY.md) · [第145轮复核与操作说明](docs/ITERATION_145_BUSINESS_FLOW.md) · [开发台账](docs/DEVELOPMENT_TASKS_V2.md) · [正式总纲](docs/PROJECT_CHARTER_V2.md)

默认关闭调度和发布。配置每日生成目标 15，分项为文章 10、微头条 2、视频 5，合计 17；第152轮正常锁定调度按有效总量15限制新生成准入，分项缺额独立保留，手动及全系统预算仍待验收。真实发布上限为 10，不代表已授权或实际产量。下方旧版操作记录仅供追溯。

## 关键原则

- 默认 `dry_run`，未经验证不得批量真实发布。
- 不绕过登录验证 / 验证码 / 付费限制 / 平台访问限制。
- 授权不明的图片和视频**不得自动发布**，只记录来源与失败原因。
- 不伪造采集、测试或发布结果；未验证的标记 `NOT_VERIFIED` / `BLOCKED`。
- 日志中禁止输出密码、Cookie、Token 等敏感凭证；配置文件不含凭证（走 `.env`）。

## 运行环境

| 项 | 值 |
|---|---|
| 系统 | Windows 10 (10.0.19045) |
| 解释器 | `C:\Users\<USER>\.workbuddy\binaries\python\envs\default\Scripts\python.exe` (Python 3.13.14) |
| 依赖清单 | `requirements.txt`（取自该 venv 实测版本） |
| FFmpeg | 未安装（视频阶段阻塞项，见 `reports/PHASE1_ENVIRONMENT_REPORT.md`） |

## 目录结构

```
ttauto/                 应用包（放在包内可避免顶层 queue/ 遮蔽标准库 queue）
├── paths.py            项目路径常量
├── timeutil.py         统一时间格式（ISO 8601 + 显式时区）
├── logging_setup.py    统一日志格式
├── config/             配置加载与校验（config.yaml + .env 分离）
├── collector/          热点采集：HTTP 层 / 3 个适配器 / 去重 / 服务
├── media/              素材管理：登记表 / 文件校验 / 授权闸门 / 归档
├── writer/             文案生成：真实模型适配器 + 生成服务 + Mock 替身
├── validator/          事实核验 / 文本质量 / 素材授权 / 重复 / 元数据闸门
├── pipeline/           内容流水线：选题→生成→校验→素材→READY（复用队列状态机）
├── publisher/          dry_run 发布器 + 头条发布器（未验证即拒绝）
├── queue/              SQLite 持久化任务队列（状态机 + 去重 + 断点恢复）
├── scheduler/          定时调度：配额模型 / 实例锁 / 每日运行器 / APScheduler 守护
├── reports/            采集/生成/调度运行报告、当日日报与状态报告
└── cli.py              命令行入口
tests/                  自动化测试（340 项：338 passed / 2 skipped）
main.py                 入口脚本
config.yaml             主配置（默认 dry_run，无凭证）
.env.example            环境变量模板
```

## 零费用离线演示

使用随仓库提供的虚构样本，无需登录、密钥或联网。结果按分显示，作品余额 109 分，扣除未分摊成本后账号净额 100 分。真实数据须另行核实。

```sh
python -m ttauto.operations_csv docs/examples/traffic_demo.csv docs/examples/ledger_demo.csv --account demo --start 2026-12-15 --end 2026-12-15 --revenue-evidence demo-r --cost-evidence demo-c
```

后续命令涉及数据库、模型或网络，仅在独立且已获授权的环境执行。`dry_run` 仍可能发生模型费用。操作前请阅读[本轮变更和退出码](docs/ITERATION_145_BUSINESS_FLOW.md)。

## AI 模型配置

`config.yaml` 的 `llm` 段**只写环境变量名，不写密钥**。解析优先级：
环境变量 > 本机 `~/.workbuddy/models.json`（只读）。

```bat
set TTAUTO_LLM_BASE_URL=https://api.deepseek.com/chat/completions
set TTAUTO_LLM_MODEL=deepseek-v4-pro
set TTAUTO_LLM_API_KEY=<你的密钥>
```

密钥永不写入项目文件与日志：报告/日志中统一显示为 `<redacted len=N>`。

## CLI 命令

| 命令 | 说明 |
|---|---|
| `check [--network]` | 环境与依赖自检；`--network` 额外探测各数据源连通性 |
| `init` | 创建 data/logs/reports 目录、初始化数据库、执行中断恢复（幂等） |
| `test [--live] [--all] [-k EXPR]` | 运行自动化测试；默认离线，`--live` 只跑真实网络用例 |
| `run [--source NAME] [--no-enqueue]` | 执行一次热点采集，解析去重后写入队列 |
| `generate [--type T] [--per-type N] [--eligible-only]` | 用真实模型生成文案并推进队列（dry_run，不发布） |
| `assets [--json] [--limit N]` | 查看素材登记状态 |
| `asset-import --source-url U --media-type T [--file F] [--rights R]` | 登记一份素材（本地文件或仅链接） |
| `status [--json]` | 查看任务队列状态统计 |
| `report [--latest]` | 生成状态报告 / 打印最近一次采集或生成报告 |
| `scheduler status [--json]` | 查看调度状态、当日计划与配额完成情况 |
| `scheduler run-once --mode dry_run [--type T] [--max-calls N] [--max-tasks N]` | 手动跑一次受控闭环（不发布） |
| `scheduler start [--foreground] [--force]` | 启动定时调度（默认后台） |
| `scheduler stop [--timeout N]` | 请求停止，超时后回收进程 |
| `export [--out DIR] [--type T] [--limit N]` | 复核 READY 后分批导出本地草稿，未通过项仅记录原因。无导出时返回 1 |
| `channels [--json] [--write-report]` | 逐体裁核验发布通道（纯本地静态核验，不发请求） |
| `digest [--markdown] [--out F] [--push] [--json]` | 一屏运营摘要（只读；`--push` 才推送，默认关闭） |

> 三条安全默认：`app.mode=dry_run`、`publisher.enabled=false`、通知默认关闭。
> 真实发布数只认平台回执；`READY` **不等于**已发布。

## 定时调度（阶段 3.5）

调度器默认关闭。授权启用后按计划执行采集 → 去重 → 筛选 → AI 文案 → 事实/质量校验 → 素材检查 →
落库 → 出报告。**本阶段只跑 `dry_run`，真实发布恒为 0。**

### Windows 启动 / 查看 / 停止

```bat
:: 启动（后台，脱离当前窗口；日志追加到 logs\scheduler.log）
python main.py scheduler start

:: 前台运行（Ctrl+C 退出，便于盯着日志调试）
python main.py scheduler start --foreground

:: 查看状态：是否在跑、pid、心跳、下次执行时刻、当日配额完成度
python main.py scheduler status
python main.py scheduler status --json

:: 停止（默认先请求优雅退出，超时后回收进程）
python main.py scheduler stop
```

其它要点：

- **同一时间只允许一个实例**：锁记录在 SQLite 的 `scheduler_state` 表里，
  含 owner / pid / 心跳时间。第二个实例启动会被拒绝；确实要接管时加 `--force`。
  被接管的一方在下次心跳时发现锁已易主，会**主动退出且不清理别人的锁**。
- **看日志**：`logs\scheduler.log`（启动横幅、APScheduler 的异常与任务日志）；
  业务日志在同目录 `ttauto-YYYY-MM-DD.log`。
- **计划时间时区**：`config.yaml` 的 `scheduler.daily_time` + `app.timezone`
  （默认 `09:00` / `Asia/Shanghai`）。
- **改了提示词要同步改版本号**：`config.yaml` 的 `llm.prompt_version` 决定任务记录里
  的版本标记，两者不一致会有测试直接报错。

### 调度相关配置

```yaml
scheduler:
  enabled: false            # 是否随程序启动（手动 start 不受此开关限制）
  daily_time: "09:00"       # 每日执行时刻（Asia/Shanghai）
  collect_on_daily: true    # 每日那次是否先采集
  collect_enabled: false    # 是否额外高频采集
  collect_interval_minutes: 30
  max_model_calls_per_run: 5   # 单次运行模型调用硬上限
  max_tasks_per_run: 10
  heartbeat_seconds: 15
  lock_stale_seconds: 180
  job_timeout_seconds: 1800
  max_run_retries: 1
  backoff_base_seconds: 5.0
```


## 任务队列状态机

```
COLLECTED → SELECTED → CONTENT_GENERATED → QUALITY_PASSED → READY
READY → RUNNING → PUBLISHING → PUBLISHED
RUNNING → READY | FAILED | BLOCKED | UNKNOWN
PUBLISHING → PUBLISHED | FAILED | UNKNOWN
FAILED → READY | BLOCKED        BLOCKED → READY
```

硬约束：只有 `PUBLISHING → PUBLISHED` 能到达 PUBLISHED；
`UNKNOWN` 无自动出边，必须人工确认（`confirm_unknown=True`）才能回到 READY。

## 数据源（阶段 1 实测可用，均为公开只读接口）

| 名称 | 接口 | 实测 |
|---|---|---|
| 抖音热搜榜 | `iesdouyin.com/web/api/v2/hotsearch/billboard/word/` | 200，50 条，含 `hot_value` |
| 抖音 web 热榜 | `douyin.com/aweme/v1/web/hot/search/list/` | 200，48 条，含封面/视频数 |
| 头条热榜 | `toutiao.com/hot-event/hot-board/` | 200，50 条，含 `HotValue` |

字段映射全部依据实测样本（`.workbuddy/_samples/`），未使用任何臆测字段。

## 文档

- `PROJECT_STATUS.md` — 当前状态、就绪度、阻塞项与未实现清单
- `TASKS.md` — 分阶段任务清单
- `DECISIONS.md` — 技术决策记录（D-001 ~ D-024）
- `CHANGELOG.md` — 变更历史
- `RUNBOOK.md` — **运维手册**（日常命令、故障排查、验收脚本、备份）
- `reports/ENVIRONMENT_REPORT.md` — 最新环境基线（含 FFmpeg 结论）
- `reports/CAPABILITY_MATRIX.md` — 能力矩阵（VERIFIED / BLOCKED / NOT_VERIFIED / NEEDS_HUMAN）
- `reports/TEST_REPORT.md` — 全量回归结果
- `reports/RELEASE_REPORT.md` — 可交付范围与安全不变量
- `reports/DAILY_OPERATION_REPORT.md` — 当日运营数据与统计口径
- `reports/PUBLISH_CHANNELS.md` — 三类发布通道核验结果
- `reports/V331_FINAL_CLOSEOUT.md` — **V3.3.1 最终封版报告**（A–J 十节）
- `reports/V331_FINAL_ACCEPTANCE.md` — V3.3.1 最终验收报告（含十问回答）
- `reports/V331_OPEN_BLOCKERS.md` — V3.3.1 未关闭业务阻断事项（12 项）
- `reports/V331_TASK_CLOSURE_REGISTER.md` / `V331_TASK21_CROSS_TERMINAL_REVIEW.md` / `V331_TASK33_CLOSURE_REVIEW.md` — 结项登记与历史任务复核
- `reports/` 其余文件 — 历史采集/生成/调度运行报告（保留不改）
- `.agents/skills/ttauto-daily-prep/SKILL.md` — 项目专用 Agent Skill（安全备稿与审核）
- `docs/THIRD_PARTY_SKILL_REVIEW.md` — GitHub 今日头条相关技能的适配评估
- `ops/README.md` — 7:30 备稿脚本副本、短产出失败码与晋级约束

## 历史进度（以页首的 V2 台账为准）

- **阶段 1（环境盘点）已完成**
- **阶段 2（骨架 + 队列 + 采集器）已完成**：真实采集 148 条 → 去重 98 条入队
- **阶段 3（AI 文案生成 + 素材管理）已完成**：真实模型 `deepseek-v4-pro` 生成三类文案
- **阶段 3.5（定时调度 + dry_run 自动闭环）已完成**：调度器启停/心跳/单实例互斥、
  缺口驱动的每日配额、模型调用预算、素材授权闸门、运行报告与日报
- **阶段 3.6（口径修复 + 配额硬上限 + 素材/FFmpeg + 通道核验）已完成**：
  - 日报统计口径拆成 5 个独立指标（模型失败 / 生成成功 / 质量拦截 / 素材阻塞 / 可发布 / 真实发布），
    并修复了「库里有 2 条 FAILED、日报写生成失败 0」的定义缺陷；
  - 每日**真实发布硬上限**（默认 10，全体裁共用）由 `publish_ledger` + 事务 + 唯一索引保证；
  - FFmpeg 7.1 可用（`imageio-ffmpeg`），视频从 `DEFERRED` 升级为真解析后 `VERIFIED`；
  - 三类发布通道分别核验，结论 `NEEDS_HUMAN`（无登录会话），真实发布数 0；
  - 新增草稿导出 / 通道核验 / 运营摘要三条命令；
  - 全量测试 **403 项：401 passed / 0 failed / 2 skipped**
- 阶段 4（真实发布）待用户确认 B-002（发布通道登录授权）/ B-003（素材授权来源）后开始
- **V3.3.1 已封版（2026-11-01）**：工程状态 `ENGINEERING_CLOSED`，真实业务状态 `NOT_READY`；
  全量测试 532 passed；安全边界未破（`dry_run`/发布器关闭/调度器关闭/真实发布 0）。
  业务阻断 12 项见 `reports/V331_OPEN_BLOCKERS.md`，**暂不可试运行**。
