"""agent 程序的入口：工作流在 AWF 容器里执行 python -m repoaegis.agent，跑的就是这里。

自己不干具体的活，只把读到的输入、模型、五个工具、回退点、开头两条消息组装好，交给主循环（repoaegis.loop）。

输入全部来自工作流用 -e 传进来的环境变量（AWF 不带运行机上的其他变量）：

- CONTENT_PATH：开工前检查整理好的 issue（content.json：issue、title、body）
- SNAPSHOT_PATH：开工前检查的快照（snapshot.json：谁、什么时候打的标签）
- OUTPUT_DIR：产出目录，在仓库外面。轨迹 trajectory.jsonl、交上的补丁和汇报、审查结果 review.json、
  被截断命令的完整输出都放这里
- ISSUE_SERVICE_URL：读 issue 服务的地址，read_issue_ref 用
- GITHUB_REPOSITORY、GITHUB_SERVER_URL、GITHUB_RUN_ID、REPOAEGIS_VERSION：只用来写轨迹开头（2026-11-03 定）
- REPOAEGIS_CONTEXT：上下文管理用哪种做法（见 repoaegis.context），可以不给，默认 keep_all（全保留）；
  值不认识就不开工，免得对比实验悄悄跑成了别的做法
- 模型的地址和 key 由 DeepSeek.from_env 自己读

当前目录就是要修的仓库（工作流里 --container-workdir 指定）。

退出码（2026-11-03 定）：主循环跑到结局就返回 0，不管结局是交卷、超时还是出错，后面的作业读轨迹里的结局；
连主循环都没进去（缺输入、仓库不对）返回 1，Actions 页面标红，说明是程序自己坏了。

一次启动走的路：

  第 1 步  读输入，查开工时的提交。                           read_inputs
  第 2 步  准备模型、上下文做法、五个工具、回退点；读按仓库记忆，拼开头两条消息。 main、memory.load_memory
  第 3 步  写轨迹第一行 run_start。                           run_start_event
  第 4 步  交给主循环，跑到结束；交卷后由审查者审一次。          loop.run、review.Reviewer
  第 5 步  提炼这次运行的仓库经验，写成建议交给人审。           memory.propose_memory

交卷后审查（2026-12-01 定，见 repoaegis.review）：审查和 agent 用同一个模型对象，但另起一段对话，
看 issue、补丁和 agent 的汇报。审查要求修改时，主循环把意见交回 agent，这里同时让 submit 能再交一次。

运行中的回退点（2026-12-01 定，见 repoaegis.snapshots、repoaegis.tools.rewind）：回退点和 rewind 工具共用
一个 Snapshots；每个点顺带记下 submit 的待确认补丁，退回时放回去，对话和 submit 的状态才对得上
（例如退回到第一次调用 submit 之前，复查清单已经从对话里截掉，就该重新走两次调用）。

上下文管理（2026-12-01 定，见 repoaegis.context）：按 REPOAEGIS_CONTEXT 选做法。source_reduction 在这里把
更小的截断阈值传给 bash 和编辑器；两种遮蔽做法交给主循环，每次调模型之前转换。所用做法和参数记进 run_start。
"""

import json
import os
import subprocess
import sys
import time
from dataclasses import dataclass

from repoaegis.context import Context
from repoaegis.first_message import first_messages
from repoaegis.loop import AfterSubmit, Limits, Trajectory, now, run
from repoaegis.memory import load_memory, propose_memory
from repoaegis.model import DeepSeek
from repoaegis.output_check import submit_hints
from repoaegis.review import Reviewer
from repoaegis.snapshots import Snapshots
from repoaegis.tools.bash import Bash
from repoaegis.tools.editor import Editor
from repoaegis.tools.read_issue_ref import ReadIssueRef
from repoaegis.tools.rewind import Rewind
from repoaegis.tools.submit import Submit

TRAJECTORY_FILE = "trajectory.jsonl"
BASH_OUTPUT_DIR = "bash-output"
MEMORY_SECONDS = 120  # 运行结束后提炼记忆最多用的秒数（默认值，待用户确认）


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


def run_start_event(inputs: Inputs, model: DeepSeek, limits: Limits, messages: list[dict], tools: dict,
                    context: Context | None = None) -> dict:
    """轨迹第一行，字段见 repoaegis.langfuse_upload 的说明。"""
    context = context or Context()
    site = f"{inputs.server_url}/{inputs.repo}"
    issue = inputs.content["issue"]
    return {"type": "run_start", "time": now(), "repo": inputs.repo, "issue": issue,
            "issue_url": f"{site}/issues/{issue}", "labeled_by": inputs.snapshot.get("labeler"),
            "labeled_at": inputs.snapshot.get("labeled_at"),
            "run_url": f"{site}/actions/runs/{inputs.run_id}" if inputs.run_id else None,
            "base_commit": inputs.base_commit, "version": inputs.version, "model": model.model,
            "model_parameters": model.parameters(), "limits": limits.describe(), "context": context.describe(),
            "messages": list(messages),
            "tools": [tool.spec() for tool in tools.values()]}


