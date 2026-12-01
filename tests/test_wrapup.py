import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest import mock

from repoaegis import wrapup
from repoaegis.github_api import Response
from repoaegis.precheck import COMMENT_MARKER
from repoaegis.wrapup import State, comment_body, update_comment

SERVER = "https://github.com"
RUN_URL = "https://github.com/octo/demo/actions/runs/42"
PR_URL = "https://github.com/octo/demo/pull/9"


def body(state, labeler="writer"):
    return comment_body(state, "agent-fix", labeler, RUN_URL, SERVER)


def checked(result, **fields):
    return {"result": result, **fields}


class CommentBodyTest(unittest.TestCase):
    def test_pr_opened(self):
        kind, text = body(State("success", "success", "success", "opened", PR_URL))
        self.assertEqual(kind, "pr")
        self.assertIn(f"draft pull request: {PR_URL}", text)
        self.assertIn("AI model", text)
        self.assertIn("added by writer", text)
        self.assertTrue(text.endswith(COMMENT_MARKER))
        self.assertEqual(body(State("success", "success", "success", "exists", PR_URL))[0], "pr")

    def test_pr_link_from_another_site_is_not_trusted(self):
        kind, _ = body(State("success", "success", "success", "opened", "https://evil.example/pull/1"))
        self.assertEqual(kind, "error")

    def test_no_change_quotes_the_cleaned_summary(self):
        state = State("success", "success", "skipped", check_result=checked("no_change", summary="Not a bug `@x`"))
        kind, text = body(state)
        self.assertEqual(kind, "no_change")
        self.assertIn("> Not a bug `@x`", text)
        self.assertIn(RUN_URL, text)
        state = State("success", "success", "skipped", check_result=checked("no_change", summary=None))
        self.assertIn("not quoted", body(state)[1])

    def test_blocked_lists_reasons(self):
        reasons = [{"message": f"`f{i}` is a protected file"} for i in range(12)]
        state = State("success", "success", "skipped", check_result=checked("blocked", blocked=reasons))
        kind, text = body(state)
        self.assertEqual(kind, "blocked")
        self.assertIn("- `f0` is a protected file", text)
        self.assertNotIn("`f10`", text)
        self.assertIn("- and 2 more", text)

    def test_stopped(self):
        state = State("success", "success", "skipped", check_result=checked("not_submitted", outcome="timeout"))
        kind, text = body(state)
        self.assertEqual(kind, "stopped")
        self.assertIn("ran out of time", text)
        self.assertIn("Add `agent-fix` again", text)
        # agent 作业被 AWF 杀掉、产出检查没跑：按轨迹结尾说
        self.assertIn("limit", body(State("failure", "skipped", "skipped", outcome="limit"))[1])
        self.assertEqual(body(State("failure", "skipped", "skipped", outcome="unfinished"))[0], "error")

    def test_cancelled_publish_failed_and_closed(self):
        self.assertEqual(body(State("cancelled", "skipped", "skipped"))[0], "cancelled")
        self.assertEqual(body(State("success", "success", "cancelled"))[0], "cancelled")
        kind, text = body(State("success", "success", "failure", "failed", "", "an error occurred while publishing"))
        self.assertEqual(kind, "publish_failed")
        self.assertIn("re-run the failed jobs", text)
        self.assertEqual(body(State("success", "success", "failure"))[0], "publish_failed")
        kind, text = body(State("success", "success", "success", "skipped", "", "the issue was closed before x"))
        self.assertEqual(kind, "issue_closed")
        self.assertIn("the issue was closed before x", text)

    def test_check_job_failed_is_an_error(self):
        self.assertEqual(body(State("success", "failure", "skipped"))[0], "error")


class FakeGitHub:
    def __init__(self, patch_status=200):
        self.patch_status = patch_status
        self.patches, self.posts = [], []

    def patch(self, path, payload):
        self.patches.append((path, payload))
        return Response(self.patch_status, {} if self.patch_status == 200 else None)

    def post(self, path, payload=None):
        self.posts.append((path, payload))
        return Response(201, {"id": 777})


class UpdateCommentTest(unittest.TestCase):
    def test_updates_the_start_comment(self):
        github = FakeGitHub()
        update_comment(github, "octo/demo", 8, "555", "text")
        self.assertEqual(github.patches, [("/repos/octo/demo/issues/comments/555", {"body": "text"})])
        self.assertEqual(github.posts, [])

    def test_posts_a_new_comment_when_missing(self):
        github = FakeGitHub(patch_status=404)
        self.assertIn("777", update_comment(github, "octo/demo", 8, "555", "text"))
        self.assertEqual(github.posts, [("/repos/octo/demo/issues/8/comments", {"body": "text"})])
        github = FakeGitHub()
        update_comment(github, "octo/demo", 8, "", "text")
        self.assertEqual((github.patches, len(github.posts)), ([], 1))

    def test_other_errors_raise(self):
        with self.assertRaises(RuntimeError):
            update_comment(FakeGitHub(patch_status=403), "octo/demo", 8, "555", "text")


class MainTest(unittest.TestCase):
    def test_main_reads_artifacts_and_updates(self):
        with tempfile.TemporaryDirectory() as tmp:
            check_path = os.path.join(tmp, "check.json")
            with open(check_path, "w", encoding="utf-8") as out:
                json.dump(checked("no_change", summary="Nothing to fix"), out)
            env = {"GITHUB_REPOSITORY": "octo/demo", "GITHUB_RUN_ID": "42", "GITHUB_TOKEN": "t", "LABEL": "agent-fix",
                   "LABELER": "writer", "ISSUE_NUMBER": "8", "COMMENT_ID": "555", "AGENT_RESULT": "success",
                   "CHECK_RESULT": "success", "PUBLISH_RESULT": "skipped", "CHECK_PATH": check_path,
                   "TRAJECTORY_PATH": os.path.join(tmp, "missing.jsonl"),
                   "GITHUB_STEP_SUMMARY": os.path.join(tmp, "summary.md")}
            github = FakeGitHub()
            with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(wrapup, "GitHub",
                                                                                 return_value=github):
                with redirect_stdout(io.StringIO()):
                    wrapup.main()
            self.assertIn("> Nothing to fix", github.patches[0][1]["body"])
            with open(env["GITHUB_STEP_SUMMARY"], encoding="utf-8") as file:
                self.assertIn("no_change", file.read())


if __name__ == "__main__":
    unittest.main()
