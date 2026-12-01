"""从一条轨迹算指标。每项都写明它支撑哪个决定（用户 2026-10-23 定：指标要有用途才记录）。

清单照 docs/调研/评测设计.md 第五节，失败的自动分类照第四节"程序能自动判断的"。轨迹格式见
repoaegis.langfuse_upload 开头的说明，context_edit 事件见 repoaegis.context。

几个口径：
- token 按账单算：agent 每次调模型、交卷后审查、运行结束后提炼记忆（memory_ops.json 里的 usage）都算进去，
  被回退丢掉的那几步也算（钱已经花了）。
- 账单按价目表重算，不看 DeepSeek 实际扣了多少。每次调用按开始时间判断高峰还是错峰（actual），
  另外再按"全部高峰""全部错峰"各算一遍：两种配置在一天里不同时段跑，实际价不可比，比较时用固定时段的。
- 兜圈子的阈值照 OpenHands 的卡死检测（conversation/types.py:240-251，见调研报告第四节）。
- 读文件、跑测试都是从命令文字里猜的，可能猜错，所以只用来看趋势，不当成精确数。
"""

import json
import os
import posixpath
import re
import shlex
from datetime import datetime, timezone

# ---- 价目表 ----
# 出处：https://api-docs.deepseek.com/quick_start/pricing ，2026-12-01 查询（docs/调研/上下文管理与缓存成本.md 第一节，
# 主 agent 当天亲自核对过）。单位：美元 / 百万 token。高峰时段：工作日 UTC 01:00–04:00、06:00–10:00，
# 中国法定假日除外（假日要调用方用 holidays 传进来，这里不内置日历）；错峰价是高峰价的一半。
PRICES = {
    "source": "https://api-docs.deepseek.com/quick_start/pricing",
    "checked": "2026-12-01",
    "unit": "USD per 1M tokens",
    "peak_hours_utc": [[1, 4], [6, 10]],
    "models": {
        "deepseek-flash": {"offpeak": {"hit": 0.003, "miss": 0.15, "output": 0.6},
                           "peak": {"hit": 0.006, "miss": 0.30, "output": 1.2}},
        "deepseek-v4-pro": {"offpeak": {"hit": 0.022, "miss": 0.66, "output": 1.98},
                            "peak": {"hit": 0.044, "miss": 1.32, "output": 3.96}},
    },
}
PERIODS = ("actual", "peak", "offpeak")

EDITOR = "str_replace_editor"
EDIT_COMMANDS = ("create", "str_replace", "insert")
READ_PROGRAMS = {"cat", "head", "tail", "sed", "nl", "less", "more", "bat"}
TEST_COMMAND = re.compile(r"(^|[\s/;&|(])(pytest|py\.test|tox|nox|nosetests|unittest|runtests\.py|manage\.py\s+test)\b")
TEST_FILE = re.compile(r"(^|/)(tests?|testing)/|(^|/)test_[^/]*\.py$|_tests?\.py$|(^|/)conftest\.py$")
PATH_LIKE = re.compile(r"^[\w./~+-]*(/[\w.+-]+|\.\w{1,8})$")
WORKDIR = "/testbed"

# OpenHands 卡死检测的阈值
REPEAT_SAME_RESULT = 4  # 同动作同结果连续 4 次
REPEAT_ERROR = 3  # 同动作报错连续 3 次
NO_TOOL_IN_A_ROW = 3  # 连续 3 次不调工具
ALTERNATING = 6  # 两个动作交替 6 次

