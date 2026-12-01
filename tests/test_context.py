import json
import os
import sys
import tempfile
import unittest

from repoaegis.context import (CLEAR_AT_LEAST_TOKENS, KEEP_RECENT, TRIGGER_TOKENS, Context, placeholder, render)
from repoaegis.loop import SKIPPED_TEXT, AfterSubmit, ModelError, Trajectory, run
from repoaegis.tools import Tool, ToolResult

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))  # 单独运行这个文件时也能找到 test_loop
from test_loop import FakeModel, call, reply  # noqa: E402

SYSTEM = {"role": "system", "content": "sys"}
TASK = {"role": "user", "content": "task"}


def step(number, size=2000, command=None, call_id=None):
    """一步：assistant 调一次 bash（带思考内容），tool 结果是 size 个字符左右的输出。"""
    call_id = call_id or f"call_{number}"
    arguments = json.dumps({"command": command or f"cat file{number}.py"})
    assistant = {"role": "assistant", "content": "", "reasoning_content": f"think {number}",
                 "tool_calls": [{"id": call_id, "type": "function",
                                 "function": {"name": "bash", "arguments": arguments}}]}
    result = {"role": "tool", "tool_call_id": call_id, "content": "Exit code: 0\n" + "line\n" * (size // 5)}
    return [assistant, result]


def conversation(steps, size=2000):
    messages = [dict(SYSTEM), dict(TASK)]
    for number in range(1, steps + 1):
        messages += step(number, size)
    return messages


def as_json(messages):
    return json.dumps(messages, ensure_ascii=False, sort_keys=True)


def assert_pairs(case, sent):
    """每个工具调用后面紧跟着它的结果，一个不少，顺序不变。"""
    for index, message in enumerate(sent):
        ids = [c["id"] for c in message.get("tool_calls") or []]
        if ids:
            case.assertEqual([m.get("tool_call_id") for m in sent[index + 1:index + 1 + len(ids)]], ids)


class ContextTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.output = os.path.join(self.tmp.name, "output")

    def tearDown(self):
        self.tmp.cleanup()

    def context(self, strategy, **kwargs):
        return Context(strategy, self.output, **kwargs)

    # ---- 配置 ----

    def test_strategy_from_env(self):
        self.assertEqual(Context.from_env({}, self.output).strategy, "keep_all")
        self.assertEqual(Context.from_env({"REPOAEGIS_CONTEXT": " mask_batched "}, self.output).strategy,
                         "mask_batched")
        with self.assertRaises(ValueError):
            Context.from_env({"REPOAEGIS_CONTEXT": "mask"}, self.output)

    def test_describe_records_strategy_and_parameters(self):
        self.assertEqual(set(self.context("keep_all").describe()), {"strategy", "description"})
        self.assertEqual(self.context("source_reduction").describe()["bash_output_limit"], 4000)
        every = self.context("mask_every_step").describe()
        self.assertEqual((every["keep_recent"], every["tokens_per_char"]), (KEEP_RECENT, 0.3))
        self.assertNotIn("trigger_tokens", every)
        batched = self.context("mask_batched").describe()
        self.assertEqual((batched["trigger_tokens"], batched["clear_at_least_tokens"]),
                         (TRIGGER_TOKENS, CLEAR_AT_LEAST_TOKENS))

    def test_tool_options_only_for_source_reduction(self):
        reduced = self.context("source_reduction")
        self.assertEqual(reduced.bash_options(), {"output_limit": 4000, "head_chars": 2000, "tail_chars": 2000})
        self.assertEqual(reduced.editor_options(), {"max_view_chars": 6000})
        for strategy in ("keep_all", "mask_every_step", "mask_batched"):
            self.assertEqual((self.context(strategy).bash_options(), self.context(strategy).editor_options()),
                             ({}, {}))

    # ---- 不遮蔽的两种 ----

    def test_keep_all_and_source_reduction_send_everything(self):
        messages = conversation(15)
        for strategy in ("keep_all", "source_reduction"):
            prepared = self.context(strategy).prepare(messages, 16)
            self.assertIs(prepared.messages, messages)
            self.assertIsNone(prepared.edit)
        self.assertFalse(os.path.exists(self.output))

    # ---- 每步遮蔽 ----

    def test_every_step_masks_all_but_the_recent_ones(self):
        messages = conversation(13)
        original = as_json(messages)
        prepared = self.context("mask_every_step").prepare(messages, 14)
        sent = prepared.messages
        self.assertEqual(as_json(messages), original)  # 完整对话一个字没改
        self.assertEqual(len(sent), len(messages))  # 不删消息
        assert_pairs(self, sent)
        tools = [i for i, m in enumerate(sent) if m["role"] == "tool"]
        masked = [i for i in tools if sent[i]["content"] != messages[i]["content"]]
        self.assertEqual(masked, tools[:3])  # 最近 10 条以外的 3 条
        # system、第一条 user、所有 assistant（含思考内容和 tool_calls）原样
        for index, message in enumerate(messages):
            if message["role"] != "tool":
                self.assertIs(sent[index], message)
        self.assertEqual(sent[2]["reasoning_content"], "think 1")

        edit = prepared.edit
        self.assertEqual((edit["type"], edit["step"], edit["strategy"]), ("context_edit", 14, "mask_every_step"))
        self.assertEqual([m["tool_call_id"] for m in edit["masked"]], ["call_1", "call_2", "call_3"])
        first = edit["masked"][0]
        self.assertEqual((first["tool"], first["chars"]), ("bash", len(messages[3]["content"])))
        self.assertEqual(first["saved_to"], os.path.join(self.output, "context", "call_1.txt"))
        self.assertEqual(edit["chars_removed"],
                         sum(len(messages[i]["content"]) - len(sent[i]["content"]) for i in masked))

    def test_placeholder_says_what_was_there_and_where_the_original_is(self):
        messages = conversation(11)
        sent = self.context("mask_every_step").prepare(messages, 12).messages
        path = os.path.join(self.output, "context", "call_1.txt")
        self.assertEqual(sent[3]["content"],
                         "[Old output of bash removed to save context: command `cat file1.py`; exit code 0; "
                         f"401 lines. The original output is saved in {path}; read the file if you need it.]")
        self.assertEqual(sent[3]["tool_call_id"], "call_1")
        with open(path, encoding="utf-8") as file:
            self.assertEqual(file.read(), messages[3]["content"])

    def test_placeholder_for_editor_errors_and_long_commands(self):
        editor = placeholder("str_replace_editor", json.dumps({"command": "view", "path": "/r/a.py",
                                                               "view_range": [1, 40]}),
                             "Here is /r/a.py\n1\n2", "/o/context/x.txt")
        self.assertIn("str_replace_editor removed to save context: view /r/a.py lines [1, 40]; ok; 3 lines.", editor)
        error = placeholder("str_replace_editor", json.dumps({"command": "str_replace", "path": "/r/a.py"}),
                            "Error: `old_str` does not appear", "/o/x.txt")
        self.assertIn("str_replace /r/a.py; error;", error)
        timed_out = placeholder("bash", json.dumps({"command": "pytest\n  -x " + "y" * 300}),
                                "Command timed out after 120 seconds and was killed.", "/o/x.txt")
        self.assertIn("command `pytest -x " + "y" * 110 + "...`; timed out; 1 lines.", timed_out)
        other = placeholder("read_issue_ref", json.dumps({"number": 3}), "<issue>…</issue>", "/o/x.txt")
        self.assertIn("read_issue_ref removed to save context: number=3; ok;", other)
        self.assertNotIn("\n", timed_out)

    def test_checkpoint_hint_stays_after_the_placeholder(self):
        messages = conversation(11)
        messages[3]["content"] += "\n\n[checkpoint 1 saved]"
        sent = self.context("mask_every_step").prepare(messages, 12).messages
        self.assertTrue(sent[3]["content"].endswith("read the file if you need it.]\n\n[checkpoint 1 saved]"))
        self.assertIn("401 lines", sent[3]["content"])  # 行数不算提示

    def test_short_outputs_are_not_masked(self):
        messages = conversation(12, size=50)  # 比占位文字还短
        prepared = self.context("mask_every_step").prepare(messages, 13)
        self.assertIsNone(prepared.edit)
        self.assertEqual(as_json(prepared.messages), as_json(messages))

    def test_every_step_changes_the_prefix_each_step(self):
        context = self.context("mask_every_step")
        messages = conversation(11)
        first = context.prepare(messages, 12).messages
        messages += step(12)
        prepared = context.prepare(messages, 13)
        self.assertEqual([m["tool_call_id"] for m in prepared.edit["masked"]], ["call_2"])  # 只写新遮蔽的
        self.assertNotEqual(as_json(prepared.messages[:len(first)]), as_json(first))  # 缓存从 call_2 起失效
        self.assertEqual(prepared.messages[3], first[3])  # 已遮蔽的照旧

    # ---- 攒批遮蔽 ----

    def test_batched_waits_until_enough_old_output(self):
        # 3 条可遮蔽，各 2013 字符，估算约 1800 token
        messages = conversation(13)
        self.assertIsNone(self.context("mask_batched", trigger_tokens=2000, clear_at_least_tokens=100)
                          .prepare(messages, 14).edit)
        prepared = self.context("mask_batched", trigger_tokens=1000, clear_at_least_tokens=100).prepare(messages, 14)
        self.assertEqual(len(prepared.edit["masked"]), 3)

    def test_batched_does_nothing_when_it_cannot_clear_enough(self):
        messages = conversation(13)
        prepared = self.context("mask_batched", trigger_tokens=1000, clear_at_least_tokens=5000).prepare(messages, 14)
        self.assertIsNone(prepared.edit)
        self.assertEqual(as_json(prepared.messages), as_json(messages))
        self.assertFalse(os.path.exists(os.path.join(self.output, "context")))

    def test_batched_defaults(self):
        # 默认触发值 2 万 token ≈ 66667 字符：1 条 4 万字符的不够，2 条够
        self.assertIsNone(self.context("mask_batched").prepare(conversation(11, size=40_000), 12).edit)
        self.assertEqual(len(self.context("mask_batched").prepare(conversation(12, size=40_000), 13).edit["masked"]),
                         2)

    def test_batched_masks_stay_and_the_prefix_is_stable(self):
        context = self.context("mask_batched", trigger_tokens=1300, clear_at_least_tokens=100)
        messages = conversation(13)
        first = context.prepare(messages, 14)
        self.assertIsNotNone(first.edit)
        for number in (14, 15):  # 之后每步只多 1 条可遮蔽的，不够触发：沿用同样的遮蔽，不再动
            previous = context.prepare(messages, number).messages
            messages += step(number)
            prepared = context.prepare(messages, number + 1)
            self.assertIsNone(prepared.edit)
            self.assertEqual(as_json(prepared.messages[:len(previous)]), as_json(previous))  # 前缀逐字相同
        self.assertEqual(as_json(prepared.messages[:len(first.messages)]), as_json(first.messages))
        # 攒够了再动一次，之前遮蔽的不变
        messages += step(16) + step(17)
        again = context.prepare(messages, 18)
        self.assertEqual([m["tool_call_id"] for m in again.edit["masked"]], ["call_4", "call_5", "call_6", "call_7"])
        self.assertEqual(again.messages[3], first.messages[3])

    # ---- 原文文件 ----

    def test_original_is_written_once(self):
        context = self.context("mask_every_step")
        messages = conversation(11)
        context.prepare(messages, 12)
        path = os.path.join(self.output, "context", "call_1.txt")
        with open(path, "w", encoding="utf-8") as file:
            file.write("marker")
        messages += step(12)
        context.prepare(messages, 13)
        with open(path, encoding="utf-8") as file:
            self.assertEqual(file.read(), "marker")

    def test_unwritable_output_is_a_warning_and_nothing_is_masked(self):
        with open(self.output, "w", encoding="utf-8") as file:
            file.write("not a directory")
        prepared = self.context("mask_every_step").prepare(conversation(11), 12)
        self.assertIsNone(prepared.edit)
        self.assertIn("没能存进文件", prepared.warning)
        self.assertEqual(as_json(prepared.messages), as_json(conversation(11)))

    # ---- 回退 ----

    def test_rewind_drops_masks_on_removed_messages(self):
        context = self.context("mask_every_step", keep_recent=2)
        messages = conversation(6)
        before = context.prepare(messages, 7)
        self.assertEqual(len(before.edit["masked"]), 4)
        del messages[2 + 2 * 3:]  # 截回到第 3 步之后：call_4 的遮蔽作废
        messages += step(4, size=3000)  # 同一位置、同一个调用编号的新消息，不能当成已遮蔽
        after = context.prepare(messages, 8)
        self.assertIsNone(after.edit)  # call_1、call_2 还遮蔽着，没有新的
        self.assertEqual(as_json(after.messages[:7]), as_json(before.messages[:7]))  # 回退后前缀照样对上
        self.assertEqual(after.messages[-1]["content"], messages[-1]["content"])
        # call_3 落进了最近 2 条也照旧遮蔽，开头才不变
        self.assertIn("removed to save context", after.messages[7]["content"])
        messages += step(5) + step(6)
        again = context.prepare(messages, 9)
        new_path = again.edit["masked"][0]["saved_to"]
        self.assertEqual(new_path, os.path.join(self.output, "context", "call_4-2.txt"))  # 原文不同，另存一份
        with open(new_path, encoding="utf-8") as file:
            self.assertEqual(file.read(), messages[9]["content"])

    def test_render_is_reproducible_from_the_conversation_alone(self):
        messages = conversation(11)
        sent = self.context("mask_every_step").prepare(messages, 12).messages
        path = os.path.join(self.output, "context", "call_1.txt")
        self.assertEqual(as_json(render(messages, {3: path})), as_json(sent))


class ContextLoopTest(unittest.TestCase):
    """主循环里用上下文管理：模型收到的是转换后的，messages 和轨迹仍是原文。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.output = os.path.join(self.tmp.name, "output")
        self.trajectory = Trajectory(os.path.join(self.tmp.name, "trajectory.jsonl"))
        self.submits = 1
        self.rewound_to = None

        def echo(args):
            return ToolResult(f"Exit code: 0\n{args['command']}\n" + "x\n" * 500, details={"exit_code": 0})

        def submit(args):
            self.submits += 1
            return ToolResult("submitted", details={"has_changes": True, "submitted": self.submits >= 2})

        def rewind(args):
            # 只模拟主循环要的结果；真的 git 回退见 test_loop 的 RewindLoopTest
            return ToolResult("rewound", details={
                "rewound": True, "message_count": args["message_count"], "message": "You rewound.",
                "checkpoint": 1, "checkpoint_step": 1, "reason": "r", "commit": "c", "files_match": True,
                "rewinds_used": 1, "rewinds_left": 2})

        params = {"type": "object"}
        self.tools = {"bash": Tool("bash", "run", params, echo), "submit": Tool("submit", "submit", params, submit),
                      "rewind": Tool("rewind", "rewind", params, rewind)}
        self.messages = [dict(SYSTEM), dict(TASK)]
        self.logs = []

    def tearDown(self):
        self.tmp.cleanup()

    def run_loop(self, model, context, **kwargs):
        return run(model, self.tools, self.messages, self.trajectory, log=self.logs.append, context=context,
                   **kwargs)

    def events(self, kind=None):
        with open(self.trajectory.path, encoding="utf-8") as file:
            events = [json.loads(line) for line in file]
        return [e for e in events if kind is None or e["type"] == kind]

    def bash(self, number, call_id=None):
        return call("bash", {"command": f"cmd {number}"}, call_id or f"c{number}")

    def test_model_gets_masked_conversation_but_messages_and_trajectory_keep_originals(self):
        context = Context("mask_every_step", self.output, keep_recent=1)
        model = FakeModel(reply(self.bash(1)), reply(self.bash(2)), reply(self.bash(3)),
                          ModelError("failed", "stop here"))
        self.run_loop(model, context)
        third = model.seen[2][0]
        self.assertIn("removed to save context", third[3]["content"])
        self.assertEqual(third[5], self.messages[5])  # 最近 1 条原样
        self.assertTrue(self.messages[3]["content"].startswith("Exit code: 0\ncmd 1\n"))  # 完整对话仍是原文
        edits = self.events("context_edit")
        self.assertEqual([(e["step"], [m["tool_call_id"] for m in e["masked"]]) for e in edits],
                         [(3, ["c1"]), (4, ["c2"])])
        self.assertIn("time", edits[0])
        types = [e["type"] for e in self.events()]
        self.assertLess(types.index("context_edit"), [i for i, t in enumerate(types) if t == "model_call"][2])
        self.assertTrue(self.events("tool_call")[0]["text"].startswith("Exit code: 0\ncmd 1"))
        self.assertTrue(any("上下文：1 条较早的工具输出换成占位文字" in line for line in self.logs))
        for seen in model.seen:
            assert_pairs(self, seen[0])

    def test_without_context_nothing_changes(self):
        model = FakeModel(*[reply(self.bash(n)) for n in range(1, 14)], ModelError("failed", "stop"))
        self.run_loop(model, None)
        self.assertEqual(as_json(model.seen[-1][0]), as_json(self.messages))
        self.assertEqual(self.events("context_edit"), [])

    def test_batched_prefix_stable_between_model_calls(self):
        context = Context("mask_batched", self.output, keep_recent=2, trigger_tokens=700, clear_at_least_tokens=100)
        # 每条输出 1019 字符 ≈ 306 token：攒到 3 条可遮蔽（约 917，超过 700）才动
        model = FakeModel(*[reply(self.bash(n)) for n in range(1, 10)], ModelError("failed", "stop"))
        self.run_loop(model, context)
        edits = self.events("context_edit")
        self.assertEqual([e["step"] for e in edits], [6, 9])
        changed = []
        for number in range(1, len(model.seen)):
            previous, current = model.seen[number - 1][0], model.seen[number][0]
            if as_json(current[:len(previous)]) != as_json(previous):
                changed.append(number + 1)
        self.assertEqual(changed, [6, 9])  # 只有真正遮蔽的那两步改了开头，其余各步前缀逐字相同

    def test_with_review_sent_back(self):
        context = Context("mask_every_step", self.output, keep_recent=1)
        answers = [AfterSubmit("please fix"), AfterSubmit()]

        def on_submit(details, seconds_left):
            after = answers.pop(0)
            if after.message is not None:
                self.submits = 0
            return after

        model = FakeModel(reply(self.bash(1)), reply(self.bash(2)),
                          reply(call("submit", {}, "c3"), self.bash(4)),  # 交卷被打回，同一回复里的 c4 补一条"没执行"
                          reply(self.bash(5)), reply(call("submit", {}, "c6")), reply(call("submit", {}, "c7")))
        outcome = self.run_loop(model, context, on_submit=on_submit)
        self.assertEqual(outcome.outcome, "submitted", outcome.reason)
        after_review = model.seen[3][0]
        self.assertEqual(after_review[-1], {"role": "user", "content": "please fix"})
        self.assertEqual(after_review[-2], {"role": "tool", "tool_call_id": "c4", "content": SKIPPED_TEXT})
        self.assertEqual(after_review[-3]["content"], "submitted")  # 短的不遮蔽
        self.assertIn("removed to save context", after_review[3]["content"])
        self.assertIn("removed to save context", after_review[5]["content"])
        for seen in model.seen:
            assert_pairs(self, seen[0])

    def test_with_rewind(self):
        context = Context("mask_every_step", self.output, keep_recent=1)
        model = FakeModel(reply(self.bash(1)), reply(self.bash(2)), reply(self.bash(3)),
                          reply(call("rewind", {"message_count": 4}, "c4")),  # 截回到第 1 步之后
                          reply(self.bash(5, "c2")),  # 新消息用了被截掉那条的调用编号
                          reply(self.bash(6)), reply(self.bash(7)), ModelError("failed", "stop"))
        self.run_loop(model, context)
        fifth = model.seen[4][0]
        self.assertEqual(len(fifth), 5)
        self.assertEqual(as_json(fifth[:4]), as_json(model.seen[3][0][:4]))  # 回退后前缀照样对上，c1 仍遮蔽
        self.assertIn("removed to save context", fifth[3]["content"])
        sixth = model.seen[5][0]
        self.assertTrue(sixth[-1]["content"].startswith("Exit code: 0\ncmd 5"))  # 新的 c2 没被误当成已遮蔽
        edits = self.events("context_edit")
        self.assertEqual([(e["step"], [m["tool_call_id"] for m in e["masked"]]) for e in edits],
                         [(3, ["c1"]), (4, ["c2"]), (7, ["c2"]), (8, ["c6"])])
        self.assertEqual(os.path.basename(edits[2]["masked"][0]["saved_to"]), "c2-2.txt")  # 原文不同，另存一份
        for seen in model.seen:
            assert_pairs(self, seen[0])


if __name__ == "__main__":
    unittest.main()