def main(env=os.environ, workdir: str | None = None, model=None) -> int:
    """model 留给测试换成假的；正式运行用 DeepSeek.from_env。"""
    try:
        inputs = read_inputs(env, workdir)
        os.makedirs(inputs.output_dir, exist_ok=True)
        if model is None:
            model = DeepSeek.from_env(log=log)
        limits = Limits()
        context = Context.from_env(env, inputs.output_dir)
        # bash 每条命令的超时不超过这次运行剩下的时间（2026-11-03 定）；和主循环开始计时差几毫秒，不影响
        deadline = time.monotonic() + limits.seconds

        def time_left() -> float:
            return deadline - time.monotonic()

        # 交卷第一次调用时先用产出检查的规则查一遍，提醒 agent 趁早改；发布前 check 作业还会再查（以那边为准）
        submit = Submit(inputs.workdir, inputs.base_commit, inputs.output_dir,
                        submit_hints(inputs.workdir, inputs.base_commit))
        # submit 没有公开读写"待确认补丁"的方法（submit.py 不在这次改动范围里），先直接读写它的属性
        checkpoints = Snapshots(inputs.workdir, remember=lambda: submit._pending,
                                restore=lambda pending: setattr(submit, "_pending", pending))
        # 评测时没有读 issue 的服务（题目只有一篇 issue），用 REPOAEGIS_READ_ISSUE=off 去掉这个工具，
        # 免得工具说明白占 token、agent 白调；Actions 上不设，照常带着
        read_issues = env.get("REPOAEGIS_READ_ISSUE", "on") != "off"
        tools = {tool.name: tool for tool in (
            Bash(inputs.workdir, os.path.join(inputs.output_dir, BASH_OUTPUT_DIR), time_left=time_left,
                 **context.bash_options()).tool(),
            Editor(inputs.workdir, **context.editor_options()).tool(),
            *([ReadIssueRef.from_env(inputs.content, env).tool()] if read_issues else []),
            submit.tool(),
            Rewind(checkpoints, time_left=time_left).tool(),
        )}
        # 按仓库记忆在开工时读一次、核对一次，第一条消息和运行结束后的提炼共用这一份：
        # agent 运行中可能改了工作区里的记忆文件（load_memory 不抛异常，读不了就当没有）
        memory = load_memory(inputs.workdir, log)
        messages = first_messages(inputs.content, inputs.repo, inputs.workdir, inputs.base_commit, memory=memory,
                                  read_issues=read_issues)
    except Exception as exc:
        log(f"::error::agent 没能开工：{type(exc).__name__}: {exc}")
        return 1

    trajectory = Trajectory(os.path.join(inputs.output_dir, TRAJECTORY_FILE))
    trajectory.write(run_start_event(inputs, model, limits, messages, tools, context))
    reviewer = Reviewer(model, inputs.content, inputs.output_dir, trajectory, log)

    def on_submit(details: dict, seconds_left: float) -> AfterSubmit:
        after = reviewer(details, seconds_left)
        if after.message is not None:
            # 打回去再改，submit 要能再交一次。submit 没有"重新打开"的方法，直接把标记放回去；
            # 它记着的上一版补丁不清掉：agent 一个文件都不改时，带上新汇报调用一次就算交上，不用再复查
            submit.submitted = False
        return after

    log(f"开工：{inputs.repo}#{inputs.content['issue']}，起点提交 {inputs.base_commit[:12]}，"
        f"上下文做法 {context.strategy}")
    run(model, tools, messages, trajectory, limits, log=log, on_submit=on_submit, checkpoints=checkpoints,
        context=context)

    # 运行结束后另起一次调用，从这次实际跑过的命令里提炼仓库经验，写成建议交给人审（docs/记忆.md）。
    # 不管结局如何都提炼；它不抛异常，出错只记日志，不影响这次运行的结局。
    # AWF 上限 65 分钟，比主循环的 60 分钟多 5 分钟，最后留 1 分钟给收尾
    run_url = f"{inputs.server_url}/{inputs.repo}/actions/runs/{inputs.run_id}" if inputs.run_id else ""
    seconds = min(MEMORY_SECONDS, max(0.0, deadline + 4 * 60 - time.monotonic()))
    propose_memory(model, inputs.workdir, inputs.output_dir, trajectory.path, seconds,
                   memory=memory, source_run=run_url, log=log)
    return 0


if __name__ == "__main__":
    sys.exit(main())
