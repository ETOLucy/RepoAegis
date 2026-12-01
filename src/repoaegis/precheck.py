"""开工前检查：有人给 issue 打上 agent-fix 之后，决定开不开工。

2026-12-01 重写，照 gh-aw 的 label_command 和 claude-code-action 的做法，依据见 docs/调研/接issue的方式与权限.md。
在工作流里用 `python -m repoaegis.precheck` 运行，只用标准库。只订阅"打标签"这一种事件，
每次运行只看触发它的这一条事件，不翻事件记录，不管之前、之后别人做了什么：

- 打标签的必须是真人账号，并且在仓库里是 Write、Maintain、Admin（接口里 permission 为 admin 或 write）。
  不是就安静结束：不留言、不摘标签，原因写进运行摘要。
- issue 已关闭：同样安静结束。
- 这个 issue 已经有 RepoAegis 开的、还开着的 PR：不开工，留言请人先合并或关掉它（2026-12-01 用户按推荐定，
  docs/深挖设计与代码讲解.md 第四节 D2）。实测里重新打标签会再开一个 PR，旧的不动，每个都带自己的记忆提交，
  合并时冲突。认 PR 只看分支名前缀（repoaegis.publish.branch_prefix）和分支在本仓库，不调模型、不花钱。
- 标题和正文用事件里带的那一版，也就是打标签那一刻的内容，之后再改不影响这次运行。
  打标签的人替这一版担保，不再查是谁改的。
- 正文里有图片、视频或上传的文件：不开工，在 issue 里说明。
- 前面都通过了，调一次模型判断"能不能交给 agent 做"（2026-12-01 加，repoaegis.triage，规则见
  docs/接收哪些issue.md 第三到五节）。判断不做：不开工，留言写明没通过的地方和要回答的问题，只用校验过的字段拼，
  不贴模型的原话，垃圾、提问类不引用原文。模型出错或输出不合法：不开工，留言"检查出错"加运行链接。
  判断做：开工，判断结果存进 content.json 的 triage，以后写 PR 描述时用。
- 开工和不开工都在 issue 里留一条说明，并摘掉标签。中途撤标签因此不再是信号，要停就在 Actions 页面取消运行；
  重新打上就是再做一次（检查出错时也就是重试），同一个 issue 的运行由调用文件里的并发组排队。
- 模型的钥匙从 OPENAI_API_KEY 读（工作流里来自 secret DEEPSEEK_API_KEY）。没配就一开始报错退出，
  不留言、不摘标签：这是部署没配好，不是 issue 的问题，作业失败最显眼。

一次检查走的路：

  第 1 步  读触发事件。                                     read_event
  第 2 步  打标签的人是不是有写权限的真人、issue 开着没有、     decide
           有没有还开着的 RepoAegis PR。                     open_pull_requests
  第 3 步  整理内容：清洗，找图片和附件。                      prepare_content
  第 4 步  调模型判断能不能交给 agent 做。                     decide（repoaegis.triage.judge）
  第 5 步  在 issue 里留一条说明，摘掉标签。                   respond
  第 6 步  开工时写快照和内容；结论写进 GITHUB_OUTPUT 和运行摘要。 main
"""

import html
import json
import os
import re
import urllib.parse
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime

from repoaegis.issue_content import find_media
from repoaegis.github_api import GitHub, expect_ok, is_allowed
from repoaegis.model import DeepSeek
from repoaegis.publish import branch_prefix
from repoaegis.sanitize import sanitize_body, sanitize_title
from repoaegis.triage import Triage, TriageError, judge

# 留言里的标记，以后收尾和定时对账靠它认出 RepoAegis 自己的留言
COMMENT_MARKER = "<!-- repoaegis -->"
# 查开着的 PR 最多翻几页（每页 100 个）。超过 1000 个开着的 PR 的仓库，后面的不查（暂定）
MAX_PR_PAGES = 10


# ---------------------------------------------------------------------------
# 第 1 步：读触发事件
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Event:
    """触发这次运行的那条"打标签"事件里，我们用到的几项。"""

    action: str
    label: str
    sender: str
    sender_type: str  # User、Bot、Organization
    number: int
    state: str  # open、closed
    is_pull_request: bool
    title: str
    body: str
    updated_at: str  # 事件发生时 issue 的最后更新时间，当作打标签的时间


def read_event(path: str) -> Event:
    """读 GITHUB_EVENT_PATH 指向的事件文件。正文为空时事件里是 null。"""
    with open(path, encoding="utf-8") as file:
        payload = json.load(file)
    issue = payload["issue"]
    return Event(
        action=payload["action"],
        label=(payload.get("label") or {}).get("name", ""),
        sender=payload["sender"]["login"],
        sender_type=payload["sender"].get("type", ""),
        number=issue["number"],
        state=issue["state"],
        is_pull_request="pull_request" in issue,
        title=issue["title"],
        body=issue.get("body") or "",
        updated_at=issue["updated_at"],
    )


