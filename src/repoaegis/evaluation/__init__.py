"""评测工具：在 SWE-bench 的题上批量跑 RepoAegis，评分，算指标和统计，写报告。

设计和用法见 docs/评测.md，依据见 docs/调研/评测设计.md。各文件管的事：

- dataset.py   题集清单：取题、排除和 Verified 重叠的、排除没有镜像的，记下数据集提交号和取数日期
- sandbox.py   Apptainer 的命令怎么拼、镜像怎么拉、可写 sandbox 怎么建和删；真正执行命令只在 SubprocessExecutor 一处
- keyproxy.py  本机的小密钥代理：沙箱里只有占位钥匙，真钥匙只在代理进程里
- runner.py    一次运行（一题、一种上下文做法、第几次）怎么跑，一批运行怎么排、怎么并发、花费到上限就停
- scoring.py   在同一镜像的新 sandbox 里打补丁、跑评测脚本、解析日志、判对错
- metrics.py   从一条轨迹算指标（每项写明支撑哪个决定）
- stats.py     Miller《Adding Error Bars to Evals》的配对差分、样本量、能分辨的最小差距、非劣效判断
- report.py    把一批运行汇总成表格和 Markdown 报告
- cli.py       命令行：python -m repoaegis.evaluation {manifest,run,score,report}

只用标准库。swebench 包是可选的：数据集没带评测脚本或日志解析器名不认识时才用到（见 scoring.py）。
"""
