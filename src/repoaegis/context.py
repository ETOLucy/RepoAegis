"""上下文管理：每次调模型之前，把完整对话换成"这次发给模型的对话"。

用户 2026-12-01 定的设计，依据见 docs/调研/上下文管理与缓存成本.md。要点：DeepSeek 命中缓存的输入价是
未命中的 1/50，缓存要求整段对上已经存好的开头；改动对话中间任何一处，改动点之后全部按未命中价算。
所以默认全保留，另外三种做法给评测做对比实验用，用环境变量 REPOAEGIS_CONTEXT 切换：

- keep_all（默认）：全保留，发给模型的就是完整对话。基线。
- source_reduction：在源头把新进来的工具输出变短（bash 截断阈值和首尾长度、编辑器查看上限调小），
  截掉的全文照样存文件给路径。只影响新追加的内容，不改历史，不破坏缓存。这一种不经过本模块的转换，
  由 agent.py 按 bash_options()、editor_options() 把阈值传给工具。
- mask_every_step：每一步都把最近 KEEP_RECENT 条以外的工具输出换成占位文字。每步都改动历史，
  缓存每步都失效，是用来实测"破坏缓存反而更贵"的对照组。
- mask_batched：照 Anthropic 上下文编辑的 clear_tool_uses。"可遮蔽的旧工具输出"（最近 KEEP_RECENT 条以外、
  还没遮蔽、换成占位能变短的）估算超过 TRIGGER_TOKENS 才动手，并且这一次至少能少发 CLEAR_AT_LEAST_TOKENS
  才动，清不够就不动（Anthropic 文档的说法：判断这次清理值不值得破坏缓存）。动手就把这些全部遮蔽。
- 摘要压缩这一轮不做。

转换必须遵守：
- 主循环里的 messages 和轨迹仍是完整原文；这里返回一份新的列表，不改原来的消息。
- 只替换 tool 消息的 content，不删消息：工具调用和它的结果成对保留，否则接口会拒绝。
- assistant 消息（含思考内容 reasoning_content 和 tool_calls）、system 和第一条 user 消息都不动。
  DeepSeek 要求之前的思考内容原样回传，它也在缓存的开头里。

占位文字（用户定的方向：能找回原文）：被遮蔽的工具输出先把原文写进 OUTPUT_DIR/context/<tool_call_id>.txt
（容器里 agent 能用 sed、grep 读到），同一条只写一次；占位是一行英文，写工具名、简要参数、退出码或是否出错、
原文行数、原文路径和一句"要看就读这个文件"。占位不比原文短的不遮蔽（越遮越长没有意义）。
原文末尾有主循环加的 `[checkpoint N saved]` 提示时，提示留在占位后面：agent 靠它知道能退回哪个点。

遮蔽是持久的：一条消息被遮蔽以后，之后每一步都发同样的占位文字，发出去的开头逐字不变，缓存才能重新命中。
两种遮蔽做法都这样（mask_every_step 每步都有新的消息变旧，所以每步仍会改动历史）。

和回退（rewind）的关系：回退是截短完整对话本身，遮蔽只改发给模型的那一份。遮蔽记录挂在完整对话里那条
tool 消息对象本身上；每次转换前先扔掉"消息已不在对话里"的记录，所以被回退截掉的消息上的遮蔽自动作废，
之后同一位置追加的新消息是新对象，不会被误认。还留在对话里的消息保持遮蔽，即使回退后它又落进了最近
KEEP_RECENT 条：这样回退后发出去的开头和回退前一样，缓存照样命中。被截掉那些消息的原文文件留在磁盘上，不删。

和交卷后审查的关系：审查者另起一段对话，不经过这里；打回时追加的 user 消息和补上的 tool 结果照常参与遮蔽。

每次真正遮蔽时，主循环往轨迹写一条 context_edit 事件（字段见 repoaegis.langfuse_upload 的说明）。
token 只用字符数估算，不调接口数：系数 TOKENS_PER_CHAR。
"""

import json
import os
import re
from dataclasses import dataclass

ENV_NAME = "REPOAEGIS_CONTEXT"
STRATEGIES = {
    "keep_all": "全保留：发给模型的就是完整对话（基线）",
    "source_reduction": "源头减小：新进来的工具输出截得更短，截掉的全文存文件给路径，历史不改",
    "mask_every_step": "每步遮蔽：每一步都把最近几条以外的工具输出换成占位文字（破坏缓存的对照组）",
    "mask_batched": "攒批遮蔽：可遮蔽的旧工具输出攒够一批、并且这次能清掉足够多才遮蔽，遮蔽后保持不变",
}
DEFAULT_STRATEGY = "keep_all"
MASKING = ("mask_every_step", "mask_batched")