# ---------------------------------------------------------------------------
# 第 2、3、4 步：决定开不开工，整理内容，调模型判断
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Decision:
    action: str  # start：开工；skip：安静结束；stop：不开工，在 issue 里说明
    reason: str  # 写进日志和运行摘要，给维护者看
    content: dict | None = None  # start 时交给 agent 的内容
    media: tuple = ()  # stop 时找到的图片和附件（issue_content.Media）
    stop_kind: str = ""  # stop 的原因：media（图片附件）、open_pr（已有开着的 PR）、rejected（模型判断不做）、
    #                     check_failed（检查出错）
    open_prs: tuple = ()  # stop_kind 为 open_pr 时，这个 issue 还开着的 RepoAegis PR 编号
    triage: Triage | None = None  # 模型的判断结果，start 和 rejected 时有


# 调模型判断：收到整理好的内容，返回 Triage，出错抛 TriageError
Judge = Callable[[dict], Triage]


def open_pull_requests(github: GitHub, repo: str, issue: int) -> list[int]:
    """这个 issue 还开着的 RepoAegis PR：分支名以 branch_prefix(issue) 开头、分支在本仓库。按编号排好。"""
    prefix, found = branch_prefix(issue), []
    url = f"/repos/{repo}/pulls?state=open&per_page=100"
    for _ in range(MAX_PR_PAGES):
        response = github.get(url)
        expect_ok(response, "查找开着的 PR")
        for pr in response.data or []:
            head = pr.get("head") or {}
            if str(head.get("ref", "")).startswith(prefix) and (head.get("repo") or {}).get("full_name") == repo:
                found.append(pr["number"])
        if not response.next_url:
            break
        url = response.next_url
    return sorted(found)


def decide(github: GitHub, repo: str, event: Event, label: str, judge: Judge) -> Decision:
    # 工作流条件已经筛过一遍，这里再防一次：调用文件写错时不会因为别的事件开工
    if event.action != "labeled" or event.label != label:
        return Decision("skip", f"不是打上 {label} 的事件（{event.action} {event.label}），忽略")
    if event.is_pull_request:
        return Decision("skip", f"#{event.number} 是 PR，不是 issue")
    # 机器人和组织账号一律不算，和 claude-code-action 一样
    if event.sender_type != "User":
        return Decision("skip", f"{event.sender} 不是真人账号（{event.sender_type}），忽略")
    allowed, role = is_allowed(github, repo, event.sender)
    if not allowed:
        return Decision("skip", f"{event.sender}（{role}）没有写权限，忽略；标签留着，由有权限的人处理")
    if event.state != "open":
        return Decision("skip", f"issue #{event.number} 已关闭，不处理")

    who = f"{event.sender}（{role}）打上了 {label}"
    prs = open_pull_requests(github, repo, event.number)
    if prs:
        return Decision("stop", f"{who}，但这个 issue 还有开着的 PR：{', '.join(f'#{n}' for n in prs)}",
                        stop_kind="open_pr", open_prs=tuple(prs))
    content = prepare_content(event)
    media = find_media(content["body"])
    if media:
        return Decision("stop", f"{who}，但正文里有{describe_media(media)}", media=tuple(media), stop_kind="media")

    # 前面都通过了才调模型：被拦下的不花模型的钱
    try:
        triage = judge(content)
    except TriageError as exc:
        return Decision("stop", f"{who}，但检查出错：{exc}", stop_kind="check_failed")
    if not triage.accepted:
        return Decision("stop", f"{who}，但模型判断不做：{describe_triage(triage)}", stop_kind="rejected",
                        triage=triage)
    return Decision("start", f"{who}，模型判断可以做：{describe_triage(triage)}",
                    content={**content, "triage": triage.answer}, triage=triage)


def prepare_content(event: Event) -> dict:
    """清洗后的标题和正文。content.json 就是它，agent 和第一条消息都读这个。"""
    return {
        "issue": event.number,
        "title": sanitize_title(event.title),
        "body": sanitize_body(event.body),
        "labeled_by": event.sender,
        "labeled_at": event.updated_at,
    }


def describe_media(media) -> str:
    counts = {}
    for item in media:
        counts[item.kind] = counts.get(item.kind, 0) + 1
    names = {"image": "图片", "image_or_video": "图片或视频", "video": "视频", "file": "上传的文件"}
    return "、".join(f"{names[kind]} {count} 处" for kind, count in counts.items())


