"""发布：把通过产出检查的补丁推到新分支，开草稿 PR。

在工作流的 publish 作业里用 `python -m repoaegis.publish` 运行，只用标准库。这个作业只拿必要的写权限
（contents: write 推分支、pull-requests: write 开 PR、issues: read 查 issue），不运行仓库里的任何代码：
补丁只应用到 git 的暂存区，不写工作区，不跑钩子。

用什么身份发布（2026-12-01 默认决定，待用户确认）：用工作流自带的 GITHUB_TOKEN。它天然改不了工作流文件
（能申请的权限里没有 workflows），作业结束就失效；代价是它推的代码不会触发仓库的 CI，仓库还要在
Settings → Actions → General 里打开"允许 GitHub Actions 创建和批准拉取请求"。

只读产出检查作业交出的东西（check.json、patch.diff、memory.json），不读 agent 的产出目录：
PR 标题和描述已经由产出检查清洗、拼好。

每一步先查再做，整个作业可以放心重跑（"Re-run failed jobs"）：

  第 1 步  issue 还开着、没被锁定？否则不开 PR，记下原因。            issue_problem
  第 2 步  这个分支已经有 PR 了？有就直接用它。                       find_pr
  第 3 步  分支已经推上去了？没有才在开工提交上做提交、推送。           remote_branch、build_commits、push
           补丁一次提交；有记忆建议，再单独一次提交写 .repoaegis/memory.json。两次提交一起推，要么都上去要么都没上去。
  第 4 步  开草稿 PR；已经存在（422）就再查一次。                     open_pr
  第 5 步  结果写进 GITHUB_OUTPUT（status、pr_url、reason），交给收尾。  main
"""

import base64
import hashlib
import json
import os
import subprocess
import tempfile
import urllib.parse
from dataclasses import dataclass

from repoaegis.github_api import GitHub, expect_ok
from repoaegis.memory import MEMORY_PATH
from repoaegis.output_check import CHECK_FILE, CHECKED_MEMORY_FILE
from repoaegis.tools.submit import PATCH_FILE

BOT_NAME = "github-actions[bot]"
BOT_EMAIL = "41898283+github-actions[bot]@users.noreply.github.com"


@dataclass(frozen=True)
class Published:
    status: str  # opened（这次开的）、exists（之前已经开过）、skipped（issue 关了或锁了）、failed
    pr_url: str = ""
    reason: str = ""  # 英文一句，skipped 和 failed 时收尾留言用；不含 agent 写的文字


def branch_prefix(issue: int) -> str:
    """这个 issue 的分支都以它开头。开工前检查用它找这个 issue 还开着的 PR。"""
    return f"repoaegis/issue-{issue}-"


def branch_name(issue: int, run_id: str) -> str:
    return f"{branch_prefix(issue)}{run_id}"


# ---------------------------------------------------------------------------
# 第 1、2、4 步：调 GitHub 接口
# ---------------------------------------------------------------------------

def issue_problem(github: GitHub, repo: str, issue: int) -> str | None:
    """issue 关了、锁了、不见了返回原因（英文），否则 None。"""
    response = github.get(f"/repos/{repo}/issues/{issue}")
    if response.status in (404, 410):
        return "the issue no longer exists"
    expect_ok(response, "读取 issue")
    if response.data.get("state") != "open":
        return "the issue was closed before the pull request could be opened"
    if response.data.get("locked"):
        return "the issue was locked before the pull request could be opened"
    return None


def find_pr(github: GitHub, repo: str, branch: str) -> str | None:
    """这个分支开过的 PR（不管开着还是关了）的链接；关了的也不再开新的，交给人决定。"""
    owner = repo.split("/")[0]
    head = urllib.parse.quote(f"{owner}:{branch}", safe="")
    response = github.get(f"/repos/{repo}/pulls?head={head}&state=all&per_page=1")
    expect_ok(response, "查找已有的 PR")
    return response.data[0]["html_url"] if response.data else None


