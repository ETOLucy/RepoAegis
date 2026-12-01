"""agent 主循环：把对话交给模型，执行模型要的工具，结果交回模型，直到交卷或到上限。

照 mini-swe-agent 的设计自己写（2026-10-25 定）。怎么结束、设哪些上限（2026-10-31 定，见
docs/agent怎么干活.md 第一节）：

- agent 交卷（submit 返回 details["submitted"]）就正常结束；交上的补丁是空的算"交卷了但没有改动"。
- 回复里没有工具调用就打回去提醒，连续 3 次按出错结束：DeepSeek 不能强制模型调用工具。
- 用时累计 60 分钟、token 累计到上限就停。上限按 token 总数算、往宽了设是 10-31 定的；
  默认 2000 万是暂填的，要在测试仓库实测一次运行用多少再定。每次调模型之前检查，所以最后一次回复要的工具照样执行完，
  刚好在这一步交卷算交上（照 OpenHands）。seconds_used 是开工前已经用掉的时间，以后从 checkpoint 接着做时用。
- token 按账单算：每次调用的输入（含命中缓存的）加输出（含思考的），不按钱算。
- 不设步数上限，不做卡死检测，不做摘要。
- 模型调用失败（临时错误由模型那边自己重试，重试完还失败）或对话超长，按出错结束。
- 工具抛异常说明环境坏了，按出错结束（见 repoaegis.tools）。

交卷后的钩子 on_submit（2026-12-01 为交卷后审查加，见 repoaegis.review）：交卷那一刻调用它，
它返回 AfterSubmit。带着文字就把文字作为一条 user 消息追加进对话、接着循环（打回去再改）；不带就照常结束。
- 整次运行仍只有一个 run_end；钩子自己调模型用的 token 也算进上限，用时本来就在同一个时钟里。
- 同一条回复里交卷之后的工具调用没有执行；打回时要给每个补一条"没有执行"的工具结果，
  否则对话里的工具调用缺结果，下一次调模型会被接口拒绝。
- 打回以后没能再交卷（超时、到上限、出错），按打回前交上的那一版结束：那一版的补丁和汇报已经写进输出目录，
  不该因为多审了一次而作废。发布时要用输出目录里的补丁，不能用工作区，工作区里是改到一半的样子。
- 钩子自己抛异常时按已交卷结束，记一条出错说明。

运行中的回退点 checkpoints（2026-12-01 加，存档和恢复文件见 repoaegis.snapshots，工具见 repoaegis.tools.rewind）：
- 开工时存第 0 号点；之后每一步的工具全部执行完再存，文件没变就不存。存了就在这一步最后一条消息末尾加
  `[checkpoint N saved]`，并写一条 checkpoint 事件。存失败只记一条警告，不影响运行。
- rewind 工具成功时，同一回复里它后面的工具调用不执行（记成跳过），对话截回到那个点存下时的长度，
  再追加工具给的那条 user 消息，写一条 rewind 事件。之前的记录一条不改，照 Codex 只追加标记。
  这一步不再存点：文件已经和那个点一样。
- 交卷被打回时：先 set_floor（不许退回到打回之前），再强制存一个点，提示加在打回消息的末尾。
- 用时、token 照常累计，回退不退还；轨迹里被截掉的那一段，由 langfuse_upload 按 rewind 事件标成丢弃。

上下文管理 context（2026-12-01 加，见 repoaegis.context）：每次调模型之前，由它把完整对话换成这次发给模型的那份；
messages 和轨迹仍是完整原文，回退照样截 messages 本身。它这一步新遮蔽了东西，就先写一条 context_edit 事件、
打一行日志，再调模型。不给就是全保留。

每一步写进轨迹文件（格式见 repoaegis.langfuse_upload 的说明），同时往标准输出打一行，
在 Actions 页面上能实时看到。轨迹的第一行 run_start 由调用方写，它知道仓库、issue 这些信息。
"""

import json
import os
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone

from repoaegis.context import Context
from repoaegis.snapshots import Snapshots
from repoaegis.tools import Tool, call_tool