# ---- 遮蔽的参数（默认值，实验时调）----
KEEP_RECENT = 10  # 默认值，实验时调：最近几条工具输出不遮蔽。照 The Complexity Trap（arXiv 2508.21433）的 10
TRIGGER_TOKENS = 20_000  # 默认值，实验时调：攒批遮蔽时，可遮蔽的旧工具输出估算超过这么多 token 才动手
CLEAR_AT_LEAST_TOKENS = 5_000  # 默认值，实验时调：攒批遮蔽时，这一次至少能少发这么多 token 才动手
# 默认值，实验时调：1 个字符算多少 token。DeepSeek 文档（api-docs.deepseek.com/quick_start/token_usage，
# 2026-12-01 打开核实）写 1 个英文字符约 0.3 token、1 个中文字符约 0.6 token；工具输出几乎全是英文和代码，取 0.3
TOKENS_PER_CHAR = 0.3

# ---- 源头减小的参数（默认值，实验时调）：各取现在的约 40% ----
REDUCED_BASH_OUTPUT_LIMIT = 4_000  # 默认值，实验时调：现在 10000
REDUCED_BASH_HEAD_CHARS = 2_000  # 默认值，实验时调：现在 5000
REDUCED_BASH_TAIL_CHARS = 2_000  # 默认值，实验时调：现在 5000
REDUCED_EDITOR_VIEW_CHARS = 6_000  # 默认值，实验时调：现在 16000，取 37.5%，约 100 行代码

CONTEXT_DIR = "context"  # 被遮蔽的原文放在 OUTPUT_DIR 下的这个目录
COMMAND_CHARS = 120  # 占位里 bash 命令最多写多少字符
ARGUMENT_CHARS = 120  # 占位里其他工具的参数最多写多少字符
# 主循环加在那一步最后一条消息末尾的提示，格式见 repoaegis.loop.CHECKPOINT_HINT
HINT = re.compile(r"\n\n\[checkpoint \d+ saved\]\Z")
BASH_EXIT = re.compile(r"Exit code: (-?\d+)")


def estimate_tokens(chars: int) -> int:
    return round(chars * TOKENS_PER_CHAR)


def placeholder(name: str, arguments: str, content: str, saved_to: str) -> str:
    """被遮蔽的工具输出换成的文字：一行英文占位，原文末尾有回退点提示就接在后面。"""
    hint = HINT.search(content)
    body = content[:hint.start()] if hint else content
    line = (f"[Old output of {name or 'unknown tool'} removed to save context: {_call_brief(name, arguments)}; "
            f"{_status(name, body)}; {len(body.splitlines())} lines. The original output is saved in {saved_to}; "
            "read the file if you need it.]")
    return line + (hint.group(0) if hint else "")


def render(messages: list[dict], masked: dict[int, str]) -> list[dict]:
    """完整对话 → 发给模型的对话。masked：第几条消息 → 原文存放路径。只换这些 tool 消息的 content。

    langfuse_upload 重放轨迹时也用它，所以只看对话本身，不看别的状态：同样的输入一定得到同样的文字。
    """
    if not masked:
        return list(messages)
    calls = _calls(messages)
    sent = []
    for index, message in enumerate(messages):
        saved_to = masked.get(index)
        if saved_to is not None and message.get("role") == "tool":
            name, arguments = calls.get(message.get("tool_call_id"), ("", ""))
            message = {**message, "content": placeholder(name, arguments, message.get("content") or "", saved_to)}
        sent.append(message)
    return sent


@dataclass(frozen=True)
class Prepared:
    """一次转换的结果。"""
    messages: list[dict]  # 这次发给模型的对话
    edit: dict | None = None  # 这次新遮蔽了东西就是 context_edit 事件（不含 time，主循环写轨迹时补），否则 None
    warning: str | None = None  # 原文没能写进文件时的说明；那几条这次不遮蔽


@dataclass(frozen=True)
class _Masked:
    message: dict  # 完整对话里那条 tool 消息对象本身
    saved_to: str


