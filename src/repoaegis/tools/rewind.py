"""rewind 工具：agent 觉得这条路走不通时，退回到之前的某个回退点重来。

用户 2026-12-01 定的方案（依据见 docs/调研/运行中回退点.md 第六节方案 A）：agent 自己调这个工具，
存档和恢复文件由主程序做（repoaegis.snapshots），截对话由主循环做（repoaegis.loop）。

- agent 怎么知道有哪些点：主循环每存一个点，就在那一步最后一个工具结果末尾加一行 `[checkpoint 7 saved]`。
  选这种而不是"给工具一个列出点的命令"：点出现在对话里它当时做的事情旁边，agent 不用另外记"7 号是什么时候"，
  也少一次工具调用；每次看到这行字也提醒它有这个工具。点不存在、已作废时，报错里列出现在能退的编号。
- 退回时：文件恢复到那个点，对话截回到那个点之后，再追加一条 user 消息，写明退回到第几号点、
  之前的路为什么不行（agent 自己在 reason 里写）、哪些东西没有恢复。回退带一句教训是照 LATS、Reflexion
  （调研报告第四节）；截回前缀还能让 DeepSeek 的缓存照样命中。
- 限制（默认值，见下面的常量）：每次运行最多退 MAX_REWINDS 次；剩余时间不到 MIN_SECONDS_LEFT 不许退。
  被拒绝的调用（参数不对、次数用完、时间不够、点不存在、引用被改过）不算次数。
  用掉的时间和 token 照常累计，退回去不退还。
- 交卷被审查打回以后，不许退回到打回之前（见 repoaegis.snapshots 的 set_floor）。

成功时 ToolResult.details["rewound"] 为 True，并带上 message_count（对话截到几条）和 message
（追加的 user 消息），主循环看到就截对话。这一次调用本身的结果随即被截掉，模型看不到，只看到追加的消息。
"""

from collections.abc import Callable

from repoaegis.snapshots import CheckpointError, Snapshots
from repoaegis.tools import Tool, ToolResult

MAX_REWINDS = 3  # 默认值，待用户确认：每次运行最多回退几次
MIN_SECONDS_LEFT = 10 * 60  # 默认值，待用户确认：剩余时间不到这么多秒就不许回退，免得退回去来不及重做
MAX_REASON_CHARS = 2000  # 默认值，待用户确认：reason 最长多少字符，和审查意见一条的上限同一个量级

NAME = "rewind"
DESCRIPTION = f"""Go back to an earlier checkpoint when the approach you have been trying is not working and you want to start over from an earlier point.
* After each step that changed files in the repository, a line like `[checkpoint 7 saved]` is added to the end of that step's tool result. Checkpoint 0 is the repository as it was when you started.
* Rewinding restores the repository files to that checkpoint (files created after it are deleted; files ignored by .gitignore are left as they are) and removes everything after that checkpoint from this conversation. Installed packages, git commits, the git staging area and changes outside the repository are NOT undone.
* In `reason`, say what you tried after the checkpoint and why it did not work. It is shown to you after the rewind so that you do not repeat the same approach.
* At most {MAX_REWINDS} rewinds per run, and none when fewer than {MIN_SECONDS_LEFT // 60} minutes are left. Time and tokens already used still count. After the reviewer has sent your submission back for changes, you cannot rewind to before that.
* Any other tool calls after `rewind` in the same reply are not run."""
PARAMETERS = {
    "type": "object",
    "properties": {
        "checkpoint": {"type": "integer", "minimum": 0, "description": "Number of the checkpoint to go back to."},
        "reason": {"type": "string",
                   "description": f"What you tried after that checkpoint and why it did not work. "
                                  f"At most {MAX_REASON_CHARS} characters."},
    },
    "required": ["checkpoint", "reason"],
    "additionalProperties": False,
}

MESSAGE = """You rewound to checkpoint {number}. Everything after that checkpoint has been removed from this conversation.
The approach you tried after checkpoint {number} did not work. Your reason:
{reason}

The repository files are back to how they were at checkpoint {number}: files created after it were deleted, and files ignored by .gitignore were left as they are.{mismatch}
NOT undone: installed packages, git commits, the git staging area, and changes outside the repository.
Time and tokens used on that approach still count. Rewinds left: {left}.
Take a different approach this time."""
MISMATCH = ("\nWarning: after restoring, the files still differ from the checkpoint in some way. "
            "Run `git status` to check before you continue.")


class Rewind:
    """snapshots 是主程序的回退点；time_left 返回这次运行还剩多少秒，为 None 时不限（单元测试用）。"""

    def __init__(self, snapshots: Snapshots, time_left: Callable[[], float] | None = None,
                 max_rewinds: int = MAX_REWINDS, min_seconds_left: float = MIN_SECONDS_LEFT):
        self._snapshots = snapshots
        self._time_left = time_left
        self._max = max_rewinds
        self._min_left = min_seconds_left
        self.used = 0

    def tool(self) -> Tool:
        return Tool(NAME, DESCRIPTION, PARAMETERS, self.run)

    def run(self, args: dict) -> ToolResult:
        number, reason = args.get("checkpoint"), args.get("reason")
        unknown = [name for name in args if name not in PARAMETERS["properties"]]
        if unknown:
            return _refused(f"unknown argument `{unknown[0]}`.", "arguments")
        # bool 也是 int 的子类，要单独排除
        if isinstance(number, bool) or not isinstance(number, int) or number < 0:
            return _refused(f"`checkpoint` must be a non-negative integer, got {number!r}.", "arguments")
        if not isinstance(reason, str) or not reason.strip():
            return _refused("`reason` must say what you tried and why it did not work.", "arguments")
        if len(reason) > MAX_REASON_CHARS:
            return _refused(f"`reason` is {len(reason)} characters; the limit is {MAX_REASON_CHARS}.", "arguments")
        if self.used >= self._max:
            return _refused(f"you have already rewound {self.used} times, the most allowed in one run. "
                            f"Continue from where you are.", "limit")
        if self._time_left is not None:
            left = self._time_left()
            if left < self._min_left:
                return _refused(f"only {max(left, 0) / 60:.1f} minutes are left in this run; rewinding needs at "
                                f"least {self._min_left / 60:g}. Continue from where you are.", "time")
        try:
            point, files_match = self._snapshots.restore(number)
        except CheckpointError as exc:
            return _refused(str(exc), "checkpoint")
        except RuntimeError as exc:
            # read-tree 会先检查完再动文件，失败时一般什么都没改；万一改了一半，让 agent 自己看
            return _refused(f"restoring the files failed, so the rewind did not happen ({exc}). Some files may "
                            f"have been changed; run `git status` to check.", "git")
        self.used += 1
        left = self._max - self.used
        message = MESSAGE.format(number=number, reason=reason.strip(), left=left,
                                 mismatch="" if files_match else MISMATCH)
        return ToolResult(f"Rewound to checkpoint {number}.",
                          details={"rewound": True, "checkpoint": number, "reason": reason.strip(),
                                   "message_count": point.message_count, "checkpoint_step": point.step,
                                   "commit": point.commit, "files_match": files_match,
                                   "rewinds_used": self.used, "rewinds_left": left, "message": message})


def _refused(text: str, why: str) -> ToolResult:
    return ToolResult(f"Error: cannot rewind: {text}", error=True, details={"rewound": False, "refused": why})
