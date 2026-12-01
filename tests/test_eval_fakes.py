"""评测测试共用的假数据和假执行器。不执行任何真实命令，不联网。

题号全是编出来的（demo__demo-N），不用真实的 SWE-bench 题号：Verified 的题号不进测试。
"""

import json
import os
import shutil

from repoaegis.evaluation.sandbox import Executor, Result

GOLD = """diff --git a/pkg/core.py b/pkg/core.py
--- a/pkg/core.py
+++ b/pkg/core.py
@@ -1,2 +1,2 @@
-x = 1
+x = 2
 y = 3
"""

EVAL_LOG_PASS = """+ pytest -rA tests/test_core.py
>>>>> Start Test Output
============ short test summary info ============
PASSED tests/test_core.py::test_new
PASSED tests/test_core.py::test_old
>>>>> End Test Output
"""

EVAL_LOG_FAIL = """>>>>> Start Test Output
PASSED tests/test_core.py::test_old
FAILED tests/test_core.py::test_new - AssertionError: 1 != 2
>>>>> End Test Output
"""


def instance(number: int = 1, **extra) -> dict:
    item = {
        "instance_id": f"demo__demo-{number}", "repo": "demo/demo", "base_commit": "0" * 40,
        "problem_statement": f"Bug {number} in core\nx should be 2.\n", "patch": GOLD, "test_patch": "",
        "version": "1.0", "created_at": "2023-01-01T00:00:00", "FAIL_TO_PASS": ["tests/test_core.py::test_new"],
        "PASS_TO_PASS": ["tests/test_core.py::test_old"], "image": f"example/demo-{number}:latest",
        "eval_script": "#!/bin/bash\necho '>>>>> Start Test Output'\npytest -rA\necho '>>>>> End Test Output'\n",
        "log_parser": "parse_log_pytest",
    }
    item.update(extra)
    return item


def manifest(*instances) -> dict:
    return {"dataset": "SWE-bench/SWE-bench", "config": "default", "split": "dev", "revision": "f" * 40,
            "fetched_at": "2026-12-01", "source": "test", "counts": {"kept": len(instances)}, "excluded": [],
            "instances": list(instances)}


def usage(prompt: int, hit: int, completion: int) -> dict:
    return {"prompt_tokens": prompt, "completion_tokens": completion, "prompt_cache_hit_tokens": hit,
            "prompt_cache_miss_tokens": prompt - hit}


def trajectory(strategy: str = "keep_all", outcome: str = "submitted") -> list[dict]:
    """一条最小的轨迹：一次模型调用、一次编辑器查看、交卷。"""
    call = {"id": "c1", "type": "function",
            "function": {"name": "str_replace_editor", "arguments": json.dumps({"command": "view",
                                                                                "path": "/testbed/pkg/core.py"})}}
    return [
        {"type": "run_start", "time": "2026-12-01T02:00:00+00:00", "model": "deepseek-flash",
         "model_parameters": {"thinking": {"type": "enabled"}, "reasoning_effort": "high"},
         "context": {"strategy": strategy}},
        {"type": "model_call", "step": 1, "start": "2026-12-01T02:00:00+00:00", "end": "2026-12-01T02:00:05+00:00",
         "response": {"role": "assistant", "content": "", "tool_calls": [call]}, "usage": usage(1000, 800, 100),
         "finish_reason": "tool_calls"},
        {"type": "tool_call", "step": 1, "call_id": "c1", "name": "str_replace_editor", "arguments":
            call["function"]["arguments"], "text": "x = 1", "error": False, "details": {}},
        {"type": "run_end", "time": "2026-12-01T02:01:00+00:00", "outcome": outcome, "reason": "", "report": ""},
    ]


class FakeExecutor(Executor):
    """假装是 apptainer、git、chmod、rm、独立 Python。

    agent：往绑定的输出目录写轨迹和补丁（内容由 agent_strategy、agent_patch 定）；
    评分：apply_rc 决定补丁能不能打上，eval_log、eval_rc 决定评测脚本的输出和退出码。
    """

    def __init__(self, *, agent_rc: int = 0, agent_timed_out: bool = False, agent_strategy: str | None = None,
                 agent_patch: str = GOLD, apply_rc: int = 0, eval_log: str = EVAL_LOG_PASS, eval_rc: int = 0,
                 eval_timed_out: bool = False, python_version: str = "3.14.4", build_rc: int = 0):
        self.calls: list[list[str]] = []
        self.agent_rc, self.agent_timed_out, self.agent_strategy = agent_rc, agent_timed_out, agent_strategy
        self.agent_patch = agent_patch
        self.apply_rc, self.eval_log, self.eval_rc, self.eval_timed_out = apply_rc, eval_log, eval_rc, eval_timed_out
        self.python_version = python_version
        self.build_rc = build_rc
        self.env_files: list[str] = []

    def run(self, argv, *, timeout=None, log_path=None, env=None) -> Result:
        argv = list(argv)
        self.calls.append(argv)
        output, rc, timed_out = "", 0, False
        if argv[0] == "apptainer" and argv[1] == "pull":
            with open(argv[3], "wb") as file:
                file.write(b"fake sif")
        elif argv[0] == "apptainer" and argv[1] == "build":
            rc = self.build_rc
            if rc == 0:
                os.makedirs(argv[-2])
            output = "build failed" if rc else ""
        elif argv[0] == "apptainer" and argv[1] == "exec":
            output, rc, timed_out = self._exec(argv)
        elif argv[0] == "rm":
            shutil.rmtree(argv[-1], ignore_errors=True)
        elif argv[0] == "git":
            output = "abc123def4567890\n" if "rev-parse" in argv else ""
        elif argv[0].endswith("python3"):
            output = self.python_version + "\n"
        if log_path:
            with open(log_path, "w", encoding="utf-8") as file:
                file.write(output)
        return Result(None if timed_out else rc, timed_out, output)

    def _exec(self, argv):
        binds = {}
        for i, word in enumerate(argv):
            if word == "--bind":
                source, target = argv[i + 1].split(":")[:2]
                binds[target] = source
            if word == "--env-file":
                with open(argv[i + 1], encoding="utf-8") as file:
                    self.env_files.append(file.read())
        payload = " ".join(argv)
        if "repoaegis.agent" in payload:
            out = binds["/repoaegis/output"]
            strategy = self.agent_strategy
            if strategy is None:
                env = self.env_files[-1]
                strategy = next(line.split("=", 1)[1] for line in env.splitlines()
                                if line.startswith("REPOAEGIS_CONTEXT="))
            with open(os.path.join(out, "trajectory.jsonl"), "w", encoding="utf-8") as file:
                for event in trajectory(strategy):
                    file.write(json.dumps(event) + "\n")
            with open(os.path.join(out, "patch.diff"), "w", encoding="utf-8") as file:
                file.write(self.agent_patch)
            return "", self.agent_rc, self.agent_timed_out
        if "apply.sh" in payload:
            text = ">>>>> Applied Patch with: git apply --verbose\n" if self.apply_rc == 0 else ">>>>> Patch Apply Failed\n"
            return text, self.apply_rc, False
        if "eval.sh" in payload:
            return self.eval_log, self.eval_rc, self.eval_timed_out
        return "", 0, False
