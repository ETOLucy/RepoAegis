import base64
import hashlib
import json
import os
import subprocess
import tempfile
import unittest

from repoaegis.github_api import Response
from repoaegis.publish import Published, auth_env, branch_name, open_pr, publish

GIT_ENV = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"}
REPO = "octo/demo"
RUN_ID = "42"
RUN_URL = f"https://github.com/{REPO}/actions/runs/{RUN_ID}"
BRANCH = branch_name(8, RUN_ID)
PR_URL = "https://github.com/octo/demo/pull/9"
MEMORY = b'{\n  "version": 1,\n  "entries": []\n}\n'


def git(repo, *args):
    return subprocess.run(["git", *args], cwd=repo, env=GIT_ENV, capture_output=True, check=True).stdout.decode()


class FakeGitHub:
    """代替 GitHub：issue 的状态、已有的 PR 按设定回答，记下开 PR 的请求。"""

    def __init__(self, state="open", locked=False, prs=(), create_status=201):
        self.issue = {"state": state, "locked": locked}
        self.prs = list(prs)
        self.create_status = create_status
        self.created = []

    def get(self, path):
        if path == f"/repos/{REPO}/issues/8":
            return Response(200, self.issue)
        if path.startswith(f"/repos/{REPO}/pulls?head=octo%3Arepoaegis%2Fissue-8-42&state=all"):
            return Response(200, [{"html_url": url} for url in self.prs])
        raise AssertionError(path)

    def post(self, path, payload=None):
        assert path == f"/repos/{REPO}/pulls", path
        self.created.append(payload)
        if self.create_status == 201:
            self.prs.append(PR_URL)
            return Response(201, {"html_url": PR_URL, "number": 9})
        return Response(self.create_status)


class PublishTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        tmp = self._tmp.name
        self.origin = os.path.join(tmp, "origin.git")
        seed = os.path.join(tmp, "seed")
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", self.origin], check=True)
        subprocess.run(["git", "init", "-q", "-b", "main", seed], check=True)
        with open(os.path.join(seed, "app.py"), "w") as out:
            out.write("def parse_date(text):\n    return text\n")
        git(seed, "add", "-A")
        git(seed, "commit", "-q", "-m", "base")
        git(seed, "push", "-q", self.origin, "main")
        # 发布作业的检出：只取最新一次提交，和工作流里 fetch-depth: 1 一样
        self.repo = os.path.join(tmp, "repo")
        subprocess.run(["git", "clone", "-q", "--depth", "1", f"file://{self.origin}", self.repo], check=True)
        self.base = git(self.repo, "rev-parse", "HEAD").strip()
        with open(os.path.join(self.repo, "app.py"), "w") as out:
            out.write("def parse_date(text):\n    return text or None\n")
        self.patch = subprocess.run(["git", "diff", "--binary"], cwd=self.repo, capture_output=True,
                                    check=True).stdout
        git(self.repo, "checkout", "-q", "--", "app.py")
        self.logs = []

    def tearDown(self):
        self._tmp.cleanup()

    def check(self, memory=None):
        return {"base_commit": self.base, "patch_sha256": hashlib.sha256(self.patch).hexdigest(),
                "title": "Fix parse_date", "body": "Body\n\nCloses #8",
                "memory": {"included": memory is not None,
                           "sha256": hashlib.sha256(memory).hexdigest() if memory else None}}

    def publish(self, github, memory=None):
        return publish(github, REPO, self.repo, self.check(memory), self.patch, memory, 8, RUN_ID, RUN_URL, "main",
                       auth_env("t0ken", "https://github.com"), log=self.logs.append)

    def remote_head(self):
        out = subprocess.run(["git", "ls-remote", self.origin, f"refs/heads/{BRANCH}"], capture_output=True,
                             check=True).stdout.decode().split()
        return out[0] if out else None

    def test_opens_a_draft_pr_with_one_commit(self):
        github = FakeGitHub()
        self.assertEqual(self.publish(github), Published("opened", PR_URL))
        self.assertEqual(github.created, [{"title": "Fix parse_date", "head": BRANCH, "base": "main",
                                           "body": "Body\n\nCloses #8", "draft": True}])
        head = self.remote_head()
        self.assertEqual(git(self.origin, "rev-parse", f"{head}^"), self.base + "\n")
        self.assertIn("return text or None", git(self.origin, "show", f"{head}:app.py"))
        self.assertIn("github-actions[bot]", git(self.origin, "log", "-1", "--format=%an", head))
        self.assertIn("issue #8", git(self.origin, "log", "-1", "--format=%B", head))
        # 工作区没被碰过
        self.assertEqual(git(self.repo, "status", "--porcelain"), "")

    def test_memory_goes_in_a_separate_commit(self):
        self.publish(FakeGitHub(), memory=MEMORY)
        head = self.remote_head()
        self.assertEqual(git(self.origin, "show", f"{head}:.repoaegis/memory.json").encode(), MEMORY)
        self.assertEqual(git(self.origin, "diff", "--name-only", f"{head}^", head), ".repoaegis/memory.json\n")
        self.assertEqual(git(self.origin, "rev-parse", f"{head}~2"), self.base + "\n")

    def test_rerun_does_not_push_or_open_twice(self):
        github = FakeGitHub()
        self.publish(github)
        head = self.remote_head()
        self.assertEqual(self.publish(github), Published("exists", PR_URL))
        self.assertEqual(len(github.created), 1)
        # 分支推上去了、PR 没开成：重跑时不再推，只开 PR
        self.assertEqual(self.publish(FakeGitHub()).status, "opened")
        self.assertEqual(self.remote_head(), head)
        self.assertTrue(any("已经推过" in line for line in self.logs))

    def test_closed_or_locked_issue_is_skipped_before_pushing(self):
        for github, word in ((FakeGitHub(state="closed"), "closed"), (FakeGitHub(locked=True), "locked")):
            result = self.publish(github)
            self.assertEqual(result.status, "skipped")
            self.assertIn(word, result.reason)
            self.assertEqual(github.created, [])
        self.assertIsNone(self.remote_head())

    def test_422_means_existing_pr_or_failure(self):
        github = FakeGitHub(create_status=422)
        result = self.publish(github)
        self.assertEqual(result.status, "failed")
        self.assertIn("draft", result.reason)
        # 上一次其实开成功了、只是结果没记下：422 之后再查一次就找到了
        self.assertEqual(open_pr(FakeGitHub(prs=[PR_URL], create_status=422), REPO, BRANCH, "main", "t", "b"),
                         Published("exists", PR_URL))

    def test_mismatched_patch_is_refused(self):
        check = self.check()
        check["patch_sha256"] = "0" * 64
        with self.assertRaises(RuntimeError):
            publish(FakeGitHub(), REPO, self.repo, check, self.patch, None, 8, RUN_ID, RUN_URL, "main", {})
        self.assertIsNone(self.remote_head())

    def test_auth_env_keeps_the_token_out_of_argv(self):
        env = auth_env("t0ken", "https://github.com/")
        self.assertEqual(env["GIT_CONFIG_KEY_0"], "http.https://github.com/.extraheader")
        self.assertEqual(env["GIT_CONFIG_VALUE_0"],
                         "AUTHORIZATION: basic " + base64.b64encode(b"x-access-token:t0ken").decode())


if __name__ == "__main__":
    unittest.main()