DEFAULT_SECONDS = 60 * 60
DEFAULT_TOKENS = 20_000_000  # 暂填，实测后再定
NO_TOOL_REPLIES = 3
# 交给模型的输出被截断时，轨迹里记完整输出；超过这么大就不记了。实测 Langfuse 云服务一个字段 2MB 能收下
FULL_OUTPUT_BYTES = 2 * 1024 * 1024

NO_TOOL_MESSAGE = ("Your last reply did not call any tool. Every reply must call exactly the tools you need next. "
                   "When the work is done, or you decide not to change anything, call `submit`.")
SKIPPED_TEXT = "Not run: `submit` earlier in this reply submitted the work."
SKIPPED_REWIND_TEXT = "Not run: `rewind` earlier in this reply went back to an earlier checkpoint."
CHECKPOINT_HINT = "[checkpoint {number} saved]"


@dataclass(frozen=True)
class ModelReply:
    """模型的一次回复。由调模型的那部分代码填好交给循环。"""
    message: dict  # 接口返回的 assistant 消息原样：content、reasoning_content、tool_calls
    usage: dict  # 接口原样返回的用量
    finish_reason: str | None = None
    retries: int = 0  # 临时错误重试了几次
    first_token: str | None = None  # 开始出字的时间，流式调用才有


class ModelError(Exception):
    """调模型失败，循环按出错结束。kind 区分原因：context_too_long（对话超长）、failed（其余）。"""

    def __init__(self, kind: str, message: str, retries: int = 0):
        super().__init__(message)
        self.kind = kind
        self.retries = retries


# 调模型：收到整段对话、工具定义、最多还能用多少秒，返回一次回复，失败抛 ModelError
Model = Callable[[list[dict], list[dict], float], ModelReply]


@dataclass(frozen=True)
class Limits:
    seconds: float = DEFAULT_SECONDS
    tokens: int = DEFAULT_TOKENS

    def describe(self) -> str:
        """写进轨迹 run_start 的一句话。"""
        return (f"累计用时 {self.seconds / 60:g} 分钟，累计 {self.tokens:,} token，"
                f"连续 {NO_TOOL_REPLIES} 次不调用工具按出错结束")


@dataclass(frozen=True)
class Outcome:
    outcome: str  # repoaegis.langfuse_upload.OUTCOMES 里的一种
    reason: str


@dataclass(frozen=True)
class AfterSubmit:
    """交卷后钩子的回答。"""
    message: str | None = None  # 不为 None：作为 user 消息追加进对话，接着循环；为 None：照常结束
    tokens: int = 0  # 钩子自己调模型用掉的 token，算进这次运行的上限


# 交卷后的钩子：收到 submit 交卷那次的 details（含 has_changes、patch_path、report_path）和这次运行还剩的秒数
OnSubmit = Callable[[dict, float], AfterSubmit]


class Trajectory:
    """轨迹文件：每行一个 JSON。每写一行就刷到磁盘，进程被强杀时前面的记录还在。"""

    def __init__(self, path: str):
        self.path = path

    def write(self, event: dict) -> None:
        with open(self.path, "a", encoding="utf-8") as file:
            file.write(json.dumps(event, ensure_ascii=False) + "\n")


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass
class _State:
    started: float  # 本次运行开始时 clock() 的值
    seconds_used: float  # 之前几次运行用掉的时间
    tokens: int = 0
    no_tool_replies: int = 0
    step: int = 0
    outcome: Outcome | None = None
    sent_back: Outcome | None = None  # 交卷后被钩子打回时，那次交卷的结局