OUTCOMES_FAILED = ("no_change", "timeout", "limit", "error", "delivery_failed", "unfinished")
# 自动失败标签 → 说明。前一组是"决定性的"：有了它就能说清为什么没解决，不用再人工看
DECISIVE_LABELS = {
    "no_change": "交卷了但没有改动", "timeout": "超时", "limit": "达到上限", "error": "运行出错",
    "delivery_failed": "交付失败", "unfinished": "轨迹中途结束", "patch_apply_failed": "补丁应用失败",
    "eval_timeout": "测试超时", "eval_error": "评测脚本出错", "wrong_files": "没改到标准答案改的任何文件",
}
OTHER_LABELS = {
    "model_truncated": "模型输出被截断", "model_error": "模型接口出错", "tests_not_run": "没跑过测试",
    "syntax_error": "编辑引入语法错被撤回", "edit_failed": "有编辑失败", "stuck": "兜圈子",
    "test_files_modified": "改了测试文件", "review_sent_back": "被审查打回", "rewound": "回退过",
}
FAILURE_LABELS = DECISIVE_LABELS | OTHER_LABELS


# ---- 读轨迹 ----

def read_trajectory(path: str) -> tuple[list[dict], int]:
    """运行被强制结束时最后一行可能只写了一半，读不了的行跳过并计数。"""
    events, bad = [], 0
    with open(path, encoding="utf-8") as file:
        for line in file:
            if not line.strip():
                continue
            try:
                events.append(json.loads(line))
            except json.JSONDecodeError:
                bad += 1
    return events, bad


def parse_usage(usage: dict | None) -> dict:
    """接口原样返回的用量 → 命中、未命中、输出（含思考）、其中思考。

    命中先看 DeepSeek 的 prompt_cache_hit_tokens，再看 OpenAI 格式的 prompt_tokens_details.cached_tokens。
    """
    usage = usage or {}
    prompt = usage.get("prompt_tokens") or 0
    hit = usage.get("prompt_cache_hit_tokens")
    if hit is None:
        hit = (usage.get("prompt_tokens_details") or {}).get("cached_tokens") or 0
    miss = usage.get("prompt_cache_miss_tokens")
    if miss is None:
        miss = max(prompt - hit, 0)
    reasoning = (usage.get("completion_tokens_details") or {}).get("reasoning_tokens") or 0
    return {"hit": hit, "miss": miss, "output": usage.get("completion_tokens") or 0, "reasoning": reasoning}


def _utc(stamp: str | None) -> datetime | None:
    if not stamp:
        return None
    moment = datetime.fromisoformat(stamp)
    return (moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)


def is_peak(stamp: str | None, prices: dict = PRICES, holidays: frozenset[str] = frozenset()) -> bool:
    """这个时刻是不是高峰。时间缺失时按高峰算（宁可高估花费）。"""
    moment = _utc(stamp)
    if moment is None:
        return True
    if moment.weekday() >= 5 or moment.date().isoformat() in holidays:
        return False
    hour = moment.hour + moment.minute / 60
    return any(start <= hour < end for start, end in prices["peak_hours_utc"])


def usage_records(events: list[dict], memory_ops: dict | None = None) -> list[dict]:
    """所有花了钱的模型调用：来源、开始时间、用量。"""
    records = []
    for event in events:
        if event.get("type") == "model_call" and event.get("usage"):
            records.append({"source": "agent", "time": event.get("start"), "usage": event["usage"]})
        elif event.get("type") == "review" and event.get("usage"):
            records.append({"source": "review", "time": event.get("start"), "usage": event["usage"]})
    if memory_ops and memory_ops.get("usage"):
        end = next((e.get("time") for e in reversed(events) if e.get("type") == "run_end"), None)
        records.append({"source": "memory", "time": end, "usage": memory_ops["usage"]})
    return records


def bill(records: list[dict], model: str, prices: dict = PRICES, period: str = "actual",
         holidays: frozenset[str] = frozenset()) -> float | None:
    """按价目表重算的花费（美元）。价目表里没有这个模型返回 None。"""
    table = prices["models"].get(model)
    if table is None:
        return None
    total = 0.0
    for record in records:
        if period == "actual":
            price = table["peak" if is_peak(record["time"], prices, holidays) else "offpeak"]
        else:
            price = table[period]
        used = parse_usage(record["usage"])
        total += (used["hit"] * price["hit"] + used["miss"] * price["miss"] + used["output"] * price["output"]) / 1e6
    return total


