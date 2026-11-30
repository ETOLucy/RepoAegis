import json
import os
import sys
import tempfile
import unittest

from repoaegis.loop import NO_TOOL_MESSAGE, SKIPPED_TEXT, AfterSubmit, Limits, ModelError, ModelReply, Trajectory, run
from repoaegis.snapshots import Snapshots
from repoaegis.tools import Tool, ToolResult
from repoaegis.tools.rewind import Rewind
from repoaegis.tools.submit import Submit

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))  # 单独运行这个文件时也能找到 test_snapshots
from test_snapshots import GitRepoCase  # noqa: E402

USAGE = {"prompt_tokens": 100, "completion_tokens": 10}


def call(name, arguments, call_id=None):
    return {"id": call_id or f"call-{name}", "type": "function",
            "function": {"name": name, "arguments": json.dumps(arguments)}}


def reply(*calls, content="", usage=USAGE):
    message = {"role": "assistant", "content": content, "reasoning_content": "thinking"}
    if calls:
        message["tool_calls"] = list(calls)
    return ModelReply(message, usage, "tool_calls" if calls else "stop")



def assert_submitted(case, outcome):
    # 失败时把结局的原因打出来，不然只看得到 error
    case.assertEqual(outcome.outcome, "submitted", outcome.reason)

class FakeModel:
    """按脚本依次回复；脚本里放异常就抛出来。记下每次收到的对话和剩余秒数。"""

    def __init__(self, *script):
        self.script = list(script)
        self.seen = []

    def __call__(self, messages, specs, seconds_left):
        self.seen.append((list(messages), specs, seconds_left))
        item = self.script.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


class Clock:
    def __init__(self):
        self.value = 0.0

    def __call__(self):
        return self.value


class LoopTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.trajectory = Trajectory(os.path.join(self.tmp.name, "trajectory.jsonl"))
        self.submits = 0
        self.ran = []
        self.has_changes = True

        def echo(args):
            self.ran.append(args)
            return ToolResult(f"ran {args['command']}", details={"exit_code": 0})

        def submit(args):
            # 和真的 submit 一样：第一次复查，第二次才交上
            self.submits += 1
            done = self.submits >= 2
            return ToolResult("submitted" if done else "review",
                              details={"has_changes": self.has_changes, "submitted": done})

        def broken(args):
            raise FileNotFoundError("repo is gone")

        params = {"type": "object", "properties": {}}
        self.tools = {"echo": Tool("echo", "run", params, echo), "submit": Tool("submit", "submit", params, submit),
                      "broken": Tool("broken", "broken", params, broken)}
        self.messages = [{"role": "system", "content": "sys"}, {"role": "user", "content": "task"}]
        self.logs = []

    def tearDown(self):
        self.tmp.cleanup()

    def run_loop(self, model, **kwargs):
        return run(model, self.tools, self.messages, self.trajectory, log=self.logs.append, **kwargs)

    def events(self):
        with open(self.trajectory.path, encoding="utf-8") as file:
            return [json.loads(line) for line in file]

    def test_submit_twice_ends_normally(self):
        model = FakeModel(reply(call("echo", {"command": "ls"})), reply(call("submit", {})), reply(call("submit", {})))
        outcome = self.run_loop(model)
        self.assertEqual(outcome.outcome, "submitted", outcome.reason)
        self.assertEqual([e["type"] for e in self.events()],
                         ["model_call", "tool_call", "model_call", "tool_call", "model_call", "tool_call", "run_end"])
        # 第二次调模型时，对话里有第一次的回复（含思考内容）和工具结果
        second = model.seen[1][0]
        self.assertEqual(second[2]["reasoning_content"], "thinking")
        self.assertEqual(second[3], {"role": "tool", "tool_call_id": "call-echo", "content": "ran ls"})
        self.assertEqual([s["function"]["name"] for s in model.seen[0][1]], ["echo", "submit", "broken"])

    def test_submit_without_changes(self):
        self.has_changes = False
        outcome = self.run_loop(FakeModel(reply(call("submit", {})), reply(call("submit", {}))))
        self.assertEqual(outcome.outcome, "no_change")

    def test_calls_after_submit_in_same_reply_are_skipped(self):
        self.submits = 1
        outcome = self.run_loop(FakeModel(reply(call("submit", {}), call("echo", {"command": "rm -rf x"}))))
        self.assertEqual(outcome.outcome, "submitted", outcome.reason)
        self.assertEqual(self.ran, [])
        self.assertIn("后面的 1 个工具调用没有执行", self.events()[-2]["text"])

    def test_three_replies_without_tools_is_error(self):
        model = FakeModel(reply(), reply(), reply())
        outcome = self.run_loop(model)
        self.assertEqual(outcome.outcome, "error")
        self.assertIn("连续 3 次", outcome.reason)
        self.assertEqual(model.seen[1][0][-1], {"role": "user", "content": NO_TOOL_MESSAGE})

    def test_tool_call_resets_no_tool_count(self):
        self.submits = 1
        model = FakeModel(reply(), reply(), reply(call("echo", {"command": "ls"})), reply(), reply(),
                          reply(call("submit", {})))
        assert_submitted(self, self.run_loop(model))

    def test_token_limit_checked_before_each_model_call(self):
        # 每次 110 token，上限 300：第 3 次调用后累计 330，第 4 次之前停
        model = FakeModel(*[reply(call("echo", {"command": "ls"})) for _ in range(3)])
        outcome = self.run_loop(model, limits=Limits(tokens=300))
        self.assertEqual(outcome.outcome, "limit")
        self.assertEqual(len(model.seen), 3)
        self.assertEqual(len(self.ran), 3)  # 最后一次回复要的工具照样执行了

    def test_time_limit_counts_earlier_runs(self):
        clock = Clock()

        def slow(args):
            clock.value += 400
            return ToolResult("done")

        self.tools["echo"] = Tool("echo", "run", {"type": "object"}, slow)
        model = FakeModel(*[reply(call("echo", {"command": "ls"})) for _ in range(3)])
        outcome = self.run_loop(model, limits=Limits(seconds=1000), seconds_used=300, clock=clock)
        self.assertEqual(outcome.outcome, "timeout")
        self.assertEqual([seen[2] for seen in model.seen], [700, 300])  # 告诉模型还剩多少秒
        self.assertEqual(self.events()[-2]["level"], "WARNING")

    def test_model_error_ends_with_reason(self):
        model = FakeModel(ModelError("context_too_long", "1,048,576 tokens max", retries=0))
        outcome = self.run_loop(model)
        self.assertEqual(outcome.outcome, "error")
        self.assertIn("对话超过了模型能接收的长度", outcome.reason)
        failed = self.events()[0]
        self.assertNotIn("response", failed)
        self.assertEqual(failed["error"], "context_too_long: 1,048,576 tokens max")

    def test_tool_exception_ends_as_error(self):
        outcome = self.run_loop(FakeModel(reply(call("broken", {}))))
        self.assertEqual(outcome.outcome, "error")
        self.assertIn("FileNotFoundError", outcome.reason)
        self.assertTrue(self.events()[1]["error"])

    def test_bad_tool_name_goes_back_to_model(self):
        self.submits = 1
        model = FakeModel(reply(call("nope", {})), reply(call("submit", {})))
        assert_submitted(self, self.run_loop(model))
        self.assertIn("no tool named 'nope'", model.seen[1][0][-1]["content"])

    def test_unexpected_loop_error_still_writes_run_end(self):
        model = FakeModel(ModelReply({"role": "assistant", "tool_calls": [None]}, USAGE))
        outcome = self.run_loop(model)
        self.assertEqual(outcome.outcome, "error")
        self.assertIn("主循环出错", outcome.reason)
        self.assertEqual(self.events()[-1]["type"], "run_end")

    def test_full_output_recorded_when_truncated(self):
        path = os.path.join(self.tmp.name, "bash-1.txt")
        with open(path, "w", encoding="utf-8") as file:
            file.write("whole output")
        self.tools["echo"] = Tool("echo", "run", {"type": "object"},
                                  lambda args: ToolResult("cut", details={"truncated": True, "output_path": path}))
        self.submits = 1
        self.run_loop(FakeModel(reply(call("echo", {})), reply(call("submit", {}))))
        tool_event = self.events()[1]
        self.assertEqual(tool_event["text"], "cut")
        self.assertEqual(tool_event["full_output"], "whole output")

    # ---- 交卷后的钩子 ----

    def hook(self, *answers):
        """按脚本依次回答的钩子；记下每次收到的 details 和剩余秒数。"""
        self.hook_calls = []
        answers = list(answers)

        def on_submit(details, seconds_left):
            self.hook_calls.append((details, seconds_left))
            after = answers.pop(0)
            if isinstance(after, Exception):
                raise after
            if after.message is not None:
                self.submits = 0  # 和 agent.py 一样：打回后 submit 能再交
            return after
        return on_submit

    def test_hook_returning_nothing_ends_normally(self):
        self.submits = 1
        outcome = self.run_loop(FakeModel(reply(call("submit", {}))), limits=Limits(seconds=1000),
                                seconds_used=300, clock=Clock(), on_submit=self.hook(AfterSubmit(tokens=50)))
        self.assertEqual(outcome.outcome, "submitted", outcome.reason)
        self.assertEqual(self.hook_calls[0][0]["submitted"], True)
        self.assertEqual(self.hook_calls[0][1], 700)  # 告诉钩子还剩多少秒

    def test_hook_message_sends_agent_back_and_one_run_end(self):
        self.submits = 1
        model = FakeModel(reply(call("submit", {})), reply(call("echo", {"command": "fix"})),
                          reply(call("submit", {})), reply(call("submit", {})))
        outcome = self.run_loop(model, on_submit=self.hook(AfterSubmit("please fix", 7), AfterSubmit(tokens=7)))
        self.assertEqual(outcome.outcome, "submitted", outcome.reason)
        self.assertEqual(len(self.hook_calls), 2)
        self.assertEqual(model.seen[1][0][-1], {"role": "user", "content": "please fix"})
        self.assertEqual([e["type"] for e in self.events()].count("run_end"), 1)
        self.assertEqual(self.events()[-1]["reason"], "agent 交卷了")

    def test_hook_tokens_count_toward_the_limit(self):
        # 模型一次 110，钩子 200：交卷后累计 310，超过上限 300，打回后下一步之前就停
        self.submits = 1
        model = FakeModel(reply(call("submit", {})))
        outcome = self.run_loop(model, limits=Limits(tokens=300),
                                on_submit=self.hook(AfterSubmit("please fix", 200)))
        self.assertEqual(len(model.seen), 1)
        # 打回后没能再交卷，按打回前那一版算
        self.assertEqual(outcome.outcome, "submitted", outcome.reason)
        self.assertIn("被打回修改后没能再交卷（累计用了 310 token", outcome.reason)
        self.assertIn("按打回前交上的那一版算", self.events()[-1]["reason"])

    def test_timeout_after_sent_back_keeps_earlier_submission(self):
        clock = Clock()

        def slow(args):
            clock.value += 1000
            return ToolResult("done")

        self.tools["echo"] = Tool("echo", "run", {"type": "object"}, slow)
        self.submits = 1
        model = FakeModel(reply(call("submit", {})), reply(call("echo", {})))
        outcome = self.run_loop(model, limits=Limits(seconds=600), clock=clock,
                                on_submit=self.hook(AfterSubmit("please fix")))
        self.assertEqual(outcome.outcome, "submitted", outcome.reason)
        self.assertIn("累计用时", outcome.reason)

    def test_no_change_after_sent_back_is_respected(self):
        self.submits = 1
        model = FakeModel(reply(call("submit", {})), reply(call("submit", {})), reply(call("submit", {})))

        def revert(details, seconds_left):
            self.has_changes = False  # agent 被打回后把改动全撤了
            self.submits = 0
            return AfterSubmit("please fix")

        answers = [revert, lambda details, seconds_left: AfterSubmit()]
        outcome = self.run_loop(model, on_submit=lambda d, s: answers.pop(0)(d, s))
        self.assertEqual(outcome.outcome, "no_change")

    def test_calls_after_submit_get_results_when_sent_back(self):
        self.submits = 1
        model = FakeModel(reply(call("submit", {}), call("echo", {"command": "rm x"}, "call-2")),
                          reply(call("submit", {})), reply(call("submit", {})))
        self.run_loop(model, on_submit=self.hook(AfterSubmit("please fix"), AfterSubmit()))
        self.assertEqual(self.ran, [])
        second = model.seen[1][0]
        self.assertEqual(second[-2], {"role": "tool", "tool_call_id": "call-2", "content": SKIPPED_TEXT})
        self.assertEqual(second[-1]["content"], "please fix")
        skipped = [e for e in self.events() if e.get("details", {}).get("skipped")]
        self.assertEqual((len(skipped), skipped[0]["name"]), (1, "echo"))

    def test_hook_error_keeps_submission(self):
        self.submits = 1
        outcome = self.run_loop(FakeModel(reply(call("submit", {}))),
                                on_submit=self.hook(RuntimeError("boom")))
        self.assertEqual(outcome.outcome, "submitted", outcome.reason)
        note = self.events()[-2]
        self.assertEqual(note["level"], "ERROR")
        self.assertIn("RuntimeError: boom", note["text"])

    def test_one_log_line_per_event(self):
        self.submits = 1
        self.run_loop(FakeModel(reply(call("echo", {"command": "pytest\n -x"})), reply(call("submit", {}))))
        self.assertIn("[第 1 步] echo", self.logs[1])
        self.assertIn("退出码 0：", self.logs[1])
        self.assertTrue(self.logs[1].endswith("退出码 0：command=pytest -x"))
        self.assertTrue(self.logs[-1].startswith("结束：submitted"))


