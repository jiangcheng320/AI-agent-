# RUNBOOK — 日常运维手册

> 最后更新：2026-10-25
> 所有命令都在项目根目录 `D:\程序\2026-10-11-18-52-41` 下执行。

## 0. 解释器（最容易踩的坑）

必须用项目自己的解释器，系统 `python` 缺 `PyYAML` 会直接报错：

```powershell
$PY = "C:\Users\<USER>\.workbuddy\binaries\python\envs\default\Scripts\python.exe"
& $PY main.py check
```

## 1. 每天要看的三件事（手机也能看）

```bash
python main.py digest            # 一屏摘要：产量/拦截/发布/异常/下一步
python main.py scheduler status  # 调度是否在跑、下次什么时候跑、配额完成情况
python main.py assets            # 素材授权状态与阻塞原因
```

`digest` 不联网、不改状态；加 `--push` 才会往配置的 webhook 发一次推送。

## 2. 首次/换机初始化

```bash
python main.py init        # 建目录 + 建表（幂等）
python main.py check       # 环境自检，确认 FFmpeg/依赖/数据库都 READY
```

## 3. 日常运行

### 3.1 手动跑一轮（推荐先在白天手动跑通）

```bash
python main.py run                       # 采集热点入队
python main.py generate --per-type 1     # 每类生成 1 条（会真实调用模型）
python main.py scheduler status          # 看配额完成情况
```

### 3.2 常驻定时

```bash
python main.py scheduler start           # 后台启动（单实例，重复启动会被拒）
python main.py scheduler status          # 看 RUNNING / 心跳 / 下次执行
python main.py scheduler stop            # 优雅退出并释放锁
```

- 计划时刻由 `config.yaml` 的 `scheduler.daily_time` 决定（默认 `09:00`，时区 `Asia/Shanghai`）。
- **不 `start` 就不会自动跑**（`scheduler.enabled=false` 是刻意的）。
- 只有一个生产入口。**不要**同时挂 Windows 任务计划 + 本进程，避免两套调度打架。

### 3.3 用 Windows 任务计划实现「开机自动跑」（可选）

1. 任务计划程序 → 创建任务（**不要**选「不管用户是否登录都运行」的高权限模式）；
2. 操作：程序 `C:\Users\<USER>\.workbuddy\binaries\python\envs\default\Scripts\python.exe`，
   参数 `main.py scheduler start`，起始于 `D:\程序\2026-10-11-18-52-41`；
3. 触发器：登录时 / 每天 08:55；
4. **不要**让任务计划再跑一份 `scheduler start` 之外的守护逻辑。

> 本手册不替你注册任何计划任务；需要时请手动创建，或明确授权我再加。

## 4. 出草稿人工发布（发布通道未解锁时的唯一正确路径）

```bash
python main.py export --limit 5              # 导出全部体裁
python main.py export --type micro_post      # 只导微头条
```

产物在 `reports/drafts/`：每篇 Markdown 带草稿横幅、来源、生成时间、提示词版本，
`index.md` 是清单。**这些是草稿文件，没有提交到任何平台，真实发布数仍为 0。**

## 5. 素材

```bash
python main.py assets                        # 看权益状态 + 阻塞原因
python main.py asset-import --help           # 登记素材（授权依据必填才能放行）
```

- `rights=unknown` = 能访问到但**没有转载许可** → 只登记来源、不下载、不发布。
- 要放行：`--rights licensed --evidence "授权书/CC BY 链接/购买凭证"`。
- 视频会自动做 FFmpeg 深度校验（时长/分辨率/编码），通过才是 `VERIFIED`；
  没有 FFmpeg 时状态是 `DEFERRED`（不会假装校验过）。

## 6. 发布通道

```bash
python main.py channels                      # 三类通道分别看状态与阻塞原因
python main.py channels --write-report       # 写到 reports/PUBLISH_CHANNELS.md
```

解锁顺序（必须人工）：

1. 浏览器手动登录头条号创作者后台，确认账号有对应权限；
2. 导出登录态到 `data/toutiao_session.json`；
3. 明确授权「允许对 1 条做真实发布演练」；
4. 演练时记录：发布类型、账号、当日上限、失败重试方式、结果核验方式，保存平台回执。

**在此之前不要打开 `publisher.enabled`。** 打开前也要先确认 `limits.publish_daily_cap` 是你想要的值。

## 7. 测试

```bash
python -m pytest tests/ -o addopts="" --tb=short     # 全量（务必带 -o addopts=""）
python -m pytest tests/ -k "publish or quota"        # 只跑关键域
python scripts/accept_media.py                       # 素材 + FFmpeg 真实验收
```

> 坑：`pytest.ini` 里已有 `-q`，你再加一个 `-q` 会变成 `-qq`，**汇总行会被吞掉**。

## 8. 验收脚本

| 脚本 | 用途 | 在哪跑 |
| --- | --- | --- |
| `scripts/accept_media.py` | 素材权益闸门 + FFmpeg 深度校验 | 任意，临时目录里跑 |
| `scripts/accept_cross_terminal.ps1` | 跨终端进程存活 + 心跳 + 锁释放 | **真实 PowerShell 窗口**（沙箱里跑会误判） |

跨终端脚本用法：

```powershell
powershell -ExecutionPolicy Bypass -File scripts\accept_cross_terminal.ps1
```

## 9. 故障排查

