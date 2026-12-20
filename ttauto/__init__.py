"""抖音热点采集 + 今日头条自动更新系统。

模块划分（见 PROJECT_STATUS.md / DECISIONS.md）：
    config     配置加载与校验
    collector  热点采集（多源适配器）
    media      素材归档（阶段 3/4）
    writer     文案生成（阶段 3）
    validator  内容 / 去重 / 素材授权校验
    publisher  发布适配器（阶段 4，默认 dry_run）
    queue      SQLite 持久化任务队列
    scheduler  每日任务调度
    reports    运行日志与日报

设计说明：所有子模块都放在 `ttauto` 包内部，避免顶层 `queue` 目录
遮蔽 Python 标准库 `queue` 模块（见 DECISIONS.md D-006）。
"""

__version__ = "0.2.0"
__all__ = ["__version__"]
