import contextlib
import io
import json
import os
import subprocess
import tempfile
import unittest

from repoaegis.agent import main
from repoaegis.loop import ModelReply
from repoaegis.memory import DISTILL_SYSTEM

USAGE = {"prompt_tokens": 100, "completion_tokens": 10}
REPORT = {"title": "Fix greeting", "summary": "s", "testing": "t", "assumptions": "", "skipped_requests": ""}


def call(name, arguments, call_id):
    return {"id": call_id, "type": "function", "function": {"name": name, "arguments": json.dumps(arguments)}}


FINDING = {"file": "hello.txt", "problem": "Say it louder.", "suggestion": "Write HI."}
APPROVE = json.dumps({"verdict": "approve", "findings": []})
REVISE = json.dumps({"verdict": "revise", "findings": [FINDING]})


class FakeModel:
    """按脚本依次回复，每次回复调用一个工具；不给工具的调用是审查，按 reviews 依次回答，没写就是通过。
    运行结束后提炼记忆的那次调用也不给工具，认它的系统提示，回答"没有建议"。

    记下 agent 每次收到的对话（seen）、审查者每次收到的对话（reviewed）和提炼记忆的对话（distilled）。
    """
    model = "fake-model"

    def __init__(self, *calls, reviews=()):
        self.calls = list(calls)
        self.reviews = list(reviews)
        self.seen = []
        self.reviewed = []
        self.distilled = []

    def parameters(self):
        return {"reasoning_effort": "high"}

    def __call__(self, messages, specs, seconds_left):
        if not specs and messages and messages[0].get("content") == DISTILL_SYSTEM:
            self.distilled.append(list(messages))
            return ModelReply({"role": "assistant", "content": json.dumps({"operations": []})}, USAGE, "stop")
        if not specs:
            self.reviewed.append(list(messages))
            content = self.reviews.pop(0) if self.reviews else APPROVE
            return ModelReply({"role": "assistant", "content": content}, USAGE, "stop")
        self.seen.append(list(messages))
        name, arguments = self.calls.pop(0)
        message = {"role": "assistant", "content": "", "tool_calls": [call(name, arguments, f"call-{len(self.seen)}")]}
        return ModelReply(message, USAGE, "tool_calls")


class AgentTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = self.tmp.name
        self.repo = os.path.join(root, "repo")
        os.makedirs(self.repo)
        with open(os.path.join(self.repo, "hello.txt"), "w", encoding="utf-8") as file:
            file.write("hello\n")
        self.git("init", "-q")
        self.git("add", ".")
        self.git("-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "-m", "init")
        self.head = self.git("rev-parse", "HEAD").strip()

        content = os.path.join(root, "content.json")
        snapshot = os.path.join(root, "snapshot.json")
        self.write_json(content, {"issue": 8, "title": "Greeting is wrong", "body": "Say hi."})
        self.write_json(snapshot, {"issue": 8, "labeler": "octocat", "labeled_at": "2026-11-03T10:00:00Z",
                                   "run_id": "42", "comment_id": 555})
        self.output = os.path.join(root, "output")
        self.env = {"CONTENT_PATH": content, "SNAPSHOT_PATH": snapshot, "OUTPUT_DIR": self.output,
                    "ISSUE_SERVICE_URL": "http://127.0.0.1:9", "GITHUB_REPOSITORY": "octo/demo",
                    "GITHUB_SERVER_URL": "https://github.com", "GITHUB_RUN_ID": "42", "REPOAEGIS_VERSION": "abc1234",
                    "PATH": os.environ.get("PATH", "")}

    def tearDown(self):
        self.tmp.cleanup()

    def git(self, *args):
        return subprocess.run(["git", *args], cwd=self.repo, capture_output=True, text=True, check=True).stdout

    @staticmethod
    def write_json(path, data):
        with open(path, "w", encoding="utf-8") as file:
            json.dump(data, file)

    def run_main(self, model, env=None):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = main(env or self.env, self.repo, model)
        return code, out.getvalue()

    def events(self):
        with open(os.path.join(self.output, "trajectory.jsonl"), encoding="utf-8") as file:
            return [json.loads(line) for line in file]

    def test_change_and_submit(self):
        model = FakeModel(("bash", {"command": "echo hi > hello.txt"}), ("submit", REPORT), ("submit", REPORT))
        code, out = self.run_main(model)
        self.assertEqual(code, 0)
        events = self.events()
        self.assertEqual(events[-1]["outcome"], "submitted")
        with open(os.path.join(self.output, "patch.diff"), encoding="utf-8") as file:
            self.assertIn("+hi", file.read())
        self.assertIn("开工：octo/demo#8", out)

    def test_read_issue_tool_can_be_turned_off(self):
        # 评测时没有读 issue 的服务：工具不给，第一条消息里也不提它
        env = dict(self.env, REPOAEGIS_READ_ISSUE="off")
        del env["ISSUE_SERVICE_URL"]
        self.run_main(FakeModel(("submit", REPORT), ("submit", REPORT)), env)
        start = self.events()[0]
        names = [tool["function"]["name"] for tool in start["tools"]]
        self.assertNotIn("read_issue_ref", names)
        self.assertNotIn("read_issue_ref", start["messages"][1]["content"])

    def test_run_start_fields(self):
        self.run_main(FakeModel(("submit", REPORT), ("submit", REPORT)))
        start = self.events()[0]
        self.assertEqual(start["type"], "run_start")
        self.assertEqual(start["issue_url"], "https://github.com/octo/demo/issues/8")
        self.assertEqual(start["run_url"], "https://github.com/octo/demo/actions/runs/42")
        self.assertEqual((start["labeled_by"], start["base_commit"], start["version"]), ("octocat", self.head, "abc1234"))
        self.assertEqual(start["model"], "fake-model")
        self.assertEqual([tool["function"]["name"] for tool in start["tools"]],
                         ["bash", "str_replace_editor", "read_issue_ref", "submit", "rewind"])
        self.assertEqual([message["role"] for message in start["messages"]], ["system", "user"])
        self.assertEqual(self.events()[-1]["outcome"], "no_change")

    def test_first_messages_reach_model(self):
        model = FakeModel(("submit", REPORT), ("submit", REPORT))
        self.run_main(model)
        self.assertIn("Greeting is wrong", model.seen[0][1]["content"])

    def read_output(self, name):
        with open(os.path.join(self.output, name), encoding="utf-8") as file:
            return json.load(file) if name.endswith(".json") else file.read()

    def test_memory_is_proposed_after_the_run(self):
        model = FakeModel(("bash", {"command": "echo hi > hello.txt"}), ("submit", REPORT), ("submit", REPORT))
        code, _ = self.run_main(model)
        self.assertEqual(code, 0)
        self.assertEqual(len(model.distilled), 1)
        self.assertIn("echo hi > hello.txt", json.dumps(model.distilled[0], ensure_ascii=False))
        self.assertTrue(os.path.exists(os.path.join(self.output, "memory_ops.json")))
        self.assertEqual(self.events()[-1]["outcome"], "submitted")  # 提炼不改这次运行的结局

    def test_review_sees_only_issue_and_patch(self):
        model = FakeModel(("bash", {"command": "echo hi > hello.txt"}), ("submit", REPORT), ("submit", REPORT))
        self.run_main(model)
        self.assertEqual(len(model.reviewed), 1)
        prompt = json.dumps(model.reviewed[0], ensure_ascii=False)
        self.assertIn("Greeting is wrong", prompt)
        self.assertIn("+hi", prompt)
        self.assertNotIn("echo hi > hello.txt", prompt)  # agent 的对话过程看不到
        self.assertNotIn("Fix greeting", prompt)  # agent 的汇报也看不到
        review = self.read_output("review.json")
        self.assertEqual((review["reviewed"], review["verdict"], review["round"]), (True, "approve", 1))
        events = self.events()
        self.assertEqual([e["type"] for e in events[-3:]], ["tool_call", "review", "run_end"])
        self.assertEqual(events[-1]["outcome"], "submitted")

    def test_sent_back_once_then_resubmitted(self):
        model = FakeModel(("bash", {"command": "echo hi > hello.txt"}), ("submit", REPORT), ("submit", REPORT),
                          ("bash", {"command": "echo HI > hello.txt"}), ("submit", REPORT), ("submit", REPORT),
                          reviews=(REVISE, REVISE))
        self.run_main(model)
        sent_back = model.seen[3][-1]
        self.assertEqual(sent_back["role"], "user")
        self.assertIn("A reviewer has read the issue", sent_back["content"])
        self.assertIn("Say it louder.", sent_back["content"])
        self.assertIn("+HI", self.read_output("patch.diff"))
        self.assertEqual(len(model.reviewed), 2)
        review = self.read_output("review.json")
        self.assertEqual((review["round"], review["verdict"], review["sent_back"]), (2, "revise", False))
        self.assertEqual(review["earlier"][0]["sent_back"], True)
        events = self.events()
        self.assertEqual(events[-1]["outcome"], "submitted")
        self.assertEqual([e["type"] for e in events].count("run_end"), 1)

    def test_sent_back_without_new_changes_submits_in_one_call(self):
        # 不同意审查意见、一个文件都不改：带上新汇报调用一次 submit 就交上
        report = {**REPORT, "summary": "I disagree: the issue asks for hi."}
        model = FakeModel(("bash", {"command": "echo hi > hello.txt"}), ("submit", REPORT), ("submit", REPORT),
                          ("submit", report), reviews=(REVISE,))
        self.run_main(model)
        self.assertEqual(self.events()[-1]["outcome"], "submitted")
        self.assertEqual(self.read_output("report.json")["summary"], report["summary"])
        self.assertEqual(len(model.reviewed), 2)

    def test_rewind_to_start_then_submit_nothing(self):
        model = FakeModel(("bash", {"command": "echo bye > hello.txt && echo new > new.txt"}),
                          ("rewind", {"checkpoint": 0, "reason": "wrong file"}),
                          ("submit", REPORT), ("submit", REPORT))
        self.run_main(model)
        self.assertEqual(model.seen[0][1]["content"], model.seen[2][1]["content"])
        self.assertEqual(len(model.seen[2]), 3)  # 截回开头两条，加一条回退说明
        self.assertIn("You rewound to checkpoint 0.", model.seen[2][-1]["content"])
        self.assertIn("[checkpoint 1 saved]", model.seen[1][-1]["content"])
        with open(os.path.join(self.repo, "hello.txt"), encoding="utf-8") as file:
            self.assertEqual(file.read(), "hello\n")
        self.assertFalse(os.path.exists(os.path.join(self.repo, "new.txt")))
        events = self.events()
        self.assertEqual([e["checkpoint"] for e in events if e["type"] == "rewind"], [0])
        self.assertEqual(events[-1]["outcome"], "no_change")

    def test_no_change_is_not_reviewed(self):
        model = FakeModel(("submit", REPORT), ("submit", REPORT))
        self.run_main(model)
        self.assertEqual(model.reviewed, [])
        self.assertFalse(self.read_output("review.json")["reviewed"])
        self.assertNotIn("review", [e["type"] for e in self.events()])

    def test_context_defaults_to_keep_all(self):
        self.run_main(FakeModel(("submit", REPORT), ("submit", REPORT)))
        start = self.events()[0]
        self.assertEqual(start["context"]["strategy"], "keep_all")
        bash = next(t for t in start["tools"] if t["function"]["name"] == "bash")
        self.assertIn("longer than 10000 characters", bash["function"]["description"])

    def test_source_reduction_passes_smaller_limits_to_tools(self):
        env = {**self.env, "REPOAEGIS_CONTEXT": "source_reduction"}
        model = FakeModel(("bash", {"command": "seq 3000"}), ("submit", REPORT), ("submit", REPORT))
        code, out = self.run_main(model, env)
        self.assertEqual(code, 0)
        start = self.events()[0]
        self.assertEqual((start["context"]["strategy"], start["context"]["bash_output_limit"]),
                         ("source_reduction", 4000))
        tools = {t["function"]["name"]: t["function"]["description"] for t in start["tools"]}
        self.assertIn("longer than 4000 characters is cut to the first 2000 and last 2000", tools["bash"])
        self.assertIn("longer than 6000 characters is cut", tools["str_replace_editor"])
        self.assertIn("cut to the first 2000 and last 2000 characters", model.seen[1][-1]["content"])
        self.assertIn("上下文做法 source_reduction", out)

    def test_masking_strategy_reaches_the_loop(self):
        env = {**self.env, "REPOAEGIS_CONTEXT": "mask_every_step"}
        calls = [("bash", {"command": f"seq {n} 9999"}) for n in range(12)]
        model = FakeModel(*calls, ("submit", REPORT), ("submit", REPORT))
        self.run_main(model, env)
        edits = [e for e in self.events() if e["type"] == "context_edit"]
        self.assertEqual(edits[0]["masked"][0]["tool_call_id"], "call-1")
        self.assertTrue(edits[0]["masked"][0]["saved_to"].startswith(os.path.join(self.output, "context")))
        self.assertIn("removed to save context", model.seen[-1][3]["content"])
        self.assertEqual(self.events()[-1]["outcome"], "no_change")

    def test_unknown_context_strategy_exits_1(self):
        code, out = self.run_main(FakeModel(), {**self.env, "REPOAEGIS_CONTEXT": "mask"})
        self.assertEqual(code, 1)
        self.assertIn("REPOAEGIS_CONTEXT 只能是", out)
        self.assertFalse(os.path.exists(os.path.join(self.output, "trajectory.jsonl")))

    def test_missing_input_exits_1_without_trajectory(self):
        env = dict(self.env)
        del env["CONTENT_PATH"]
        code, out = self.run_main(FakeModel(), env)
        self.assertEqual(code, 1)
        self.assertIn("agent 没能开工：KeyError", out)
        self.assertFalse(os.path.exists(os.path.join(self.output, "trajectory.jsonl")))

    def test_not_a_git_repo_exits_1(self):
        os.makedirs(os.path.join(self.tmp.name, "empty"))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = main(self.env, os.path.join(self.tmp.name, "empty"), FakeModel())
        self.assertEqual(code, 1)
        self.assertIn("CalledProcessError", out.getvalue())

    def test_model_failure_still_exits_0(self):
        # 主循环跑到了结局（出错），退出码仍是 0，结局在轨迹里
        code, _ = self.run_main(FakeModel())  # 脚本是空的，第一次调用就抛异常
        self.assertEqual(code, 0)
        self.assertEqual(self.events()[-1]["outcome"], "error")


if __name__ == "__main__":
    unittest.main()
