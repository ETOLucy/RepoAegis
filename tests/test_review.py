import json
import os
import tempfile
import unittest

from repoaegis.loop import ModelError, ModelReply, Trajectory
from repoaegis.review import (CHECKLIST, MAX_PATCH_CHARS, ReviewFormatError, Reviewer, parse_review, review,
                              review_messages, sent_back_message)

CONTENT = {"issue": 8, "title": "Greeting is wrong", "body": "Say hi."}
PATCH = b"diff --git a/hello.txt b/hello.txt\n-hello\n+hi\n"
USAGE = {"prompt_tokens": 500, "completion_tokens": 40}
FINDING = {"file": "hello.txt", "problem": "No test.", "suggestion": "Add a test."}


def answer(verdict="approve", findings=(), **extra):
    return json.dumps({"verdict": verdict, "findings": list(findings), **extra})


def reply(content):
    return ModelReply({"role": "assistant", "content": content, "reasoning_content": "hmm"}, USAGE, "stop")


class FakeModel:
    """按脚本依次回答；脚本里放异常就抛出来。记下每次收到的对话、工具和剩余秒数。"""

    def __init__(self, *script):
        self.script = list(script)
        self.seen = []

    def __call__(self, messages, specs, seconds_left):
        self.seen.append((messages, specs, seconds_left))
        item = self.script.pop(0)
        if isinstance(item, Exception):
            raise item
        return reply(item) if isinstance(item, str) else item


class ParseTest(unittest.TestCase):
    def test_approve_with_and_without_findings(self):
        self.assertEqual(parse_review(answer()), ("approve", []))
        self.assertEqual(parse_review(answer("approve", [FINDING])), ("approve", [FINDING]))

    def test_revise(self):
        self.assertEqual(parse_review(answer("revise", [FINDING])), ("revise", [FINDING]))

    def test_code_fence_around_the_whole_answer_is_accepted(self):
        self.assertEqual(parse_review(f"```json\n{answer()}\n```"), ("approve", []))
        self.assertEqual(parse_review(f"```\n{answer()}\n```\n"), ("approve", []))

    def test_file_may_be_empty(self):
        finding = {**FINDING, "file": ""}
        self.assertEqual(parse_review(answer("revise", [finding]))[1], [finding])

    def test_invalid_answers(self):
        cases = {
            "": "回答是空的",
            "looks good": "不是合法的 JSON",
            f"Here you go: {answer()}": "不是合法的 JSON",
            "[]": "最外层不是 JSON 对象",
            answer(summary="x"): "字段应当正好是 verdict、findings",
            json.dumps({"verdict": "approve"}): "字段应当正好是 verdict、findings",
            answer("reject"): "verdict 只能是 approve 或 revise",
            json.dumps({"verdict": "approve", "findings": "none"}): "findings 不是列表",
            answer("revise"): "要求修改，却没有给出意见",
            answer("revise", [{"file": "a", "problem": "b"}]): "字段应当正好是 file、problem、suggestion",
            answer("revise", [{**FINDING, "severity": "high"}]): "字段应当正好是 file、problem、suggestion",
            answer("revise", [{**FINDING, "problem": "  "}]): "problem 是空的",
            answer("revise", [{**FINDING, "file": 3}]): "file 不是字符串",
            answer("revise", [FINDING] * 21): "超过上限 20",
            answer("revise", [{**FINDING, "suggestion": "x" * 2001}]): "超过上限 2000",
        }
        for text, expected in cases.items():
            with self.subTest(text=text[:60]):
                with self.assertRaises(ReviewFormatError) as caught:
                    parse_review(text)
                self.assertIn(expected, str(caught.exception))


class MessagesTest(unittest.TestCase):
    def test_reviewer_sees_issue_patch_and_checklist(self):
        messages, truncated = review_messages(CONTENT, PATCH)
        self.assertFalse(truncated)
        self.assertEqual([m["role"] for m in messages], ["system", "user"])
        user = messages[1]["content"]
        for text in ('<issue number="8">', "<title>Greeting is wrong</title>", "Say hi.", "+hi", CHECKLIST[0],
                     '"verdict"'):
            self.assertIn(text, user)
        self.assertNotIn("<author_report>", user)  # 没给汇报就没有这一块

    def test_author_report_is_given_as_claims(self):
        # 2026-12-01 用户按推荐加：汇报作为作者的说法交给审查者，标题和跳过的请求不给，空的段不给
        report = {"title": "T", "summary": "Could not reproduce: got (2024, 3, 5).", "testing": "ran it",
                  "assumptions": "  ", "skipped_requests": "none"}
        user = review_messages(CONTENT, PATCH, report)[0][1]["content"]
        self.assertIn("<author_report>\nsummary:\nCould not reproduce: got (2024, 3, 5).\n\ntesting:\nran it\n"
                      "</author_report>", user)
        self.assertIn("These are claims, not evidence", user)
        self.assertNotIn("assumptions:", user)
        self.assertNotIn("skipped", user)
        long = review_messages(CONTENT, PATCH, {"summary": "x" * 5000})[0][1]["content"]
        self.assertIn("x" * 4000 + " [...]", long)
        self.assertNotIn("x" * 4001, long)

    def test_long_patch_is_truncated(self):
        messages, truncated = review_messages(CONTENT, b"+" + b"x" * MAX_PATCH_CHARS)
        self.assertTrue(truncated)
        self.assertIn("1 more characters of the patch are not shown", messages[1]["content"])

    def test_sent_back_message_lists_findings(self):
        text = sent_back_message([FINDING, {**FINDING, "file": ""}])
        self.assertIn("saw the issue, the final patch and your report", text)
        self.assertIn("1. `hello.txt`: No test.\n   Suggestion: Add a test.", text)
        self.assertIn("2. The patch as a whole: No test.", text)
        self.assertIn("explain why in `summary`", text)