class Context:
    """一次运行的上下文管理。strategy 是 STRATEGIES 里的一种；output_dir 是 OUTPUT_DIR。"""

    def __init__(self, strategy: str = DEFAULT_STRATEGY, output_dir: str = "", keep_recent: int = KEEP_RECENT,
                 trigger_tokens: int = TRIGGER_TOKENS, clear_at_least_tokens: int = CLEAR_AT_LEAST_TOKENS):
        if strategy not in STRATEGIES:
            raise ValueError(f"{ENV_NAME} 只能是 {', '.join(STRATEGIES)} 之一，收到 {strategy!r}")
        if strategy in MASKING and not output_dir:
            raise ValueError("遮蔽要把原文存进输出目录，output_dir 不能为空")
        if keep_recent < 0:
            raise ValueError(f"keep_recent 不能是负数，收到 {keep_recent}")
        self.strategy = strategy
        self.keep_recent = keep_recent
        self.trigger_tokens = trigger_tokens
        self.clear_at_least_tokens = clear_at_least_tokens
        self._dir = os.path.join(output_dir, CONTEXT_DIR)
        # id(消息对象) → 遮蔽记录。记录里存着消息对象本身，对象活着，id 就不会被别的对象复用
        self._masked: dict[int, _Masked] = {}

    @classmethod
    def from_env(cls, env, output_dir: str) -> "Context":
        """读环境变量 REPOAEGIS_CONTEXT，没设就是 keep_all；值不认识就抛 ValueError，不悄悄换成默认。"""
        return cls((env.get(ENV_NAME) or DEFAULT_STRATEGY).strip(), output_dir)

    def describe(self) -> dict:
        """写进轨迹 run_start 的 context 字段：所用的做法和参数。"""
        info = {"strategy": self.strategy, "description": STRATEGIES[self.strategy]}
        if self.strategy == "source_reduction":
            info |= {"bash_output_limit": REDUCED_BASH_OUTPUT_LIMIT, "bash_head_chars": REDUCED_BASH_HEAD_CHARS,
                     "bash_tail_chars": REDUCED_BASH_TAIL_CHARS, "editor_view_chars": REDUCED_EDITOR_VIEW_CHARS}
        if self.strategy in MASKING:
            info |= {"keep_recent": self.keep_recent, "tokens_per_char": TOKENS_PER_CHAR}
        if self.strategy == "mask_batched":
            info |= {"trigger_tokens": self.trigger_tokens, "clear_at_least_tokens": self.clear_at_least_tokens}
        return info

    def bash_options(self) -> dict:
        """传给 repoaegis.tools.bash.Bash 的截断参数；只有 source_reduction 才有。"""
        if self.strategy != "source_reduction":
            return {}
        return {"output_limit": REDUCED_BASH_OUTPUT_LIMIT, "head_chars": REDUCED_BASH_HEAD_CHARS,
                "tail_chars": REDUCED_BASH_TAIL_CHARS}

    def editor_options(self) -> dict:
        """传给 repoaegis.tools.editor.Editor 的查看上限；只有 source_reduction 才有。"""
        return {"max_view_chars": REDUCED_EDITOR_VIEW_CHARS} if self.strategy == "source_reduction" else {}

    def prepare(self, messages: list[dict], step: int) -> Prepared:
        """调模型之前调用：决定这一步要不要新遮蔽，返回这次发给模型的对话。"""
        if self.strategy not in MASKING:
            return Prepared(messages)
        # 回退截掉的消息已不在对话里，它们的遮蔽记录作废
        alive = {id(message) for message in messages}
        self._masked = {key: record for key, record in self._masked.items() if key in alive}

        calls = _calls(messages)
        tools = [index for index, message in enumerate(messages) if message.get("role") == "tool"]
        old = tools[:max(0, len(tools) - self.keep_recent)]
        new = []  # (第几条, 原文, 存放路径, 占位文字)
        failed = []  # 原文没能存进文件的，写进警告
        taken = set()  # 这一轮已经分给别的消息的路径
        for index in old:
            message = messages[index]
            if id(message) in self._masked:
                continue
            content = message.get("content") or ""
            try:
                saved_to = _target(self._dir, _file_name(message.get("tool_call_id"), index), content, taken)
            except OSError as exc:
                failed.append(f"第 {index} 条消息（{type(exc).__name__}: {exc}）")
                continue
            taken.add(saved_to)
            name, arguments = calls.get(message.get("tool_call_id"), ("", ""))
            text = placeholder(name, arguments, content, saved_to)
            if len(text) < len(content):
                new.append((index, content, saved_to, text))

        if new and self.strategy == "mask_batched":
            maskable = estimate_tokens(sum(len(content) for _, content, _, _ in new))
            saving = estimate_tokens(sum(len(content) - len(text) for _, content, _, text in new))
            if maskable <= self.trigger_tokens or saving < self.clear_at_least_tokens:
                new = []

        edit = warning = None
        masked = []
        for index, content, saved_to, text in new:
            try:
                _save(saved_to, content)
            except OSError as exc:
                failed.append(f"{saved_to}（{type(exc).__name__}: {exc}）")
                continue
            message = messages[index]
            self._masked[id(message)] = _Masked(message, saved_to)
            name, _ = calls.get(message.get("tool_call_id"), ("", ""))
            masked.append(({"tool_call_id": message.get("tool_call_id"), "tool": name, "chars": len(content),
                            "saved_to": saved_to}, len(content) - len(text)))
        if masked:
            edit = {"type": "context_edit", "step": step, "strategy": self.strategy,
                    "masked": [item for item, _ in masked], "chars_removed": sum(cut for _, cut in masked)}
        if failed:
            warning = f"第 {step} 步调模型之前，{len(failed)} 条工具输出的原文没能存进文件，这次不遮蔽：{'；'.join(failed)}"

        positions = {id(message): index for index, message in enumerate(messages)}
        current = {positions[key]: record.saved_to for key, record in self._masked.items()}
        return Prepared(render(messages, current), edit, warning)


