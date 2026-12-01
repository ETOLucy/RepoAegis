import unittest
from datetime import UTC, datetime

from repoaegis.github_api import Response
from repoaegis.precheck import COMMENT_MARKER, START_TEXT
from repoaegis.reconcile import reconcile

REPO = "octo/demo"
NOW = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
SERVER = "https://github.com"


def start_body(run_id):
    text = START_TEXT.format(label="agent-fix", sender="writer", run_url=f"{SERVER}/{REPO}/actions/runs/{run_id}")
    return f"{text}\n\n{COMMENT_MARKER}"


def comment(cid, run_id, login="github-actions[bot]", body=None, created="2026-12-01T06:00:00Z"):
    return {"id": cid, "user": {"login": login}, "body": body if body is not None else start_body(run_id),
            "created_at": created}


class FakeGitHub:
    """评论分两页给出；运行的状态按 runs 回答，不在 runs 里的回 404。"""

    def __init__(self, pages, runs):
        self.pages = pages
        self.runs = runs
        self.listed = []
        self.patches = []

    def get(self, path):
        if "/issues/comments" in path:
            self.listed.append(path)
            page = 1 if path.endswith("page=2") else 0
            next_url = f"https://api.github.com/repos/{REPO}/issues/comments?page=2"
            return Response(200, self.pages[page], next_url if page == 0 and len(self.pages) > 1 else None)
        run_id = path.rsplit("/", 1)[1]
        if run_id not in self.runs:
            return Response(404)
        status, updated = self.runs[run_id]
        return Response(200, {"status": status, "updated_at": updated})

    def patch(self, path, payload):
        self.patches.append((path, payload))
        return Response(200, {})


class ReconcileTest(unittest.TestCase):
    def test_only_stale_start_comments_are_updated(self):
        pages = [
            [comment(1, "101"),  # 运行 3 小时前结束：改
             comment(2, "102"),  # 运行 1 小时前结束：还在宽限期内
             comment(3, "103"),  # 运行还在跑
             comment(4, "101", login="mallory"),  # 别人写的评论，带了标记也不碰
             comment(5, "101", body=f"RepoAegis opened a draft pull request: x\n\n{COMMENT_MARKER}")],  # 已收尾
            [comment(6, "999", created="2026-11-29T00:00:00Z"),  # 运行查不到、评论发出超过一天：改
             comment(7, "998")],  # 运行查不到、评论才发出 6 小时：不动
        ]
        runs = {"101": ("completed", "2026-12-01T09:00:00Z"), "102": ("completed", "2026-12-01T11:00:00Z"),
                "103": ("in_progress", "2026-12-01T11:59:00Z")}
        github = FakeGitHub(pages, runs)
        logs = []
        updated = reconcile(github, REPO, "agent-fix", SERVER, now=NOW, log=logs.append)
        self.assertEqual(updated, [1, 6])
        self.assertEqual(len(github.listed), 2)
        self.assertIn("since=2026-11-24T12%3A00%3A00Z", github.listed[0])
        path, payload = github.patches[0]
        self.assertEqual(path, f"/repos/{REPO}/issues/comments/1")
        self.assertIn("did not finish normally", payload["body"])
        self.assertIn("Add `agent-fix` again", payload["body"])
        self.assertIn(f"{SERVER}/{REPO}/actions/runs/101", payload["body"])
        self.assertTrue(payload["body"].endswith(COMMENT_MARKER))
        # 改过的评论不再是"正在处理"，下一次对账不会再改
        self.assertFalse(payload["body"].startswith("RepoAegis is working"))
        self.assertEqual(len(logs), 2)

    def test_grace_period_is_configurable(self):
        github = FakeGitHub([[comment(2, "102")]], {"102": ("completed", "2026-12-01T11:00:00Z")})
        self.assertEqual(reconcile(github, REPO, "agent-fix", SERVER, now=NOW, grace_hours=0.5, log=lambda t: None),
                         [2])


if __name__ == "__main__":
    unittest.main()
