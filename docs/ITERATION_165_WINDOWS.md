# 第165轮 Windows 两组非联网测试通过

2026-12-19，S0-02 / S0-03 / S1-03。代码 b40d47cb7e5a82b76b651ec9da683df61c28cbec。Windows Python 3.13.17，锁定直接依赖。两组在各自临时目录和测试角色运行，环境与[第161轮](ITERATION_161_WINDOWS.md)一致。未验收 Linux、系统级网络隔离或真实平台。

|范围|选中主用例|通过|失败|错误|跳过|另通过子测试|退出码|
|---|---:|---:|---:|---:|---:|---:|---:|
|tests，另排除4项|28393|28265|0|0|128|157|0|
|ops|556|529|0|0|27|363|0|
|合计|28949|28794|0|0|155|520|0|

```powershell
.venv\Scripts\python -B -m pytest tests --ignore=tests/test_live_sources.py -p no:cacheprovider -m "not live" -ra --tb=short --junitxml=data/full165.xml
.venv\Scripts\python -B -m pytest ops -p no:cacheprovider -m "not live" -ra --tb=short --junitxml=data/ops165.xml
```

按 JUnit 的 classname、name 和出现次数比对第161轮。两套跳过清单均无增减，原先通过的记录全部保留。主组新增11条通过记录，含原失败 test_s9_select_commit_only_commits_approved_tasks。故障库隔离保护仍保留。详见[跳过清单及 XML 哈希](ITERATION_165_RESULTS.md)。跳过主要涉及视频、音频工具、平台权限、既存密钥和样本条件。

[第156轮真实体育样本](ITERATION_156_LOCAL_DRAFT.md)仍为单篇历史导出。第162至164轮新增额度、改稿及回执冲突检查已包含在本次测试。未额外采集、调用外部模型、登录、发布、结算或部署。已导出1篇，平台提交和确认均0，实际总成本、结算、净利润均未知。