REPORT = {"title": "Fix a", "summary": "s", "testing": "t", "assumptions": "", "skipped_requests": ""}


class RewindLoopTest(GitRepoCase):
    """真的 git 仓库、真的回退点、rewind 和 submit，只有模型是假的。"""

    def setUp(self):
        super().setUp()
        self.trajectory = Trajectory(os.path.join(self.tmp.name, "trajectory.jsonl"))
        base = self.git("rev-parse", "HEAD").strip()
        self.submit = Submit(self.root, base, os.path.join(self.tmp.name, "output"), lambda patch, report: [],
                             env=self.env)
        # 和 agent.py 一样：每个点记下 submit 的待确认补丁
        self.snapshots = Snapshots(self.root, env=self.env, remember=lambda: self.submit._pending,
                                   restore=lambda pending: setattr(self.submit, "_pending", pending))
        self.rewind = Rewind(self.snapshots)

        def write(args):
            self.write(args["path"], args["text"])
            return ToolResult(f"wrote {args['path']}")

        params = {"type": "object"}
        self.tools = {"write": Tool("write", "write a file", params, write),
                      "look": Tool("look", "read only", params, lambda args: ToolResult("looked")),
                      "submit": self.submit.tool(), "rewind": self.rewind.tool()}
        self.messages = [{"role": "system", "content": "sys"}, {"role": "user", "content": "task"}]

    def run_loop(self, model, **kwargs):
        return run(model, self.tools, self.messages, self.trajectory, log=lambda text: None,
                   checkpoints=self.snapshots, **kwargs)

    def events(self, kind=None):
        with open(self.trajectory.path, encoding="utf-8") as file:
            events = [json.loads(line) for line in file]
        return [e for e in events if kind is None or e["type"] == kind]

    def test_checkpoints_only_after_steps_that_change_files(self):
        model = FakeModel(reply(call("write", {"path": "a.py", "text": "x = 2\n"})), reply(call("look", {})),
                          reply(call("submit", REPORT)), reply(call("submit", REPORT)))
        assert_submitted(self, self.run_loop(model))
        points = self.events("checkpoint")
        self.assertEqual([(p["number"], p["step"], p["hint"]) for p in points],
                         [(0, 0, None), (1, 1, "[checkpoint 1 saved]")])
        self.assertEqual(points[0]["message_count"], 2)
        # 提示加在那一步最后一个工具结果末尾，下一次调模型时能看到；只读的那一步没有
        self.assertEqual(model.seen[1][0][-1]["content"], "wrote a.py\n\n[checkpoint 1 saved]")
        self.assertEqual(model.seen[2][0][-1]["content"], "looked")

    def test_rewind_restores_files_truncates_and_appends_message(self):
        model = FakeModel(
            reply(call("write", {"path": "a.py", "text": "x = 2\n"}, "c1")),
            reply(call("write", {"path": "b.py", "text": "y = 1\n"}, "c2")),
            reply(call("rewind", {"checkpoint": 1, "reason": "b.py was the wrong place"}, "c3"),
                  call("write", {"path": "c.py", "text": "z = 1\n"}, "c4")),
            reply(call("submit", REPORT)), reply(call("submit", REPORT)))
        assert_submitted(self, self.run_loop(model))
        self.assertFalse(os.path.exists(self.path("b.py")))  # 回退点之后新建的文件删掉了
        self.assertFalse(os.path.exists(self.path("c.py")))  # 同一回复里 rewind 后面的调用没有执行
        self.assertEqual(self.read("a.py"), "x = 2\n")
        # 第 4 次调模型：对话截回到 1 号点存下时，再加一条 user 消息
        after = model.seen[3][0]
        at_point_1 = model.seen[1][0]
        self.assertEqual(after[:-1], at_point_1)
        self.assertEqual(after[-1]["role"], "user")
        self.assertIn("You rewound to checkpoint 1.", after[-1]["content"])
        self.assertIn("b.py was the wrong place", after[-1]["content"])
        types = [e["type"] for e in self.events()]
        self.assertEqual(types.count("rewind"), 1)
        rewind = self.events("rewind")[0]
        self.assertEqual((rewind["checkpoint"], rewind["checkpoint_step"], rewind["step"], rewind["rewinds_left"]),
                         (1, 1, 3, 2))
        self.assertEqual(rewind["dropped_messages"], 4)  # 第 2 步的回复和结果、第 3 步的回复和 rewind 的结果
        # 跳过的调用记在 rewind 事件之前；之前的记录一条没改
        events = self.events()
        skipped = [i for i, e in enumerate(events) if e.get("details", {}).get("skipped")]
        self.assertEqual([events[i]["call_id"] for i in skipped], ["c4"])
        self.assertLess(skipped[0], types.index("rewind"))
        self.assertEqual(len(self.events("model_call")), 5)
        self.assertEqual(len(self.events("tool_call")), 6)
        # 回退这一步不再存点；patch 里只有 a.py
        self.assertEqual([p["number"] for p in self.events("checkpoint")], [0, 1, 2])
        self.assertNotIn("b.py", self.submitted_patch())

    def submitted_patch(self):
        with open(os.path.join(self.tmp.name, "output", "patch.diff"), encoding="utf-8") as file:
            return file.read()

    def test_refused_rewind_is_an_ordinary_tool_error(self):
        model = FakeModel(reply(call("rewind", {"checkpoint": 4, "reason": "x"})),
                          reply(call("submit", REPORT)), reply(call("submit", REPORT)))
        self.assertEqual(self.run_loop(model).outcome, "no_change")
        self.assertIn("there is no checkpoint 4", model.seen[1][0][-1]["content"])
        self.assertEqual(self.events("rewind"), [])

    def test_rewind_before_first_submit_call_needs_the_review_again(self):
        # 1 号点存在第一次调用 submit 之前；退回去以后复查清单已从对话截掉，submit 要重新走两次
        model = FakeModel(
            reply(call("write", {"path": "a.py", "text": "x = 2\n"})),
            reply(call("submit", REPORT)),
            reply(call("rewind", {"checkpoint": 1, "reason": "forgot the test"})),
            reply(call("submit", REPORT)), reply(call("submit", REPORT)))
        assert_submitted(self, self.run_loop(model))
        submits = [e for e in self.events("tool_call") if e["name"] == "submit"]
        self.assertEqual([e["details"]["submitted"] for e in submits], [False, False, True])

    def test_with_review_hook_no_rewind_to_before_sent_back(self):
        sent_back = []

        def on_submit(details, seconds_left):
            if sent_back:
                return AfterSubmit()
            sent_back.append(True)
            self.submit.submitted = False  # 和 agent.py 一样：打回后 submit 能再交
            return AfterSubmit("please fix")

        model = FakeModel(
            reply(call("write", {"path": "a.py", "text": "x = 2\n"})),
            reply(call("submit", REPORT)), reply(call("submit", REPORT)),  # 交卷，被打回，强制存 2 号点
            reply(call("rewind", {"checkpoint": 1, "reason": "start over"})),  # 打回之前的点：拒绝
            reply(call("write", {"path": "a.py", "text": "x = 3\n"})),  # 3 号点
            reply(call("rewind", {"checkpoint": 2, "reason": "3 is wrong"})),  # 退回刚收到意见时
            reply(call("submit", {**REPORT, "summary": "kept 2"})))  # 什么都没改，一次就交上
        outcome = self.run_loop(model, on_submit=on_submit)
        self.assertEqual(outcome.outcome, "submitted", outcome.reason)
        self.assertIn("before your submission was sent back", model.seen[4][0][-1]["content"])
        last = model.seen[6][0]
        self.assertEqual(last[-2], {"role": "user", "content": "please fix\n\n[checkpoint 2 saved]"})
        self.assertIn("You rewound to checkpoint 2.", last[-1]["content"])
        self.assertEqual(self.read("a.py"), "x = 2\n")
        self.assertIn("+x = 2", self.submitted_patch())
        self.assertEqual([p["number"] for p in self.events("checkpoint")], [0, 1, 2, 3])
        self.assertEqual([e["type"] for e in self.events()].count("run_end"), 1)

    def test_failed_save_is_a_warning_not_an_error(self):
        os.rename(self.path(".git"), self.path("not-git"))  # 开工时 git 就跑不起来
        model = FakeModel(reply(call("look", {})), reply(call("look", {})))
        model.script.append(ModelError("failed", "stop here"))
        outcome = self.run_loop(model)
        self.assertEqual(outcome.reason, "调用模型失败（重试 0 次后）：stop here")  # 走到了第 3 次调模型
        warnings = [e for e in self.events("note") if e.get("level") == "WARNING"]
        self.assertEqual(len(warnings), 3)  # 开工时、第 1 步、第 2 步之后各一次
        self.assertIn("开工时没能存回退点：RuntimeError", warnings[0]["text"])
        self.assertIn("第 1 步之后没能存回退点", warnings[1]["text"])
        self.assertEqual(self.events("checkpoint"), [])


if __name__ == "__main__":
    unittest.main()