def run(model: Model, tools: dict[str, Tool], messages: list[dict], trajectory: Trajectory,
        limits: Limits = Limits(), seconds_used: float = 0.0,
        clock: Callable[[], float] = time.monotonic, log: Callable[[str], None] = print,
        on_submit: OnSubmit | None = None, checkpoints: Snapshots | None = None,
        context: Context | None = None) -> Outcome:
    """跑到结束，返回结局。messages 是开头的系统提示和任务，循环往里追加，回退时截短。

    on_submit 是交卷后的钩子，checkpoints 是运行中的回退点，context 是上下文管理，见模块说明；都可以不给。
    """
    specs = [tool.spec() for tool in tools.values()]
    state = _State(started=clock(), seconds_used=seconds_used)
    _save(checkpoints, messages, state, trajectory, log)  # 第 0 号点：开工那一刻
    try:
        while state.outcome is None:
            state.outcome = _step(model, tools, specs, messages, trajectory, limits, state, clock, log, on_submit,
                                  checkpoints, context)
    except Exception as exc:  # 循环自己的毛病也要留下结局，收尾作业才知道发生了什么
        state.outcome = Outcome("error", f"主循环出错：{type(exc).__name__}: {exc}")
    if state.sent_back and state.outcome.outcome not in ("submitted", "no_change"):
        state.outcome = Outcome(state.sent_back.outcome,
                                f"{state.sent_back.reason}；被打回修改后没能再交卷（{state.outcome.reason}），"
                                f"按打回前交上的那一版算")
    trajectory.write({"type": "run_end", "time": now(), "outcome": state.outcome.outcome,
                      "reason": state.outcome.reason, "report": ""})
    log(f"结束：{state.outcome.outcome}，{state.outcome.reason}")
    return state.outcome


def _step(model, tools, specs, messages, trajectory, limits, state, clock, log, on_submit=None,
          checkpoints=None, context=None) -> Outcome | None:
    """走一步：检查上限 → 换出这次发给模型的对话 → 调模型 → 执行工具。返回结局表示结束，None 表示继续。"""
    elapsed = state.seconds_used + clock() - state.started
    if elapsed >= limits.seconds:
        return _stop(trajectory, log, "timeout", f"累计用时 {elapsed / 60:.1f} 分钟，达到 {limits.seconds / 60:g} 分钟上限")
    if state.tokens >= limits.tokens:
        return _stop(trajectory, log, "limit", f"累计用了 {state.tokens:,} token，达到 {limits.tokens:,} 上限")

    state.step += 1
    sent = _prepare(context, messages, state, trajectory, log)
    start, tick = now(), clock()
    try:
        reply = model(sent, specs, limits.seconds - elapsed)
    except ModelError as exc:
        trajectory.write({"type": "model_call", "step": state.step, "start": start, "end": now(),
                          "retries": exc.retries, "error": f"{exc.kind}: {exc}"})
        if exc.kind == "context_too_long":
            return Outcome("error", f"对话超过了模型能接收的长度：{exc}")
        return Outcome("error", f"调用模型失败（重试 {exc.retries} 次后）：{exc}")
    event = {"type": "model_call", "step": state.step, "start": start, "end": now(), "response": reply.message,
             "usage": reply.usage, "finish_reason": reply.finish_reason, "retries": reply.retries}
    if reply.first_token:
        event["first_token"] = reply.first_token
    trajectory.write(event)
    state.tokens += (reply.usage.get("prompt_tokens") or 0) + (reply.usage.get("completion_tokens") or 0)
    messages.append(reply.message)
    calls = reply.message.get("tool_calls") or []
    log(f"[第 {state.step} 步] 调模型 {clock() - tick:.1f} 秒，{len(calls)} 个工具调用，累计 {state.tokens:,} token")

    if not calls:
        state.no_tool_replies += 1
        if state.no_tool_replies >= NO_TOOL_REPLIES:
            return Outcome("error", f"模型连续 {NO_TOOL_REPLIES} 次回复都没有调用工具")
        messages.append({"role": "user", "content": NO_TOOL_MESSAGE})
        _note(trajectory, log, f"第 {state.step} 步的回复没有调用工具，已提醒（连续第 {state.no_tool_replies} 次）",
              "WARNING")
        return None
    state.no_tool_replies = 0

    for index, call in enumerate(calls):
        function = call.get("function") or {}
        name, arguments = function.get("name") or "", function.get("arguments") or ""
        start, tick = now(), clock()
        try:
            result = call_tool(tools, name, arguments)
        except Exception as exc:
            trajectory.write({"type": "tool_call", "step": state.step, "call_id": call.get("id"), "name": name,
                              "arguments": arguments, "start": start, "end": now(),
                              "text": f"{type(exc).__name__}: {exc}", "error": True, "details": {}})
            return Outcome("error", f"工具 {name} 执行时环境出错：{type(exc).__name__}: {exc}")
        event = {"type": "tool_call", "step": state.step, "call_id": call.get("id"), "name": name,
                 "arguments": arguments, "start": start, "end": now(), "text": result.text,
                 "error": result.error, "details": result.details}
        full = _full_output(result.details)
        if full is not None:
            event["full_output"] = full
        trajectory.write(event)
        messages.append({"role": "tool", "tool_call_id": call.get("id"), "content": result.text})
        log(f"[第 {state.step} 步] {name} {clock() - tick:.1f} 秒{_status(result)}：{_brief(arguments)}")

        if result.details.get("submitted"):
            outcome = (Outcome("submitted", "agent 交卷了") if result.details.get("has_changes")
                       else Outcome("no_change", "agent 交卷了，没有改动代码"))
            skipped = calls[index + 1:]
            after = _after_submit(on_submit, result.details, limits, state, clock, trajectory, log)
            if after.message is None:
                if skipped:
                    _note(trajectory, log, f"已交卷，同一回复里后面的 {len(skipped)} 个工具调用没有执行")
                return outcome
            # 打回去再改：没执行的工具调用补上结果，再追加打回的消息
            _skip(skipped, SKIPPED_TEXT, messages, trajectory, state)
            messages.append({"role": "user", "content": after.message})
            state.sent_back = outcome
            log(f"[第 {state.step} 步] 交卷后被打回，接着改")
            if checkpoints is not None:
                # 不许退回到打回之前；强制存一个点，agent 至少能退回到刚收到审查意见的时候
                checkpoints.set_floor()
                _save(checkpoints, messages, state, trajectory, log, force=True)
            return None

        if result.details.get("rewound"):
            _rewind(result.details, calls[index + 1:], messages, trajectory, state, log)
            return None
    _save(checkpoints, messages, state, trajectory, log)
    return None


