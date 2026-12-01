"""收尾：不管前面成功、失败还是被取消，都在开工说明那条评论上写明这次的结果。

在工作流的 wrapup 作业里用 `python -m repoaegis.wrapup` 运行，只用标准库。这个作业只有 issues: write，
不在 AWF 容器里，不运行仓库里的代码。设计见 docs/checkpoint与监控.md 第五节：每次都有反馈，由程序保证，
评论由程序按模板生成，开工时留的那条（precheck 输出的 comment_id）上更新结果，不另发。

结果按事实认，信的是 GitHub 给的各作业结论和产出检查、发布作业交出的东西，不信 agent 的产出：

  开了草稿 PR（或者之前已经开过）    → 附 PR 链接
  有作业被取消                       → 说明被取消
  issue 在发布前被关了或锁了         → 说明没开 PR 的原因
  发布失败                           → 附运行链接，可以重跑失败的作业
  产出检查：没有改动                 → 引用 agent 说的原因（截短、清洗过）
  产出检查：拦下                     → 列出拦下的原因（程序写的固定句子，路径放在代码样式里）
  产出检查：没交卷 / agent 作业失败   → 超时、到上限、出错、中途结束，附运行链接

措辞英文、简短，和开工前检查的 START_TEXT 一样带 COMMENT_MARKER（定时对账靠它和"正在处理"的开头认评论）。
不贴模型的长文字：agent 的原因由产出检查截到 500 字、并成一行、清洗过；拦下的原因不复述命中的密钥。

一次收尾走的路：

  第 1 步  读各作业的结论、产出检查结果、轨迹结尾。        read_state
  第 2 步  选模板、填进去。                              comment_body
  第 3 步  改开工说明那条评论；没有编号或已被删掉就新发一条。 update_comment
"""

import json
import os
from dataclasses import dataclass

from repoaegis.github_api import GitHub, expect_ok
from repoaegis.output_check import CHECK_FILE, run_end
from repoaegis.precheck import COMMENT_MARKER

PR_TEXT = "RepoAegis opened a draft pull request: {pr_url}\nPlease review it carefully before merging."
NO_CHANGE_TEXT = "RepoAegis finished without changing any code. The agent's explanation:\n\n> {summary}"
NO_CHANGE_HIDDEN = ("RepoAegis finished without changing any code. The agent's explanation is not quoted here "
                    "because it seemed to contain a secret; see the run for details.")
BLOCKED_HEAD = "RepoAegis did not open a pull request: the changes failed the safety check before publishing."
STOPPED_TEXT = "RepoAegis stopped before finishing: {why}. Add `{label}` again to retry."
CLOSED_TEXT = "RepoAegis did not open a pull request: {reason}."
PUBLISH_FAILED_TEXT = ("RepoAegis could not open the pull request: {reason}. A maintainer can re-run the failed "
                       "jobs of the run to retry.")
CANCELLED_TEXT = "This RepoAegis run was cancelled. Add `{label}` again to start over."
ERROR_TEXT = "RepoAegis ran into an error and did not finish. Add `{label}` again to retry."
DETAILS = "Details: {run_url}"
AI_NOTE = "_The changes and the explanation come from an AI model and can be wrong._"
BASED_ON = "_Based on the title and description as they were when `{label}` was added by {labeler}._"
STOP_REASONS = {
    "timeout": "it ran out of time",
    "limit": "it reached its limit of steps or tokens",
    "error": "it ran into an error",
    "unfinished": "the run ended unexpectedly",
}
MAX_LISTED = 10  # 拦下的原因最多列几条


@dataclass(frozen=True)
class State:
    agent: str  # 各作业的结论：success、failure、cancelled、skipped，没跑到为空
    check: str
    publish: str
    publish_status: str = ""  # 发布作业的输出：opened、exists、skipped、failed
    pr_url: str = ""
    publish_reason: str = ""
    check_result: dict | None = None  # 产出检查的 check.json
    outcome: str = ""  # 轨迹结尾的结局（产出检查没跑时用）


def read_state(env) -> State:
    check = None
    try:
        with open(env.get("CHECK_PATH", ""), encoding="utf-8") as file:
            check = json.load(file)
    except (OSError, ValueError):
        pass
    return State(env.get("AGENT_RESULT", ""), env.get("CHECK_RESULT", ""), env.get("PUBLISH_RESULT", ""),
                 env.get("PUBLISH_STATUS", ""), env.get("PR_URL", ""), env.get("PUBLISH_REASON", ""), check,
                 run_end(env.get("TRAJECTORY_PATH", ""))["outcome"])


