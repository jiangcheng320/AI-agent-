# 阶段0基线审计（2026-12-15）

基线：0dcb8a433841cf4436721503bf105514b95b5300；原仓库 a2094cb。372个文件复制时全部核对哈希与模式；332个Python文件、164个tests/test_*.py文件、33个content_quality模块。历史运行快照2个未复制。
当前检查方式：GitHub只读树与源码审查；尚未检出完整仓库在独立运行环境执行全量测试。

|发现|证据|风险/处理|
|---|---|---|
|配置目标15，分项10+2+5=17|config.yaml、ttauto/scheduler/quota.py|分项与总量口径冲突；备稿编排器目标5另行硬编码；统一目标模型而非擅自提高产量|
|发布器占位|ttauto/publisher/__init__.py|publish始终抛异常；真实授权及回执验收前不开放|
|12月4日仅1/5合格稿|ops/README.md|历史一次运行；12月5日修复退出码的候选尚未晋级，不代表产率提升|
|成本账本异常读为空|ops/hooks/capture_api.py|可能失去成本历史；失败关闭、持久化和实账优先|
|固定路径与已有输出目录拒绝|ops/daily_prepare.sh|迁移、断点恢复需要验收|
|缺省TTS未配置|ttauto/media/producer.py|真实视频生产未完成|
|经营闭环缺口|ttauto/reports/generator.py、content_quality/quality_metrics.py|现有主要是流程质量报表；真实作品收益及策略反馈尚待建设|
|未发现CI工作流|基线文件树|先设计离线验收；未经预算授权不启动可能收费的CI|
|历史文档报告目录未入开发树|README.md、PROJECT_STATUS.md|历史报告描述不能替代本次实际全量验证|
|选题排序分裂|content_quality/hot_selector.py、ops/hooks/pick_candidates.py|统一经营评分与硬合规过滤|

下一步：解决独立完整检出及测试；可优先对成本账本失败关闭做独立离线回归，原运维路径保护不变。当前不启动真实采集/模型/发布/调度；无生产升级。