# ---- 补丁 ----

def patch_files(patch: str | None) -> dict:
    """统一 diff → 改了哪些文件、加减多少行。"""
    files, added, removed = [], 0, 0
    for line in (patch or "").splitlines():
        if line.startswith("diff --git "):
            match = re.match(r"diff --git a/(.+?) b/(.+)$", line)
            if match:
                files.append(match.group(2))
        elif line.startswith("+++ ") or line.startswith("--- "):
            continue
        elif line.startswith("+"):
            added += 1
        elif line.startswith("-"):
            removed += 1
    return {"files": sorted(set(files)), "added": added, "removed": removed}


def compare_with_gold(patch: str | None, gold: str | None) -> dict:
    """补丁大小，和标准答案按文件比（支撑：有没有改多、审查规则要不要管改动范围）。"""
    mine = patch_files(patch)
    result = {"files": len(mine["files"]), "added": mine["added"], "removed": mine["removed"],
              "test_files": [name for name in mine["files"] if TEST_FILE.search(name)]}
    if gold:
        answer = patch_files(gold)
        gold_files, my_files = set(answer["files"]), set(mine["files"])
        result |= {"gold_files": len(gold_files), "gold_lines": answer["added"] + answer["removed"],
                   "touched_any_gold": bool(gold_files & my_files), "touched_all_gold": gold_files <= my_files,
                   "extra_files": sorted(my_files - gold_files - set(result["test_files"]))}
    return result


# ---- 工具调用 ----

def _arguments(event: dict) -> dict:
    raw = event.get("arguments")
    if isinstance(raw, dict):
        return raw
    try:
        value = json.loads(raw or "{}")
        return value if isinstance(value, dict) else {}
    except (json.JSONDecodeError, TypeError):
        return {}


def _relative(path: str) -> str:
    path = posixpath.normpath(posixpath.join(WORKDIR, path))
    return posixpath.relpath(path, WORKDIR) if path.startswith(WORKDIR + "/") else path


def files_read(event: dict) -> set[str]:
    """这次工具调用读了哪些文件（仓库内的相对路径）。编辑器的 view 准确；bash 按命令文字猜。"""
    args = _arguments(event)
    if event.get("name") == EDITOR:
        if args.get("command") == "view" and isinstance(args.get("path"), str):
            return {_relative(args["path"])}
        return set()
    command = args.get("command")
    if event.get("name") != "bash" or not isinstance(command, str):
        return set()
    found = set()
    for segment in re.split(r"\|\||&&|[|;\n]", command):
        try:
            words = shlex.split(segment)
        except ValueError:
            continue
        if not words or posixpath.basename(words[0]) not in READ_PROGRAMS:
            continue
        for word in words[1:]:
            if not word.startswith("-") and PATH_LIKE.match(word):
                found.add(_relative(word))
    return found


def _usable_tool_calls(events: list[dict]) -> list[tuple[int, dict]]:
    return [(index, event) for index, event in enumerate(events)
            if event.get("type") == "tool_call" and not (event.get("details") or {}).get("skipped")]