def comment_body(state: State, label: str, labeler: str, run_url: str, server_url: str) -> tuple[str, str]:
    """返回 (结果的种类, 评论全文)。种类写进日志。"""
    kind, text = _result(state, label, server_url)
    parts = [text]
    if kind in ("pr", "no_change"):
        parts.append(AI_NOTE)
    if kind != "pr":
        parts.append(DETAILS.format(run_url=run_url))
    if labeler:
        parts.append(BASED_ON.format(label=label, labeler=labeler))
    parts.append(COMMENT_MARKER)
    return kind, "\n\n".join(parts)


def _result(state: State, label: str, server_url: str) -> tuple[str, str]:
    # PR 已经开出来了，就算之后有作业被取消也照实说有 PR。链接是发布作业从 GitHub 接口拿到的，再核一下是本站的
    if state.publish_status in ("opened", "exists") and state.pr_url.startswith(server_url.rstrip("/") + "/"):
        return "pr", PR_TEXT.format(pr_url=state.pr_url)
    if "cancelled" in (state.agent, state.check, state.publish):
        return "cancelled", CANCELLED_TEXT.format(label=label)
    if state.publish_status == "skipped":
        return "issue_closed", CLOSED_TEXT.format(reason=state.publish_reason or "the issue was closed")
    if state.publish == "failure" or state.publish_status == "failed":
        return "publish_failed", PUBLISH_FAILED_TEXT.format(
            reason=state.publish_reason or "an error occurred while publishing")
    check = state.check_result
    if state.check == "success" and check:
        if check.get("result") == "no_change":
            summary = check.get("summary")
            return "no_change", NO_CHANGE_TEXT.format(summary=summary) if summary else NO_CHANGE_HIDDEN
        if check.get("result") == "blocked":
            reasons = [item["message"] for item in check.get("blocked", []) if isinstance(item, dict)]
            lines = [f"- {reason}" for reason in reasons[:MAX_LISTED]]
            if len(reasons) > MAX_LISTED:
                lines.append(f"- and {len(reasons) - MAX_LISTED} more")
            return "blocked", BLOCKED_HEAD + ("\n\n" + "\n".join(lines) if lines else "")
        if check.get("result") == "not_submitted":
            why = STOP_REASONS.get(check.get("outcome"), STOP_REASONS["error"])
            return "stopped", STOPPED_TEXT.format(why=why, label=label)
    # agent 作业自己失败了（例如被 AWF 的 65 分钟上限杀掉）：看轨迹结尾，超时和到上限照实说
    if state.agent == "failure" and state.outcome in ("timeout", "limit"):
        return "stopped", STOPPED_TEXT.format(why=STOP_REASONS[state.outcome], label=label)
    return "error", ERROR_TEXT.format(label=label)


def update_comment(github: GitHub, repo: str, issue: int, comment_id: str, body: str) -> str:
    """改开工说明那条评论；没有编号或评论已被删掉（404）就新发一条。返回做了什么。改评论本身可以重复做。"""
    if comment_id:
        response = github.patch(f"/repos/{repo}/issues/comments/{comment_id}", {"body": body})
        if response.status == 200:
            return f"更新了评论 {comment_id}"
        if response.status != 404:
            expect_ok(response, "更新开工说明")
    response = github.post(f"/repos/{repo}/issues/{issue}/comments", {"body": body})
    expect_ok(response, "在 issue 里留言", ok=(201,))
    return f"开工说明不在了，新发了一条评论 {response.data['id']}"


def main() -> None:
    env = os.environ
    repo = env["GITHUB_REPOSITORY"]
    server_url = env.get("GITHUB_SERVER_URL", "https://github.com")
    run_url = f"{server_url}/{repo}/actions/runs/{env['GITHUB_RUN_ID']}"
    state = read_state(env)
    kind, body = comment_body(state, env["LABEL"], env.get("LABELER", ""), run_url, server_url)
    print(f"结果：{kind}（agent {state.agent or '-'}，检查 {state.check or '-'}，发布 {state.publish or '-'}"
          f" {state.publish_status}）", flush=True)
    github = GitHub(env["GITHUB_TOKEN"], env.get("GITHUB_API_URL", "https://api.github.com"))
    try:
        done = update_comment(github, repo, int(env["ISSUE_NUMBER"]), env.get("COMMENT_ID", ""), body)
    except Exception as exc:
        # 作业标红；评论停在"正在处理"，定时对账过了宽限时间会改成"没有正常结束"
        print(f"::error::更新开工说明失败：{type(exc).__name__}: {exc}", flush=True)
        raise SystemExit(1) from None
    print(done, flush=True)
    summary = env.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as out:
            out.write(f"### RepoAegis 收尾：{kind}\n\n{done}\n")


if __name__ == "__main__":
    main()