def _calls(messages: list[dict]) -> dict[str, tuple[str, str]]:
    """对话里所有工具调用：调用编号 → (工具名, 参数原文)。"""
    calls = {}
    for message in messages:
        for call in message.get("tool_calls") or []:
            if isinstance(call, dict):
                function = call.get("function") or {}
                calls[call.get("id")] = (function.get("name") or "", function.get("arguments") or "")
    return calls


def _call_brief(name: str, arguments: str) -> str:
    """占位里的简要参数：bash 写命令，编辑器写命令和路径，其他工具写"名字=值"。都压成一行、截短。"""
    try:
        parsed = json.loads(arguments) if arguments.strip() else {}
    except json.JSONDecodeError:
        parsed = None
    if not isinstance(parsed, dict):
        return f"arguments {_shorten(arguments, ARGUMENT_CHARS)}"
    if name == "bash":
        return f"command `{_shorten(str(parsed.get('command', '')), COMMAND_CHARS)}`"
    if name == "str_replace_editor":
        brief = f"{parsed.get('command', '')} {parsed.get('path', '')}".strip()
        if parsed.get("view_range") is not None:
            brief += f" lines {parsed['view_range']}"
        return _shorten(brief, ARGUMENT_CHARS * 2)
    if not parsed:
        return "no arguments"
    return _shorten(" ".join(f"{key}={value}" for key, value in parsed.items()), ARGUMENT_CHARS)


def _status(name: str, body: str) -> str:
    """退出码或是否出错：从原文开头看，各工具出错时都以 "Error:" 开头，bash 正常结束时以 "Exit code: N" 开头。"""
    if body.startswith("Error:"):
        return "error"
    if name == "bash":
        if body.startswith(("Command timed out", "Command was killed")):
            return "timed out"
        match = BASH_EXIT.match(body)
        if match:
            return f"exit code {match.group(1)}"
    return "ok"


def _shorten(text: str, limit: int) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[:limit] + "..."


def _file_name(call_id, index: int) -> str:
    """调用编号做文件名，只留字母、数字、点、横线、下划线；没有编号就用第几条消息。"""
    return re.sub(r"[^A-Za-z0-9_.-]", "_", call_id) if isinstance(call_id, str) and call_id else f"message-{index}"


def _encode(content: str) -> bytes:
    return content.encode("utf-8", errors="backslashreplace")


def _target(directory: str, base: str, content: str, taken: set[str]) -> str:
    """原文存放路径：<base>.txt；已有同名文件但内容不同（调用编号重复了）、或这一轮已分给别的消息，
    就换成 <base>-2.txt、-3……。真实的 DeepSeek 调用编号不重复，这是防万一。"""
    data = _encode(content)
    for number in range(1, 1000):
        path = os.path.join(directory, f"{base}.txt" if number == 1 else f"{base}-{number}.txt")
        if path in taken:
            continue
        try:
            with open(path, "rb") as file:
                if file.read() == data:
                    return path
        except OSError:
            return path  # 没有这个文件；其他读不了的情况（比如目录建不起来）交给写文件时报出真正的原因
    raise OSError(f"{directory} 里 {base} 开头的文件太多")


def _save(path: str, content: str) -> None:
    """原文写进文件；内容一样的文件已经有了就不再写（同一条只写一次）。"""
    if os.path.exists(path):
        return
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as file:
        file.write(_encode(content))