def open_pr(github: GitHub, repo: str, branch: str, base: str, title: str, body: str) -> Published:
    response = github.post(f"/repos/{repo}/pulls",
                           {"title": title, "head": branch, "base": base, "body": body, "draft": True})
    if response.status == 201:
        return Published("opened", response.data["html_url"])
    if response.status == 422:
        # 最常见的是"已经有这个分支的 PR"（上一次重跑时开成功了、结果没记下）；
        # 也可能是仓库不支持草稿 PR（免费账号的私有仓库），这时不退而开普通 PR：PR 永远是草稿
        existing = find_pr(github, repo, branch)
        if existing:
            return Published("exists", existing)
        return Published("failed", reason="GitHub refused to create the draft pull request (HTTP 422; draft pull "
                                          "requests may not be available for this repository)")
    if response.status == 403:
        return Published("failed", reason="GitHub refused to create the pull request (HTTP 403); check that "
                                          "\"Allow GitHub Actions to create and approve pull requests\" is on")
    return Published("failed", reason=f"creating the pull request failed (HTTP {response.status})")


# ---------------------------------------------------------------------------
# 第 3 步：做提交、推送
# ---------------------------------------------------------------------------

def _git(repo: str, *args: str, env: dict | None = None, data: bytes | None = None,
         ok: tuple[int, ...] = (0,)) -> subprocess.CompletedProcess:
    # 不跑钩子、不跑 fsmonitor；提交人固定写成 github-actions[bot]
    command = ["git", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false",
               "-c", f"user.name={BOT_NAME}", "-c", f"user.email={BOT_EMAIL}", *args]
    result = subprocess.run(command, cwd=repo, env={**os.environ, **(env or {})}, input=data, capture_output=True)
    if result.returncode not in ok:
        raise RuntimeError(f"git {args[0]} 失败（退出码 {result.returncode}）："
                           f"{result.stderr.decode('utf-8', 'replace').strip()}")
    return result


def auth_env(token: str, server_url: str) -> dict:
    """推送用的令牌通过环境变量里的 git 配置交给 git，不写进命令行、不写进 .git/config（照 actions/checkout）。"""
    basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    return {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": f"http.{server_url.rstrip('/')}/.extraheader",
            "GIT_CONFIG_VALUE_0": f"AUTHORIZATION: basic {basic}", "GIT_TERMINAL_PROMPT": "0"}


def remote_branch(repo: str, branch: str, env: dict) -> str | None:
    """远端这个分支指向的提交，没有返回 None。"""
    out = _git(repo, "ls-remote", "--heads", "origin", f"refs/heads/{branch}", env=env).stdout.decode().strip()
    return out.split()[0] if out else None


def build_commits(repo: str, base: str, patch: bytes, memory: bytes | None, title: str, issue: int,
                  run_url: str) -> str:
    """在开工提交上做一次（有记忆建议时两次）提交，返回最后一个提交号。全程只用临时暂存区，不碰工作区。"""
    with tempfile.TemporaryDirectory() as tmp:
        env = {"GIT_INDEX_FILE": os.path.join(tmp, "index")}
        patch_path = os.path.join(tmp, PATCH_FILE)
        with open(patch_path, "wb") as out:
            out.write(patch)
        _git(repo, "read-tree", base, env=env)
        _git(repo, "apply", "--cached", "--whitespace=nowarn", patch_path, env=env)
        message = f"{title}\n\nGenerated by RepoAegis for issue #{issue}.\nRun: {run_url}\n"
        tree = _git(repo, "write-tree", env=env).stdout.decode().strip()
        head = _git(repo, "commit-tree", tree, "-p", base, env=env, data=message.encode()).stdout.decode().strip()
        if memory is not None:
            blob = _git(repo, "hash-object", "-w", "--no-filters", "--stdin", data=memory).stdout.decode().strip()
            current = _git(repo, "rev-parse", "--verify", "--quiet", f"{head}:{MEMORY_PATH}", ok=(0, 1))
            if current.stdout.decode().strip() != blob:  # 和现在的文件一样就不做空提交
                _git(repo, "update-index", "--add", "--cacheinfo", f"100644,{blob},{MEMORY_PATH}", env=env)
                tree = _git(repo, "write-tree", env=env).stdout.decode().strip()
                note = (f"Update RepoAegis repository memory\n\nProposed by RepoAegis for issue #{issue}; "
                        f"review each note before merging.\nRun: {run_url}\n")
                head = _git(repo, "commit-tree", tree, "-p", head, env=env, data=note.encode()).stdout.decode().strip()
    return head