def rereads(events: list[dict]) -> dict:
    """被遮蔽后又重读同一文件的次数（支撑：遮蔽的质量代价、占位文字怎么写）。

    - after_mask：被遮蔽的那条工具输出读过的文件，之后又被读了，按被遮蔽的条数计；
    - saved_output_reads：直接去读遮蔽时存下的原文文件（占位文字指给它的路径）；
    - any：不管遮没遮蔽，读一个之前读过的文件的次数，给全保留做对照（它没有遮蔽，after_mask 恒为 0）。
    """
    calls = _usable_tool_calls(events)
    by_id = {event.get("call_id"): event for _, event in calls}
    masked = after_mask = saved_reads = 0
    for index, event in enumerate(events):
        if event.get("type") != "context_edit":
            continue
        for item in event.get("masked") or []:
            masked += 1
            source = by_id.get(item.get("tool_call_id"))
            wanted = files_read(source) if source else set()
            if wanted and any(files_read(later) & wanted for at, later in calls if at > index):
                after_mask += 1
            saved = item.get("saved_to")
            if saved and any(posixpath.basename(saved) in (_arguments(later).get("command") or "")
                             for at, later in calls if at > index and later.get("name") == "bash"):
                saved_reads += 1
    seen: set[str] = set()
    any_reread = 0
    for _, event in calls:
        files = files_read(event)
        if files & seen:
            any_reread += 1
        seen |= files
    return {"masked": masked, "after_mask": after_mask, "saved_output_reads": saved_reads, "any": any_reread}


def _distribution(values: list[int]) -> dict:
    if not values:
        return {"count": 0}
    ordered = sorted(values)

    def quantile(q: float) -> int:
        return ordered[min(len(ordered) - 1, int(q * len(ordered)))]

    return {"count": len(ordered), "sum": sum(ordered), "mean": sum(ordered) / len(ordered),
            "p50": quantile(0.5), "p90": quantile(0.9), "max": ordered[-1]}


def tool_output_lengths(events: list[dict]) -> dict:
    """各工具交给模型的文字长度分布（支撑：成本公式里的 o、截断阈值定多少）。"""
    lengths: dict[str, list[int]] = {}
    for _, event in _usable_tool_calls(events):
        lengths.setdefault(event.get("name") or "?", []).append(len(event.get("text") or ""))
    return {name: _distribution(values) for name, values in sorted(lengths.items())}


def _normalize_text(text: str) -> str:
    # bash 的完整输出文件按序号命名，同样的输出文字里序号不同，比较前抹掉
    return re.sub(r"bash-\d+\.txt", "bash-N.txt", text or "")


def _steps(events: list[dict]) -> list[dict]:
    """每次模型回复 → 这一步的动作、结果、是否报错。没调工具的回复动作是 None。"""
    results: dict[str, dict] = {}
    for _, event in _usable_tool_calls(events):
        results[event.get("call_id")] = event
    steps = []
    for event in events:
        if event.get("type") != "model_call" or not event.get("response"):
            continue
        calls = event["response"].get("tool_calls") or []
        if not calls:
            steps.append({"action": None, "result": None, "error": False})
            continue
        action, result, error = [], [], False
        for call in calls:
            function = call.get("function") or {}
            try:
                arguments = json.dumps(json.loads(function.get("arguments") or "{}"), sort_keys=True)
            except json.JSONDecodeError:
                arguments = function.get("arguments") or ""
            action.append((function.get("name"), arguments))
            done = results.get(call.get("id")) or {}
            result.append(_normalize_text(done.get("text") or ""))
            error = error or bool(done.get("error"))
        steps.append({"action": tuple(action), "result": tuple(result), "error": error})
    return steps


def _episodes(flags: list[bool]) -> int:
    """连续为真的段数：同一段兜圈子只算一次。"""
    return sum(1 for i, flag in enumerate(flags) if flag and (i == 0 or not flags[i - 1]))


def stuck(events: list[dict]) -> dict:
    """兜圈子次数，阈值照 OpenHands（支撑：要不要加卡死检测；现在主循环没有）。"""
    steps = _steps(events)
    n = len(steps)

    def window(i: int, size: int) -> list[dict] | None:
        return steps[i - size + 1:i + 1] if i + 1 >= size else None

    same, error, silent, alternating = [], [], [], []
    for i in range(n):
        w = window(i, REPEAT_SAME_RESULT)
        same.append(bool(w) and w[0]["action"] is not None
                    and all(s["action"] == w[0]["action"] and s["result"] == w[0]["result"] for s in w))
        w = window(i, REPEAT_ERROR)
        error.append(bool(w) and w[0]["action"] is not None
                     and all(s["action"] == w[0]["action"] and s["error"] for s in w))
        w = window(i, NO_TOOL_IN_A_ROW)
        silent.append(bool(w) and all(s["action"] is None for s in w))
        w = window(i, ALTERNATING)
        alternating.append(bool(w) and w[0]["action"] is not None and w[1]["action"] is not None
                           and w[0]["action"] != w[1]["action"]
                           and all(s["action"] == w[k % 2]["action"] and s["result"] == w[k % 2]["result"]
                                   for k, s in enumerate(w)))
    counts = {"repeat_same_result": _episodes(same), "repeat_error": _episodes(error),
              "no_tool": _episodes(silent), "alternating": _episodes(alternating)}
    counts["total"] = sum(counts.values())
    return counts


