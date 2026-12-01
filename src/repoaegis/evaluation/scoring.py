"""评分：在同一个镜像的新 sandbox 里打补丁、跑评测脚本、解析日志、判对错。

照 SWE-bench 官方 harness 的做法（官方只支持 Docker，这里换成 Apptainer，参照 OpenHands/benchmarks 的
apptainer_eval，见 docs/调研/评测设计.md 第二节）：

- 补丁依次试 `git apply --verbose`、`git apply --verbose --reject`、`patch --batch --fuzz=5 -p1 -i`，
  第一个退出码为 0 的算成功，都失败记"补丁应用失败"。和官方一样，两次尝试之间不还原工作区。
- 评测脚本用数据集给的 eval_script（新版数据集每题自带，里面会先把测试文件还原、打上测试补丁、跑测试）。
  外面套一层 `timeout`，超时记"测试超时"；再在宿主机上留一层兜底超时，防止 timeout 本身被卡住。
- 日志只看评测脚本打的开始、结束标记之间的部分（新版 harness 的做法），按 log_parser 解析成
  "测试名 → 状态"。dev 题集六个仓库都是 pytest，自带两个解析器（照 swebench 的 parse_log_pytest 和
  parse_log_pytest_options 重写）；名字不认识时，装了 swebench 包就用它的，没装就报错。
- 判定照官方：FAIL_TO_PASS 和 PASS_TO_PASS 里的每个测试，状态是 PASSED 或 XFAIL 算过，
  日志里找不到也算没过；两组全过才算解决。

swebench 包是可选的（pip install swebench），只在两处用到：数据集没带 eval_script 时用它生成评测脚本，
log_parser 名字不认识时用它的解析器。两处的接口都没有核实，待验证。
"""

import importlib
import os
import re
from collections.abc import Callable

from repoaegis.evaluation.sandbox import EVAL_MOUNT, EXEC_FLAGS, Bind, Executor, Sandbox, SandboxError

APPLY_COMMANDS = ("git apply --verbose", "git apply --verbose --reject", "patch --batch --fuzz=5 -p1 -i")
APPLIED_MARK = ">>>>> Applied Patch with: "
APPLY_FAILED_MARK = ">>>>> Patch Apply Failed"
START_MARK = ">>>>> Start Test Output"
END_MARK = ">>>>> End Test Output"
EVAL_TIMEOUT = 1800  # 秒：评测脚本最多跑多久（官方 harness 默认 1800）
TIMEOUT_EXIT = (124, 137)  # timeout 到时的退出码；137 是 --kill-after 补的 SIGKILL
PASSING = ("PASSED", "XFAIL")
STATUSES = ("PASSED", "FAILED", "SKIPPED", "ERROR", "XFAIL")

# 结果的 status
RESOLVED = "resolved"
UNRESOLVED = "unresolved"
EMPTY_PATCH = "empty_patch"
PATCH_APPLY_FAILED = "patch_apply_failed"
EVAL_TIMEOUT_STATUS = "eval_timeout"
EVAL_ERROR = "eval_error"
INFRA_ERROR = "infra_error"  # sandbox 建不起来之类：环境的锅，不算 agent 失败，统计时排除


def apply_script(patch_path: str) -> str:
    lines = ["#!/bin/bash", "cd /testbed || exit 2"]
    for command in APPLY_COMMANDS:
        lines.append(f"if {command} {patch_path}; then echo '{APPLIED_MARK}{command}'; exit 0; fi")
    lines.append(f"echo '{APPLY_FAILED_MARK}'")
    lines.append("exit 1")
    return "\n".join(lines) + "\n"


def applied_with(log: str) -> str | None:
    for line in log.splitlines():
        if line.startswith(APPLIED_MARK):
            return line[len(APPLIED_MARK):].strip()
    return None


def test_output(log: str) -> str | None:
    """开始、结束标记之间的日志。没有开始标记返回 None（脚本没跑到测试那一步）；没有结束标记取到末尾。"""
    start = log.find(START_MARK)
    if start < 0:
        return None
    start += len(START_MARK)
    end = log.find(END_MARK, start)
    return log[start:end if end >= 0 else len(log)]


# ---- 日志解析器 ----

def parse_log_pytest(log: str) -> dict[str, str]:
    """pytest -rA 的摘要行，例如 `PASSED tests/test_a.py::test_x`、`FAILED tests/test_a.py::test_y - 原因`。"""
    result = {}
    for line in log.splitlines():
        if not line.startswith(STATUSES):
            continue
        if line.startswith("FAILED"):
            line = line.replace(" - ", " ")
        words = line.split()
        if len(words) > 1:
            result[words[1]] = words[0]
    return result


OPTION = re.compile(r"(.*?)\[(.*)\]")


def parse_log_pytest_options(log: str) -> dict[str, str]:
    """带参数的测试名（test_x[a/b/c]）里，参数是绝对路径时只留最后一段，和数据集里写的测试名对得上。"""
    result = {}
    for line in log.splitlines():
        if not line.startswith(STATUSES):
            continue
        if line.startswith("FAILED"):
            line = line.replace(" - ", " ")
        words = line.split()
        if len(words) <= 1:
            continue
        name = words[1]
        match = OPTION.search(name)
        if match:
            main, option = match.groups()
            if option.startswith("/") and not option.startswith("//") and "*" not in option:
                option = "/" + option.split("/")[-1]
            name = f"{main}[{option}]"
        result[name] = words[0]
    return result