def push(repo: str, commit: str, branch: str, env: dict) -> None:
    _git(repo, "push", "--no-verify", "origin", f"{commit}:refs/heads/{branch}", env=env)


# ---------------------------------------------------------------------------
# 整个发布
# ---------------------------------------------------------------------------

def publish(github: GitHub, repo_name: str, repo: str, check: dict, patch: bytes, memory: bytes | None,
            issue: int, run_id: str, run_url: str, default_branch: str, git_env: dict,
            log=print) -> Published:
    # 交给本作业的补丁和记忆文件要和产出检查记下的一致
    if hashlib.sha256(patch).hexdigest() != check.get("patch_sha256"):
        raise RuntimeError("补丁和产出检查记下的不一致")
    if (memory is not None) != check["memory"]["included"] or (
            memory is not None and hashlib.sha256(memory).hexdigest() != check["memory"]["sha256"]):
        raise RuntimeError("记忆文件和产出检查记下的不一致")
    base = _git(repo, "rev-parse", "HEAD").stdout.decode().strip()
    if base != check["base_commit"]:
        raise RuntimeError(f"检出的提交 {base} 不是产出检查用的开工提交 {check['base_commit']}")

    problem = issue_problem(github, repo_name, issue)
    if problem:
        log(f"不开 PR：{problem}")
        return Published("skipped", reason=problem)
    branch = branch_name(issue, run_id)
    existing = find_pr(github, repo_name, branch)
    if existing:
        log(f"PR 已经存在：{existing}")
        return Published("exists", existing)
    pushed = remote_branch(repo, branch, git_env)
    if pushed:
        log(f"分支 {branch} 已经推过（{pushed[:12]}），不再推")
    else:
        commit = build_commits(repo, base, patch, memory, check["title"], issue, run_url)
        push(repo, commit, branch, git_env)
        log(f"推送了分支 {branch}（{commit[:12]}）")
    result = open_pr(github, repo_name, branch, default_branch, check["title"], check["body"])
    log(f"{result.status}：{result.pr_url or result.reason}")
    return result


def write_outputs(path: str, result: Published) -> None:
    with open(path, "a", encoding="utf-8") as out:
        for name, value in (("status", result.status), ("pr_url", result.pr_url), ("reason", result.reason)):
            out.write(f"{name}={value.replace(chr(10), ' ')}\n")


def main() -> None:
    env = os.environ
    repo_name = env["GITHUB_REPOSITORY"]
    server_url = env.get("GITHUB_SERVER_URL", "https://github.com")
    run_url = f"{server_url}/{repo_name}/actions/runs/{env['GITHUB_RUN_ID']}"
    check_dir = env["CHECK_DIR"]
    try:
        with open(os.path.join(check_dir, CHECK_FILE), encoding="utf-8") as file:
            check = json.load(file)
        with open(os.path.join(check_dir, PATCH_FILE), "rb") as file:
            patch = file.read()
        memory_path = os.path.join(check_dir, CHECKED_MEMORY_FILE)
        memory = None
        if os.path.exists(memory_path):
            with open(memory_path, "rb") as file:
                memory = file.read()
        github = GitHub(env["GITHUB_TOKEN"], env.get("GITHUB_API_URL", "https://api.github.com"))
        result = publish(github, repo_name, env["REPO_DIR"], check, patch, memory, int(env["ISSUE_NUMBER"]),
                         env["GITHUB_RUN_ID"], run_url, env["DEFAULT_BRANCH"],
                         auth_env(env["GITHUB_TOKEN"], server_url), log=lambda text: print(text, flush=True))
    except Exception as exc:
        # 原因只进日志；收尾留言里只说"开 PR 失败"加运行链接，不贴可能带路径的报错原文
        print(f"::error::发布失败：{type(exc).__name__}: {exc}", flush=True)
        result = Published("failed", reason="an error occurred while publishing")
    write_outputs(env["GITHUB_OUTPUT"], result)
    if result.status == "failed":
        raise SystemExit(1)


if __name__ == "__main__":
    main()