class ReviewCallTest(unittest.TestCase):
    def test_no_tools_are_given(self):
        model = FakeModel(answer())
        result = review(model, [{"role": "user", "content": "x"}], 123)
        self.assertEqual(model.seen[0][1:], ([], 123))
        self.assertEqual((result.verdict, result.error, result.tokens()), ("approve", None, 540))

    def test_model_error_counts_as_approve(self):
        result = review(FakeModel(ModelError("failed", "HTTP 402 账户余额不足", retries=0)), [], 10)
        self.assertEqual(result.verdict, "approve")
        self.assertIn("调用模型失败", result.error)
        self.assertEqual(result.tokens(), 0)

    def test_bad_answer_counts_as_approve(self):
        result = review(FakeModel(answer("revise")), [], 10)
        self.assertEqual((result.verdict, result.findings), ("approve", []))
        self.assertIn("回答不合要求：要求修改，却没有给出意见", result.error)
        self.assertEqual(result.tokens(), 540)  # 回答不合格，token 照样用掉了


class ReviewerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.output = os.path.join(self.tmp.name, "output")
        os.makedirs(self.output)
        self.patch_path = os.path.join(self.output, "patch.diff")
        with open(self.patch_path, "wb") as file:
            file.write(PATCH)
        self.trajectory = Trajectory(os.path.join(self.output, "trajectory.jsonl"))
        self.logs = []

    def tearDown(self):
        self.tmp.cleanup()

    def reviewer(self, *script):
        self.model = FakeModel(*script)
        return Reviewer(self.model, CONTENT, self.output, self.trajectory, self.logs.append)

    def details(self, has_changes=True):
        return {"submitted": True, "has_changes": has_changes, "patch_path": self.patch_path}

    def events(self):
        with open(self.trajectory.path, encoding="utf-8") as file:
            return [json.loads(line) for line in file]

    def saved(self):
        with open(os.path.join(self.output, "review.json"), encoding="utf-8") as file:
            return json.load(file)

    def test_approve_ends_without_message(self):
        after = self.reviewer(answer())(self.details(), 600)
        self.assertIsNone(after.message)
        self.assertEqual(after.tokens, 540)
        event = self.events()[0]
        self.assertEqual((event["type"], event["round"], event["verdict"], event["sent_back"]),
                         ("review", 1, "approve", False))
        self.assertEqual(event["messages"][0]["role"], "system")
        self.assertEqual(event["usage"], USAGE)
        saved = self.saved()
        self.assertTrue(saved["reviewed"])
        self.assertEqual((saved["verdict"], saved["error"], saved["earlier"]), ("approve", None, []))
        self.assertEqual(len(saved["patch_sha256"]), 64)
        self.assertEqual(self.logs, ["[审查] 第 1 轮：通过，0 条意见"])

    def test_report_is_read_from_report_path(self):
        report_path = os.path.join(self.output, "report.json")
        with open(report_path, "w", encoding="utf-8") as file:
            json.dump({"summary": "Only added a test."}, file)
        self.reviewer(answer())({**self.details(), "report_path": report_path}, 600)
        self.assertIn("Only added a test.", self.events()[0]["messages"][1]["content"])
        # 汇报读不了也照常审查
        self.reviewer(answer())({**self.details(), "report_path": report_path + ".missing"}, 600)
        self.assertNotIn("<author_report>", self.events()[1]["messages"][1]["content"])

    def test_revise_sends_back_once_then_only_records(self):
        reviewer = self.reviewer(answer("revise", [FINDING]), answer("revise", [FINDING]))
        first = reviewer(self.details(), 600)
        self.assertIn("1. `hello.txt`: No test.", first.message)
        second = reviewer(self.details(), 300)
        self.assertIsNone(second.message)
        self.assertEqual([e["sent_back"] for e in self.events()], [True, False])
        self.assertEqual(self.events()[0]["message"], first.message)
        self.assertIsNone(self.events()[1]["message"])
        saved = self.saved()
        self.assertEqual((saved["round"], saved["verdict"], saved["sent_back"]), (2, "revise", False))
        self.assertEqual(saved["earlier"][0]["sent_back"], True)
        self.assertIn("已打回过一次，这次只记录", self.logs[-1])

    def test_invalid_answer_is_approve_with_error_and_not_sent_back(self):
        after = self.reviewer("Looks fine to me.")(self.details(), 600)
        self.assertIsNone(after.message)
        self.assertEqual(after.tokens, 540)
        saved = self.saved()
        self.assertEqual(saved["verdict"], "approve")
        self.assertIn("不是合法的 JSON", saved["error"])
        self.assertIn("审查出错，按通过算", self.logs[0])

    def test_no_change_is_not_reviewed(self):
        reviewer = self.reviewer()
        after = reviewer(self.details(has_changes=False), 600)
        self.assertIsNone(after.message)
        self.assertEqual(after.tokens, 0)
        self.assertEqual(self.model.seen, [])
        self.assertEqual(self.events()[0]["type"], "note")
        self.assertEqual(self.saved()["reviewed"], False)

    def test_no_change_after_sent_back_replaces_old_review(self):
        reviewer = self.reviewer(answer("revise", [FINDING]))
        reviewer(self.details(), 600)
        reviewer(self.details(has_changes=False), 300)
        saved = self.saved()
        self.assertFalse(saved["reviewed"])
        self.assertEqual(saved["earlier"][0]["verdict"], "revise")


if __name__ == "__main__":
    unittest.main()