PARSERS: dict[str, Callable[[str], dict[str, str]]] = {
    "parse_log_pytest": parse_log_pytest,
    "parse_log_pytest_options": parse_log_pytest_options,
}
# 数据集没给 log_parser 时按仓库选（照 swebench 的 MAP_REPO_TO_PARSER 对 dev 六个仓库的映射，凭记忆，待验证）
REPO_PARSERS = {
    "pvlib/pvlib-python": "parse_log_pytest", "pydicom/pydicom": "parse_log_pytest_options",
    "sqlfluff/sqlfluff": "parse_log_pytest", "pylint-dev/astroid": "parse_log_pytest",
    "pyvista/pyvista": "parse_log_pytest", "marshmallow-code/marshmallow": "parse_log_pytest",
}


def _swebench_parser(name: str | None, repo: str) -> Callable[[str], dict[str, str]] | None:
    for module_name in ("swebench.harness.log_parsers", "swebench.harness.log_parsers.python"):
        try:
            module = importlib.import_module(module_name)
        except ImportError:
            continue
        func = getattr(module, name, None) if name else None
        func = func or getattr(module, "MAP_REPO_TO_PARSER", {}).get(repo)
        if func:
            def parse(log: str, func=func) -> dict[str, str]:
                # 新版 swebench 的解析器多一个 test_spec 参数，pytest 类的不用它
                try:
                    result = func(log, None)
                except TypeError:
                    result = func(log)
                return {name: getattr(status, "value", status) for name, status in result.items()}
            return parse
    return None


def find_parser(name: str | None, repo: str) -> Callable[[str], dict[str, str]]:
    key = name.rsplit(".", 1)[-1] if name else REPO_PARSERS.get(repo)
    if key in PARSERS:
        return PARSERS[key]
    parser = _swebench_parser(key, repo)
    if parser is None:
        raise LookupError(f"不认识日志解析器 {name!r}（仓库 {repo}），可以装 swebench 包再试")
    return parser


def eval_script_for(instance: dict) -> str:
    if instance.get("eval_script"):
        return instance["eval_script"]
    try:
        from swebench.harness.test_spec.test_spec import make_test_spec  # 可选依赖，接口待验证
    except ImportError:
        raise LookupError(f"{instance['instance_id']} 没有 eval_script，也没装 swebench 包，生成不了评测脚本") from None
    return make_test_spec(instance).eval_script


def grade(status: dict[str, str], fail_to_pass: list[str], pass_to_pass: list[str]) -> dict:
    def split(tests: list[str]) -> dict:
        ok = [name for name in tests if status.get(name) in PASSING]
        return {"success": ok, "failure": [name for name in tests if status.get(name) not in PASSING]}

    f2p, p2p = split(fail_to_pass), split(pass_to_pass)
    resolved = not f2p["failure"] and not p2p["failure"]
    return {"resolved": resolved, "status": RESOLVED if resolved else UNRESOLVED,
            "FAIL_TO_PASS": f2p, "PASS_TO_PASS": p2p}


# ---- 评一个补丁 ----

def score_patch(instance: dict, patch: str | None, sif: str, work_dir: str, *, apptainer: str, executor: Executor,
                eval_timeout: int = EVAL_TIMEOUT, flags=EXEC_FLAGS) -> dict:
    """在一个新 sandbox 里评一个补丁。work_dir 放补丁、脚本和日志，sandbox 也建在它下面，评完删掉。"""
    base = {"instance_id": instance["instance_id"], "resolved": False, "applied_with": None}
    if not (patch or "").strip():
        return base | {"status": EMPTY_PATCH}
    try:
        script = eval_script_for(instance)
        parser = find_parser(instance.get("log_parser"), instance["repo"])
    except LookupError as exc:
        return base | {"status": EVAL_ERROR, "error": str(exc)}

    eval_dir = os.path.join(work_dir, "eval")
    os.makedirs(eval_dir, exist_ok=True)
    for name, text in (("patch.diff", patch if patch.endswith("\n") else patch + "\n"),
                       ("apply.sh", apply_script(f"{EVAL_MOUNT}/patch.diff")), ("eval.sh", script)):
        with open(os.path.join(eval_dir, name), "w", encoding="utf-8", newline="\n") as file:
            file.write(text)
    binds = [Bind(eval_dir, EVAL_MOUNT)]
    apply_log, eval_log = os.path.join(work_dir, "apply.log"), os.path.join(work_dir, "eval.log")
    try:
        with Sandbox(apptainer, sif, os.path.join(work_dir, "sandbox"), executor,
                     log_path=os.path.join(work_dir, "sandbox.log")) as box:
            applied = box.exec(["bash", f"{EVAL_MOUNT}/apply.sh"], binds=binds, timeout=600, log_path=apply_log,
                               flags=flags)
            if applied.returncode != 0:
                return base | {"status": PATCH_APPLY_FAILED, "log": apply_log}
            method = applied_with(_read(apply_log)) or applied_with(applied.output_tail)
            ran = box.exec(["timeout", "--kill-after=30", str(eval_timeout), "bash", f"{EVAL_MOUNT}/eval.sh"],
                           binds=binds, timeout=eval_timeout + 120, log_path=eval_log, flags=flags)
    except SandboxError as exc:
        return base | {"status": INFRA_ERROR, "error": str(exc)}
    base |= {"applied_with": method, "log": eval_log}
    if ran.timed_out or ran.returncode in TIMEOUT_EXIT:
        return base | {"status": EVAL_TIMEOUT_STATUS}
    output = test_output(_read(eval_log))
    if output is None:
        return base | {"status": EVAL_ERROR, "error": "日志里没有测试开始的标记，评测脚本没跑到测试那一步"}
    return base | grade(parser(output), instance.get("FAIL_TO_PASS") or [], instance.get("PASS_TO_PASS") or [])


def _read(path: str) -> str:
    if not os.path.exists(path):
        return ""
    with open(path, encoding="utf-8", errors="replace") as file:
        return file.read()