def edits(events: list[dict]) -> dict:
    """编辑器改文件的次数、失败次数、被 lint 撤回次数、其中语法错（支撑：编辑器设计）。"""
    total = failed = reverted = syntax = 0
    for _, event in _usable_tool_calls(events):
        if event.get("name") != EDITOR or _arguments(event).get("command") not in EDIT_COMMANDS:
            continue
        total += 1
        details = event.get("details") or {}
        failed += bool(event.get("error"))
        reverted += bool(details.get("reverted"))
        syntax += any("E999" in str(error) for error in details.get("lint_errors") or [])
    return {"total": total, "failed": failed, "lint_reverted": reverted, "syntax_reverted": syntax,
            "failure_rate": failed / total if total else None}


def tests_run(events: list[dict]) -> int:
    """跑过几次测试命令（从 bash 命令文字认）。支撑失败分类里的"没跑测试"。"""
    return sum(1 for _, event in _usable_tool_calls(events) if event.get("name") == "bash"
               and TEST_COMMAND.search(_arguments(event).get("command") or ""))


# ---- 汇总 ----

def run_metrics(events: list[dict], *, patch: str | None = None, gold_patch: str | None = None,
                memory_ops: dict | None = None, prices: dict = PRICES,
                holidays: frozenset[str] = frozenset()) -> dict:
    """一条轨迹的全部指标。patch 是交上的补丁（输出目录里的 patch.diff），gold_patch 是标准答案。"""
    start = next((e for e in events if e.get("type") == "run_start"), {})
    end = next((e for e in reversed(events) if e.get("type") == "run_end"), None)
    model = start.get("model") or ""
    calls = [e for e in events if e.get("type") == "model_call"]
    records = usage_records(events, memory_ops)

    # 输入 token（命中、未命中）、输出 token、命中率（支撑：解释账单从哪来，检验"遮蔽破坏缓存"）
    tokens = {"hit": 0, "miss": 0, "output": 0, "reasoning": 0}
    by_source: dict[str, dict] = {}
    for record in records:
        used = parse_usage(record["usage"])
        for key in tokens:
            tokens[key] += used[key]
        source = by_source.setdefault(record["source"], {"hit": 0, "miss": 0, "output": 0})
        for key in source:
            source[key] += used[key]
    prompt = tokens["hit"] + tokens["miss"]
    reviews = [e for e in events if e.get("type") == "review"]
    return {
        # 结局（支撑：上限和出错处理；结局分布、空补丁率）
        "outcome": end.get("outcome") if end else "unfinished",
        "empty_patch": not (patch or "").strip(),
        # 实际生效的参数，从轨迹开头读（支撑：每次运行的元数据，确认对比实验没有悄悄跑成别的配置）
        "model": model, "model_parameters": start.get("model_parameters"),
        "context": (start.get("context") or {}).get("strategy"),
        # 步数（支撑：上限怎么定，遮蔽后会不会拖长运行）
        "model_calls": len(calls),
        "steps": max((e.get("step") or 0 for e in calls), default=0),
        "tokens": tokens | {"input": prompt, "hit_rate": tokens["hit"] / prompt if prompt else None},
        "tokens_by_source": by_source,
        # 每步输入曲线（支撑：代入成本公式里的 T、S、a）
        "input_per_call": [parse_usage(e.get("usage"))["hit"] + parse_usage(e.get("usage"))["miss"]
                           for e in calls if e.get("usage")],
        # 按缓存价算的账单（支撑：上下文取舍、flash 还是 pro）
        "cost": {period: bill(records, model, prices, period, holidays) for period in PERIODS},
        "tool_output_lengths": tool_output_lengths(events),
        "rereads": rereads(events),
        "context_edits": sum(1 for e in events if e.get("type") == "context_edit"),
        "chars_masked": sum(e.get("chars_removed") or 0 for e in events if e.get("type") == "context_edit"),
        # 回退次数（支撑：回退工具留不留）
        "rewinds": sum(1 for e in events if e.get("type") == "rewind"),
        # 审查打回次数（支撑：审查值不值它花的 token）
        "review_rounds": len(reviews),
        "review_sent_back": sum(1 for e in reviews if e.get("sent_back")),
        "edits": edits(events),
        "stuck": stuck(events),
        "tests_run": tests_run(events),
        "model_truncated": sum(1 for e in calls if e.get("finish_reason") == "length"),
        "model_errors": sum(1 for e in calls if e.get("error")),
        # 补丁大小，和 gold 比（支撑：有没有改多、审查规则）
        "patch": compare_with_gold(patch, gold_patch),
    }