def describe_triage(triage: Triage) -> str:
    """给维护者看的一行：没过哪几条和几个关键字段。不含模型写的文字。"""
    answer = triage.answer
    rules = "、".join(str(rule) for rule in answer["failed_rules"]) or "无"
    return (f"没通过的规则 {rules}；类型 {answer['request_type']}，清晰度 {answer['clarity_score']}，"
            f"验证依据 {answer['verification']}，规模 {answer['size_bucket']} 约 {answer['estimated_lines']} 行，"
            f"排除类 {answer['exclusion']}；调了 {triage.attempts} 次模型")


# ---------------------------------------------------------------------------
# 第 5 步：留言、摘标签
#
# 留言的措辞和语言还没定（docs/checkpoint与监控.md"收尾和留言"），先用英文写最少的话。
# 模型判断不做时，留言只用校验过的字段拼：没过的规则换成固定的句子，问题列表经 quote_question 处理；
# 不贴模型的原话，也不引用 issue 原文（docs/接收哪些issue.md 第四节）。
# ---------------------------------------------------------------------------

START_TEXT = ("RepoAegis is working on this issue, using its title and description as they were "
              "when `{label}` was added by {sender}. Progress: {run_url}")
MEDIA_TEXT = ("RepoAegis did not start: the description contains {count} image(s), video(s) or attached file(s), "
              "which are not supported yet. Describe them in text and add `{label}` again. Details: {run_url}")
CHECK_FAILED_TEXT = ("RepoAegis did not start: the check before starting failed. "
                     "Add `{label}` again to retry. Details: {run_url}")
OPEN_PR_TEXT = ("RepoAegis did not start: it already opened {prs} for this issue, still open. Merge or close "
                "{them} first, then add `{label}` again to start over. Details: {run_url}")
REJECTED_HEAD = "RepoAegis did not start on this issue:"
REJECTED_QUESTIONS = "Please answer these in the description:"
REJECTED_TAIL = "Then add `{label}` again. Details: {run_url}"
# 没有要回答的问题时（提问、讨论这类），"Then" 没有前文（2026-12-01 实跑 #12）
REJECTED_TAIL_NO_QUESTIONS = ("If you meant to ask for a change to the repository, rewrite the issue as one and "
                              "add `{label}` again. Details: {run_url}")
AI_NOTE = "_This check was made by an AI model and can be wrong._"

# 规则 1 没过：按类型换一句固定的话，不引用原文
REQUEST_TYPE_TEXT = {
    "question": "it reads as a question; RepoAegis only handles requests to change the repository",
    "discussion": "it reads as a discussion; RepoAegis only handles requests to change the repository",
    "spam_or_noise": "it does not contain a request that RepoAegis can act on",
    "not_this_repo": "it seems to be about another project, not this repository",
}
RULE_TEXT = {
    2: "the description is not clear enough to tell what a correct fix looks like",
    3: ("there is no way to check the fix: no steps to reproduce with the actual result, "
        "no expected behavior and no acceptance criteria"),
    4: "the change looks too large for one run (more than about an hour of work or 100 changed lines)",
}
# 规则 5 没过：按排除类换一句
EXCLUSION_TEXT = {
    "security": "changes to security, authentication, permissions or personal data are not handled",
    "refactor": "large refactoring or architecture changes are not handled",
    "subjective": "subjective design or visual changes are not handled",
    "major_upgrade": "major upgrades of dependencies or frameworks are not handled",
    "needs_privileges": ("the task needs changes RepoAegis cannot make: CI workflows, secrets, "
                         "repository settings or other repositories"),
}


def comment_text(decision: Decision, event: Event, label: str, run_url: str) -> str:
    if decision.action == "start":
        text = START_TEXT.format(label=label, sender=event.sender, run_url=run_url)
    elif decision.stop_kind == "rejected":
        text = rejected_text(decision.triage, label, run_url)
    elif decision.stop_kind == "open_pr":
        prs = ", ".join(f"#{number}" for number in decision.open_prs)
        many = len(decision.open_prs) > 1
        text = OPEN_PR_TEXT.format(prs=f"pull requests {prs}" if many else f"pull request {prs}",
                                   them="them" if many else "it", label=label, run_url=run_url)
    elif decision.stop_kind == "check_failed":
        text = CHECK_FAILED_TEXT.format(label=label, run_url=run_url)
    else:
        text = MEDIA_TEXT.format(label=label, run_url=run_url, count=len(decision.media))
    return f"{text}\n\n{COMMENT_MARKER}"


def rejected_text(triage: Triage, label: str, run_url: str) -> str:
    answer = triage.answer
    if answer["request_type"] != "code_change":
        reasons, questions = [REQUEST_TYPE_TEXT[answer["request_type"]]], []
    else:
        reasons = [EXCLUSION_TEXT[answer["exclusion"]] if rule == 5 else RULE_TEXT[rule]
                   for rule in answer["failed_rules"]]
        questions = answer["questions"]
    parts = [REJECTED_HEAD + "\n" + "\n".join(f"- {reason}" for reason in reasons)]
    if questions:
        parts.append(REJECTED_QUESTIONS + "\n" + "\n".join(f"- {quote_question(q)}" for q in questions))
    tail = REJECTED_TAIL if questions else REJECTED_TAIL_NO_QUESTIONS
    parts += [tail.format(label=label, run_url=run_url), AI_NOTE]
    return "\n\n".join(parts)