def _prepare(context, messages, state, trajectory, log) -> list[dict]:
    """这次发给模型的对话。新遮蔽了东西就写 context_edit 事件；原文没能存进文件只记警告，那几条这次不遮蔽。"""
    if context is None:
        return messages
    prepared = context.prepare(messages, state.step)
    if prepared.warning:
        _note(trajectory, log, prepared.warning, "WARNING")
    if prepared.edit:
        edit = prepared.edit
        # time 放在 type 后面，和别的事件一样排在前头，读轨迹时好看
        trajectory.write({"type": edit["type"], "time": now(), **{k: v for k, v in edit.items() if k != "type"}})
        log(f"[第 {state.step} 步] 上下文：{len(edit['masked'])} 条较早的工具输出换成占位文字，"
            f"少发 {edit['chars_removed']:,} 字符（{edit['strategy']}）")
    return prepared.messages


def _skip(calls, text, messages, trajectory, state, answer=True) -> None:
    """同一回复里没执行的工具调用：轨迹里各记一条跳过；answer 时给每个补一条工具结果，免得接口拒绝。"""
    for rest in calls:
        function = rest.get("function") or {}
        trajectory.write({"type": "tool_call", "step": state.step, "call_id": rest.get("id"),
                          "name": function.get("name") or "", "arguments": function.get("arguments") or "",
                          "start": now(), "end": now(), "text": text, "error": False, "details": {"skipped": True}})
        if answer:
            messages.append({"role": "tool", "tool_call_id": rest.get("id"), "content": text})