| 现象 | 检查 | 处理 |
| --- | --- | --- |
| `ModuleNotFoundError: yaml` | 用的哪个 python | 换成 §0 的解释器 |
| `已有调度实例在运行` | `scheduler status` 看 owner/心跳 | 真在跑就别起第二个；心跳过期会自动判定锁失效 |
| 任务卡在 `UNKNOWN` | `digest` / `scheduler status` 的「待核实」 | **先去平台核对是否已发布**，确认后再 `update_status(..., confirm_unknown=True)` |
| 发布数一直是 0 | `main.py channels` | 通道未解锁属正常；走 `export` 出草稿 |
| 文章一直进不了 READY | `main.py assets` | 缺授权素材；补素材或改成无图方案 |
| 模型调用失败 | `digest` 的「模型调用失败」>0 | 检查密钥/网络/额度；失败不会计入质量拦截 |
| 视频状态全是 DEFERRED | `main.py check` 的 FFmpeg 行 | 装 FFmpeg 或填 `media.ffmpeg_path` |

## 10. 日志与报告位置

| 路径 | 内容 |
| --- | --- |
| `logs/ttauto-YYYY-MM-DD.log` | 运行日志（不含密钥） |
| `logs/scheduler.log` | 守护进程日志 |
| `reports/daily-YYYY-MM-DD.*` | 日报（md + json） |
| `reports/scheduler-*.md\|.json` | 单次运行报告 |
| `reports/drafts/` | 导出的草稿 |
| `reports/DIGEST.md` | 最新摘要 |
| `reports/PUBLISH_CHANNELS.md` | 发布通道核验 |

## 11. 备份

```powershell
Copy-Item data\tasks.db "data\backup\tasks-$(Get-Date -f yyyyMMdd-HHmm).db"
```

`data/tasks.db` 是唯一权威数据源（任务 + 素材 + 发布台账 + 调度状态）。
`logs/` 和 `reports/` 是证据，可以归档但**不要删**——历史结论要靠它们追溯。

---

# 12. V3.2 审核中心怎么用

## 12.1 四个只读命令（都不改任务状态）

```bash
# 跑完整审核（9 检查 + 评分 + 审计），只打印结论
python -m ttauto.cli cq review 03dbc430
python -m ttauto.cli cq review 03dbc430 --json

# 发布前必跑：重新执行放行闸门，不采信数据库里的 READY
python -m ttauto.cli cq gate 03dbc430

# 审计统计（多少条、通过/拒绝分布）
python -m ttauto.cli cq audit

# 合规规则库清单（版本 / 生效日期 / 处置）
python -m ttauto.cli cq rules

# §16 每日质量日报（15 项指标）
python -m ttauto.cli cq daily                    # 今天
python -m ttauto.cli cq daily --day 2026-11-01 --write   # 指定日并落盘
```

`task_id` 可只写前 8 位。

## 12.2 审核结论怎么读

| 结论 | 含义 | 该做什么 |
|---|---|---|
| `PASS` | 全部检查通过且分数达标 | 可进入放行流程（仍需 `cq gate`） |
| `REJECT` | 内容本身不合格 | 看 `拦截原因`，改内容 |
| `NEEDS_HUMAN` | 拿不准 / 高风险 / 改不动 | 人工判断，不要绕过 |
| `BLOCKED` | **审核没做完**（规则库/审计/第二模型不可用） | 修环境，不要改内容 |
| `REVISE` | 需要修改 | 一般会自动化，停在 REVISE 说明改不了 |

**`REJECT` 和 `BLOCKED` 不是一回事**：前者是内容问题，后者是能力问题。
搞错方向会做无用功。

## 12.3 审计记录在哪

```
data/review/<content_id>/v<NNN>-<时间戳>-<sha前6>.json   ← 每次审核一个文件，只增不改
data/review/index.jsonl                                  ← 追加索引
```

同一条内容审 N 次就有 N 个文件。想追"为什么被拒"直接读目录。
**不要手动编辑这些文件**，它们是证据。

## 12.4 常见问题

| 现象 | 先查 | 处置 |
|---|---|---|
| article 一直 REJECT | `cq review` 的 `MEDIA_IMAGE_MISSING` | 素材库 5 条全是 `rights=unknown`，需补授权素材（B-003） |
| 全是 `TOPIC_STALE` | 选题的 `collected_at` | 采集距今 >7 天，属旧闻重炒，属正常拦截 |
| `SECOND_REVIEW_UNAVAILABLE` | `second_reviewer` 是否为 None | 配第二模型（B-008）；或人工完成复审 |
| `SOURCE_NETWORK_UNVERIFIED` 一堆 | `quality.network_verification` | dry_run 下是 minor 可忽略；**publish 模式下是阻断** |
| `MEDIA_VIDEO_NOT_PROBED` | FFmpeg | 装 FFmpeg 或填 `media.ffmpeg_path`（B-001） |
| `POLICY_RULESET_UNAVAILABLE` | `cq rules` 能不能列出 | 规则库损坏，审核会整体 BLOCKED，需修代码 |
| `AUDIT_WRITE_FAILED` | `data/review` 目录权限 | 目录不可写，全部审核会 BLOCKED |

## 12.5 改了内容之后

内容一改，SHA-256 就变，**旧审核记录自动失效**。必须重跑：

```bash
python -m ttauto.cli cq review <task_id>
python -m ttauto.cli cq gate <task_id>
```

`cq gate` 会用当前内容哈希去查匹配记录，查不到就是拒绝 —— 这是设计如此，
不是 bug。
