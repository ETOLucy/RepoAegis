import contextlib
import io
import json
import os
import subprocess
import tempfile
import unittest

from repoaegis.agent import main
from repoaegis.loop import ModelReply

USAGE = {"prompt_tokens": 100, "completion_tokens": 10}
REPORT = {"title": "Fix greeting", "summary": "s", "testing": "t", "assumptions": "", "skipped_requests": ""}


def call(name, arguments, call_id):
    return {"id": call_id, "type": "function", "function": {"name": name, "arguments": json.dumps(arguments)}}


class FakeModel:
    """按脚本依次回复，每次回复调用一个工具。记下每次收到的对话。"""
    model = "fake-model"

    def __init__(self, *calls):
        self.calls = list(calls)
        self.seen = []

    def parameters(self):
        return {"reasoning_effort": "high"}

    def __call__(self, messages, specs, seconds_left):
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
                                   "resume_run_id": None})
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

    def test_run_start_fields(self):
        self.run_main(FakeModel(("submit", REPORT), ("submit", REPORT)))
        start = self.events()[0]
        self.assertEqual(start["type"], "run_start")
        self.assertEqual(start["issue_url"], "https://github.com/octo/demo/issues/8")
        self.assertEqual(start["run_url"], "https://github.com/octo/demo/actions/runs/42")
        self.assertEqual((start["labeled_by"], start["base_commit"], start["version"]), ("octocat", self.head, "abc1234"))
        self.assertEqual(start["model"], "fake-model")
        self.assertEqual([tool["function"]["name"] for tool in start["tools"]],
                         ["bash", "str_replace_editor", "read_issue_ref", "submit"])
        self.assertEqual([message["role"] for message in start["messages"]], ["system", "user"])
        self.assertEqual(self.events()[-1]["outcome"], "no_change")

    def test_first_messages_reach_model(self):
        model = FakeModel(("submit", REPORT), ("submit", REPORT))
        self.run_main(model)
        self.assertIn("Greeting is wrong", model.seen[0][1]["content"])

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

    def test_resume_checkpoint_is_warned(self):
        self.write_json(self.env["SNAPSHOT_PATH"], {"issue": 8, "labeler": "octocat",
                                                   "labeled_at": "2026-11-03T10:00:00Z", "resume_run_id": 7})
        code, out = self.run_main(FakeModel(("submit", REPORT), ("submit", REPORT)))
        self.assertEqual(code, 0)
        self.assertIn("::warning::有运行 7 留下的暂停 checkpoint", out)


if __name__ == "__main__":
    unittest.main()
