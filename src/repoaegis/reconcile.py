"""定时对账：找出一直停在"正在处理"的开工说明，改成"这次处理没有正常结束"。

在工作流的 reconcile 作业里用 `python -m repoaegis.reconcile` 运行，只用标准库；调用文件里的定时触发（schedule）
启动它。作业只有 issues: write（改评论）和 actions: read（查运行的状态）。

收尾作业本来每次都会更新开工说明，但它自己可能出错，运行机也可能出故障，评论就会一直写着"正在处理"
（docs/checkpoint与监控.md 第五节"定时对账做兜底"）。对账只管这一种情况：

- 只看 github-actions[bot] 发的、带 COMMENT_MARKER、开头还是开工说明原文（START_TEXT 的开头）的评论；
  别人写的评论里就算带了标记也不碰。
- 从评论里的运行链接取运行号，查这次运行：已经结束、并且结束超过宽限时间（默认 2 小时），才改；
  还在跑、在排队的不动。运行已被删掉（404）的，评论发出超过一天才改。
- 不碰任何标签：标签开工即摘，挂着标签的多半是没有权限的人打的，按规则不该管。

只看最近 LOOKBACK_DAYS 天里更新过的评论（GitHub 接口的 since 参数按更新时间筛）。
"""

import os
import re
import urllib.parse
from datetime import UTC, datetime, timedelta

from repoaegis.github_api import GitHub, expect_ok
from repoaegis.precheck import COMMENT_MARKER, START_TEXT

BOT_LOGIN = "github-actions[bot]"
START_PREFIX = START_TEXT.split("{")[0].split(",")[0]  # "RepoAegis is working on this issue"
GRACE_HOURS = 2  # 运行结束后等多久才算"收尾没写上"（默认值，待用户确认）
LOOKBACK_DAYS = 7  # 往回看几天（默认值，待用户确认）
MISSING_RUN_HOURS = 24  # 运行查不到时，评论发出多久以后才改
STALE_TEXT = ("This RepoAegis run did not finish normally, so this comment was never updated with a result. "
              "Add `{label}` again to retry. Details: {run_url}")
_RUN_ID = re.compile(r"/actions/runs/(\d+)")


def _time(text: str) -> datetime:
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def in_progress(comment: dict) -> bool:
    body = comment.get("body") or ""
    return ((comment.get("user") or {}).get("login") == BOT_LOGIN and COMMENT_MARKER in body
            and body.startswith(START_PREFIX))


def is_stale(github: GitHub, repo: str, comment: dict, now: datetime, grace: timedelta) -> bool:
    match = _RUN_ID.search(comment["body"])
    if not match:
        return False
    response = github.get(f"/repos/{repo}/actions/runs/{match.group(1)}")
    if response.status == 404:
        return now - _time(comment["created_at"]) > timedelta(hours=MISSING_RUN_HOURS)
    expect_ok(response, "读取运行状态")
    run = response.data
    return run.get("status") == "completed" and now - _time(run["updated_at"]) > grace


def reconcile(github: GitHub, repo: str, label: str, server_url: str, now: datetime | None = None,
              grace_hours: float = GRACE_HOURS, lookback_days: float = LOOKBACK_DAYS, log=print) -> list[int]:
    """改掉所有停在"正在处理"、运行早已结束的开工说明，返回改了的评论编号。"""
    now = now or datetime.now(UTC)
    since = (now - timedelta(days=lookback_days)).strftime("%Y-%m-%dT%H:%M:%SZ")
    url = f"/repos/{repo}/issues/comments?since={urllib.parse.quote(since)}&per_page=100"
    updated = []
    while url:
        response = github.get(url)
        expect_ok(response, "列出 issue 评论")
        for comment in response.data:
            if not in_progress(comment) or not is_stale(github, repo, comment, now, timedelta(hours=grace_hours)):
                continue
            run_id = _RUN_ID.search(comment["body"]).group(1)
            body = STALE_TEXT.format(label=label, run_url=f"{server_url}/{repo}/actions/runs/{run_id}")
            patched = github.patch(f"/repos/{repo}/issues/comments/{comment['id']}",
                                   {"body": f"{body}\n\n{COMMENT_MARKER}"})
            expect_ok(patched, "更新评论")
            log(f"评论 {comment['id']}（运行 {run_id}）停在“正在处理”，已改成“没有正常结束”")
            updated.append(comment["id"])
        url = response.next_url
    return updated


def main() -> None:
    env = os.environ
    repo = env["GITHUB_REPOSITORY"]
    github = GitHub(env["GITHUB_TOKEN"], env.get("GITHUB_API_URL", "https://api.github.com"))
    updated = reconcile(github, repo, env["LABEL"], env.get("GITHUB_SERVER_URL", "https://github.com"),
                        grace_hours=float(env.get("GRACE_HOURS") or GRACE_HOURS),
                        log=lambda text: print(text, flush=True))
    print(f"对账完成：改了 {len(updated)} 条评论", flush=True)


if __name__ == "__main__":
    main()