def failure_labels(metrics: dict, score: dict | None) -> dict:
    """自动失败分类（支撑：下一步改哪个模块）。一条运行可以有多个标签。

    没解决、交了卷、又没有任何"决定性"标签的，needs_human 为真，留给人归到三阶段 9 大类。
    """
    labels = []
    if metrics["outcome"] in OUTCOMES_FAILED:
        labels.append(metrics["outcome"])
    if metrics["model_truncated"]:
        labels.append("model_truncated")
    if metrics["model_errors"]:
        labels.append("model_error")
    status = (score or {}).get("status")
    if status in ("patch_apply_failed", "eval_timeout", "eval_error"):
        labels.append(status)
    if not metrics["tests_run"]:
        labels.append("tests_not_run")
    if metrics["edits"]["syntax_reverted"]:
        labels.append("syntax_error")
    if metrics["edits"]["failed"]:
        labels.append("edit_failed")
    if metrics["stuck"]["total"]:
        labels.append("stuck")
    if metrics["patch"]["test_files"]:
        labels.append("test_files_modified")
    if metrics["review_sent_back"]:
        labels.append("review_sent_back")
    if metrics["rewinds"]:
        labels.append("rewound")
    if not metrics["empty_patch"] and metrics["patch"].get("touched_any_gold") is False:
        labels.append("wrong_files")
    resolved = bool((score or {}).get("resolved"))
    needs_human = (not resolved and metrics["outcome"] == "submitted"
                   and not any(label in DECISIVE_LABELS for label in labels))
    return {"labels": labels, "needs_human": needs_human}


def read_run_files(output_dir: str) -> tuple[list[dict], str | None, dict | None, int]:
    """agent 输出目录 → 轨迹事件、补丁文字、记忆提炼结果、读不了的轨迹行数。文件没有就是 None。"""
    events, bad = [], 0
    path = os.path.join(output_dir, "trajectory.jsonl")
    if os.path.exists(path):
        events, bad = read_trajectory(path)
    patch = None
    patch_path = os.path.join(output_dir, "patch.diff")
    if os.path.exists(patch_path):
        with open(patch_path, encoding="utf-8", errors="replace") as file:
            patch = file.read()
    memory_ops = None
    memory_path = os.path.join(output_dir, "memory_ops.json")
    if os.path.exists(memory_path):
        try:
            with open(memory_path, encoding="utf-8") as file:
                memory_ops = json.load(file)
        except json.JSONDecodeError:
            memory_ops = None
    return events, patch, memory_ops, bad
