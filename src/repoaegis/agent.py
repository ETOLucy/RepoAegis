"""agent 程序的入口：工作流在 AWF 容器里执行 python -m repoaegis.agent，跑的就是这里。

自己不干具体的活，只把读到的输入、模型、四个工具、开头两条消息组装好，交给主循环（repoaegis.loop）。

输入全部来自工作流用 -e 传进来的环境变量（AWF 不带运行机上的其他变量）：

- CONTENT_PATH：开工前检查整理好的 issue（content.json：issue、title、body）
- SNAPSHOT_PATH：开工前检查的快照（snapshot.json：谁、什么时候打的标签）
- OUTPUT_DIR：产出目录，在仓库外面。轨迹 trajectory.jsonl、交上的补丁和汇报、被截断命令的完整输出都放这里
- ISSUE_SERVICE_URL：读 issue 服务的地址，read_issue_ref 用
- GITHUB_REPOSITORY、GITHUB_SERVER_URL、GITHUB_RUN_ID、REPOAEGIS_VERSION：只用来写轨迹开头（2026-11-03 定）
- 模型的地址和 key 由 DeepSeek.from_env 自己读

当前目录就是要修的仓库（工作流里 --container-workdir 指定）。

退出码（2026-11-03 定）：主循环跑到结局就返回 0，不管结局是交卷、超时还是出错，后面的作业读轨迹里的结局；
连主循环都没进去（缺输入、仓库不对）返回 1，Actions 页面标红，说明是程序自己坏了。

一次启动走的路：

  第 1 步  读输入，查开工时的提交。                           read_inputs
  第 2 步  准备模型、四个工具、开头两条消息。                  main
  第 3 步  写轨迹第一行 run_start。                           run_start_event
  第 4 步  交给主循环，跑到结束。                              loop.run
"""

import json
import os
import subprocess
import sys
import time
from dataclasses import dataclass

from repoaegis.first_message import first_messages
from repoaegis.loop import Limits, Trajectory, now, run
from repoaegis.model import DeepSeek
from repoaegis.tools.bash import Bash
from repoaegis.tools.editor import Editor
from repoaegis.tools.read_issue_ref import ReadIssueRef
from repoaegis.tools.submit import Submit

TRAJECTORY_FILE = "trajectory.jsonl"
BASH_OUTPUT_DIR = "bash-output"


@dataclass(frozen=True)
class Inputs:
    content: dict
    snapshot: dict
    output_dir: str
    workdir: str
    base_commit: str
    repo: str
    server_url: str
    run_id: str
    version: str


def log(text: str) -> None:
    # 标准输出接的是管道，不刷新就要攒满一块才出现在 Actions 页面上
    print(text, flush=True)


def read_inputs(env=os.environ, workdir: str | None = None) -> Inputs:
    """缺任何一项都直接抛异常：输入不全，开工也没有意义。"""
    workdir = os.path.realpath(workdir or os.getcwd())
    with open(env["CONTENT_PATH"], encoding="utf-8") as file:
        content = json.load(file)
    with open(env["SNAPSHOT_PATH"], encoding="utf-8") as file:
        snapshot = json.load(file)
    # 开工时的提交：submit 拿它比出补丁，轨迹里也记下
    base_commit = subprocess.run(["git", "rev-parse", "HEAD"], cwd=workdir, capture_output=True, text=True,
                                 check=True).stdout.strip()
    return Inputs(content, snapshot, env["OUTPUT_DIR"], workdir, base_commit, env["GITHUB_REPOSITORY"],
                  env.get("GITHUB_SERVER_URL") or "https://github.com", env.get("GITHUB_RUN_ID", ""),
                  env.get("REPOAEGIS_VERSION", ""))


def no_check(patch: bytes, report: dict) -> list[str]:
    # 产出检查的规则 2026-11-03 已定（docs/安全设计.md"发布前检查产出"），还没写成代码；写好后换成它
    return []


def run_start_event(inputs: Inputs, model: DeepSeek, limits: Limits, messages: list[dict], tools: dict) -> dict:
    """轨迹第一行，字段见 repoaegis.langfuse_upload 的说明。"""
    site = f"{inputs.server_url}/{inputs.repo}"
    issue = inputs.content["issue"]
    return {"type": "run_start", "time": now(), "repo": inputs.repo, "issue": issue,
            "issue_url": f"{site}/issues/{issue}", "labeled_by": inputs.snapshot.get("labeler"),
            "labeled_at": inputs.snapshot.get("labeled_at"),
            "run_url": f"{site}/actions/runs/{inputs.run_id}" if inputs.run_id else None,
            "base_commit": inputs.base_commit, "version": inputs.version, "model": model.model,
            "model_parameters": model.parameters(), "limits": limits.describe(), "messages": list(messages),
            "tools": [tool.spec() for tool in tools.values()]}


def main(env=os.environ, workdir: str | None = None, model=None) -> int:
    """model 留给测试换成假的；正式运行用 DeepSeek.from_env。"""
    try:
        inputs = read_inputs(env, workdir)
        os.makedirs(inputs.output_dir, exist_ok=True)
        if model is None:
            model = DeepSeek.from_env(log=log)
        limits = Limits()
        # bash 每条命令的超时不超过这次运行剩下的时间（2026-11-03 定）；和主循环开始计时差几毫秒，不影响
        deadline = time.monotonic() + limits.seconds
        tools = {tool.name: tool for tool in (
            Bash(inputs.workdir, os.path.join(inputs.output_dir, BASH_OUTPUT_DIR),
                 time_left=lambda: deadline - time.monotonic()).tool(),
            Editor(inputs.workdir).tool(),
            ReadIssueRef.from_env(inputs.content, env).tool(),
            Submit(inputs.workdir, inputs.base_commit, inputs.output_dir, no_check).tool(),
        )}
        messages = first_messages(inputs.content, inputs.repo, inputs.workdir, inputs.base_commit)
    except Exception as exc:
        log(f"::error::agent 没能开工：{type(exc).__name__}: {exc}")
        return 1

    if inputs.snapshot.get("resume_run_id"):
        # 检查作业找到了暂停 checkpoint，但从 checkpoint 接着做还没写
        log(f"::warning::有运行 {inputs.snapshot['resume_run_id']} 留下的暂停 checkpoint，接着做还没实现，这次从头做")
    trajectory = Trajectory(os.path.join(inputs.output_dir, TRAJECTORY_FILE))
    trajectory.write(run_start_event(inputs, model, limits, messages, tools))
    log(f"开工：{inputs.repo}#{inputs.content['issue']}，起点提交 {inputs.base_commit[:12]}")
    run(model, tools, messages, trajectory, limits, log=log)
    return 0


if __name__ == "__main__":
    sys.exit(main())