def _rewind(details, skipped, messages, trajectory, state, log) -> None:
    """rewind 工具已经把文件退回去了，这里截对话、追加消息、写 rewind 事件。

    跳过的调用先记进轨迹再写 rewind 事件：它们和这一步一起被截掉，langfuse_upload 按顺序重放时才对得上。
    """
    _skip(skipped, SKIPPED_REWIND_TEXT, messages, trajectory, state, answer=False)
    count = details["message_count"]
    dropped = len(messages) - count
    del messages[count:]
    messages.append({"role": "user", "content": details["message"]})
    trajectory.write({"type": "rewind", "time": now(), "step": state.step, "checkpoint": details["checkpoint"],
                      "checkpoint_step": details["checkpoint_step"], "reason": details["reason"],
                      "commit": details["commit"], "files_match": details["files_match"],
                      "dropped_messages": dropped, "rewinds_used": details["rewinds_used"],
                      "rewinds_left": details["rewinds_left"], "message": details["message"]})
    log(f"[第 {state.step} 步] 退回第 {details['checkpoint']} 号点（存于第 {details['checkpoint_step']} 步之后），"
        f"丢弃 {dropped} 条消息，还能退 {details['rewinds_left']} 次：{_brief(details['reason'])}")


def _save(checkpoints, messages, state, trajectory, log, force=False) -> None:
    """存一个回退点；存了就在最后一条消息末尾加提示，写 checkpoint 事件。存失败只记警告：回退是锦上添花。"""
    if checkpoints is None:
        return
    try:
        point = checkpoints.save(len(messages), state.step, force=force)
    except Exception as exc:
        where = f"第 {state.step} 步之后" if state.step else "开工时"
        _note(trajectory, log, f"{where}没能存回退点：{type(exc).__name__}: {exc}", "WARNING")
        return
    if point is None:
        return
    # 第 0 号点存在开工那一刻，最后一条是任务本身，不加提示；工具说明里写了 0 号是开工时的样子
    hint = CHECKPOINT_HINT.format(number=point.number) if state.step else None
    if hint:
        messages[-1]["content"] = f"{messages[-1].get('content') or ''}\n\n{hint}"
    trajectory.write({"type": "checkpoint", "time": now(), "step": state.step, "number": point.number,
                      "commit": point.commit, "message_count": point.message_count, "hint": hint})
    log(f"[第 {state.step} 步] 存回退点 {point.number}" if state.step else "存回退点 0（开工时的样子）")


def _after_submit(on_submit, details, limits, state, clock, trajectory, log) -> AfterSubmit:
    """交卷后调钩子。钩子出错不能毁掉已经交上的卷，记一条说明，当作照常结束。"""
    if on_submit is None:
        return AfterSubmit()
    left = limits.seconds - (state.seconds_used + clock() - state.started)
    try:
        after = on_submit(details, left)
    except Exception as exc:
        _note(trajectory, log, f"交卷后的处理出错，按已交卷结束：{type(exc).__name__}: {exc}", "ERROR")
        return AfterSubmit()
    state.tokens += after.tokens
    return after


def _stop(trajectory, log, outcome: str, reason: str) -> Outcome:
    _note(trajectory, log, reason, "WARNING")
    return Outcome(outcome, reason)


def _note(trajectory, log, text: str, level: str | None = None) -> None:
    event = {"type": "note", "time": now(), "text": text}
    if level:
        event["level"] = level
    trajectory.write(event)
    log(text)


def _full_output(details: dict) -> str | None:
    """bash 的输出被截断时，完整输出留在 output_path 指的文件里；不太大就读出来记进轨迹。"""
    path = details.get("output_path")
    if not path or not os.path.isfile(path) or os.path.getsize(path) > FULL_OUTPUT_BYTES:
        return None
    with open(path, "rb") as file:
        return file.read().decode("utf-8", errors="replace")


def _status(result) -> str:
    if result.details.get("timed_out"):
        return "，超时被停止"
    if result.error:
        return "，出错"
    code = result.details.get("exit_code")
    return f"，退出码 {code}" if code is not None else ""


def _brief(arguments: str, limit: int = 100) -> str:
    """日志里给参数的前一段：能解析就写成"名字=值"，换行压成空格。"""
    try:
        parsed = json.loads(arguments)
    except json.JSONDecodeError:
        parsed = None
    if isinstance(parsed, dict):
        arguments = " ".join(f"{key}={value}" for key, value in parsed.items())
    text = " ".join(arguments.split())
    return text if len(text) <= limit else text[:limit] + "…"