def quote_question(text: str) -> str:
    """模型写的问题贴进留言前处理一下：并成一行；转义 HTML，藏不了注释和标签；
    @某人 包进反引号，不会通知到人（照 gh-aw）；图片语法拆掉，不会在留言里显示外部图片。"""
    text = " ".join(text.split())
    text = html.escape(text, quote=False)
    text = re.sub(r"(?<![\w`])@([A-Za-z0-9][A-Za-z0-9-]*(?:/[A-Za-z0-9._-]+)?)", r"`@\1`", text)
    return text.replace("![", "!\\[")


def respond(github: GitHub, repo: str, event: Event, decision: Decision, label: str, run_url: str) -> int | None:
    """开工或不开工都留一条说明并摘掉标签，返回留言的编号；安静结束时什么都不做。

    先留言再摘标签：留言失败时标签还在，维护者看得出这次没处理。标签已经不在（404）算摘过了。
    """
    if decision.action == "skip":
        return None
    created = github.post(f"/repos/{repo}/issues/{event.number}/comments",
                          {"body": comment_text(decision, event, label, run_url)})
    expect_ok(created, "在 issue 里留言", ok=(201,))
    removed = github.delete(f"/repos/{repo}/issues/{event.number}/labels/{urllib.parse.quote(label, safe='')}")
    expect_ok(removed, "摘掉标签", ok=(200, 404))
    return created.data["id"]


# ---------------------------------------------------------------------------
# 第 6 步：写结果
# ---------------------------------------------------------------------------

def write_snapshot(path: str, event: Event, run_id: str, comment_id: int | None) -> None:
    snapshot = {
        "issue": event.number,
        "labeler": event.sender,
        "labeled_at": event.updated_at,
        "run_id": run_id,
        "comment_id": comment_id,
        "created_at": datetime.now(UTC).isoformat(timespec="seconds"),
    }
    with open(path, "w", encoding="utf-8") as out:
        json.dump(snapshot, out, ensure_ascii=False, indent=2)


def write_content(path: str, content: dict) -> None:
    with open(path, "w", encoding="utf-8") as out:
        json.dump(content, out, ensure_ascii=False, indent=2)


def write_outputs(path: str, decision: Decision, event: Event, comment_id: int | None) -> None:
    # GITHUB_OUTPUT 每行一个 名字=值，值里不能有换行
    values = (
        ("action", decision.action),
        ("reason", decision.reason),
        ("labeler", event.sender),
        ("labeled_at", event.updated_at),
        ("comment_id", str(comment_id or "")),
    )
    with open(path, "a", encoding="utf-8") as out:
        for name, value in values:
            out.write(f"{name}={value.replace(chr(10), ' ')}\n")


def write_summary(path: str | None, decision: Decision) -> None:
    # 运行摘要显示在 Actions 运行页面上；安静结束的原因只在这里和日志里
    if path:
        with open(path, "a", encoding="utf-8") as out:
            out.write(f"### RepoAegis 开工前检查：{decision.action}\n\n{decision.reason}\n")


def main() -> None:
    env = os.environ
    repo = env["GITHUB_REPOSITORY"]
    label = env["LABEL"]
    run_url = f"{env.get('GITHUB_SERVER_URL', 'https://github.com')}/{repo}/actions/runs/{env['GITHUB_RUN_ID']}"
    github = GitHub(env["GITHUB_TOKEN"], env.get("GITHUB_API_URL", "https://api.github.com"))
    # 没配模型的钥匙就一开始报错退出：不留言、不摘标签，作业失败，在运行页面上显眼
    try:
        model = DeepSeek.from_env()
    except ValueError as exc:
        print(f"::error::{exc}：调用方工作流要在 secrets 里传 DEEPSEEK_API_KEY", flush=True)
        raise SystemExit(1) from None

    event = read_event(env["GITHUB_EVENT_PATH"])
    decision = decide(github, repo, event, label, lambda content: judge(model, content))
    print(f"{decision.action}: {decision.reason}", flush=True)
    comment_id = respond(github, repo, event, decision, label, run_url)
    if decision.action == "start":
        write_snapshot(env["SNAPSHOT_PATH"], event, env["GITHUB_RUN_ID"], comment_id)
        write_content(env["CONTENT_PATH"], decision.content)
    write_outputs(env["GITHUB_OUTPUT"], decision, event, comment_id)
    write_summary(env.get("GITHUB_STEP_SUMMARY"), decision)


if __name__ == "__main__":
    main()
