# 今日头条 V2 公开移交副本（筛选版）

源仓库：私有 jiangcheng320/gpt-toutiao-automation-v2
源版本：c3af66837dbe15cd30cfcde0eda115134a9b806f（2026-12-19 UTC）
目标仓库：公开 jiangcheng320/AI-agent-；默认 main 与 toutiao-v2-public 分支均提供同一份筛选副本。原目标仓库在复制前为空仓库。

已复制：主要 Python 程序、运维与开发脚本、一般配置模板、项目说明、总纲、任务台账及大部分测试 Python 文件。仅复制文件内容，不复制私有 Git 历史。

**有意未公开：** 原始新闻抓取快照、第三方网页全文与HTML、运行/账号数据、密钥、私有仓库决策历史汇编、旧迭代记录全集、GitHub Actions工作流；因此这是筛选副本，不是完整镜像。部分测试因依赖缺失原始素材而会跳过/失败，不能冒充原仓库的测试成绩。

**安全剔除测试文件：**
- tests/test_budgeted_model_client.py
- tests/test_model_client.py
- tests/test_p5_d055_exception_chain.py
- tests/test_p5_d056_traceback_locals.py
- tests/test_p5_d052_vision.py 至 tests/test_p5_d054_exception_redaction.py 区间的九个文件（GitHub 安全规则拒绝了其整体公开提交；未逐文件认定是否真实密钥）。

**运行边界：** 不允许仅因副本公开就自动登录平台、调用付费模型、发布内容或写入生产库；需要用户另行明确授权。近期原私有仓库的主要缺口包括 Linux 隔离验收、真实发布回执、原始经营数据、收益结算和30天稳定运行。

这个公开分支用于 WorkBuddy 看代码、评估、在本地隔离环境运行与迭代。公开可读不等于第三方自动获得重分发许可。禁止将任何真实密码、token、账号Cookie、私密数据或付费凭据提交回公开分支。
