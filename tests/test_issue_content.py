import re
import unittest

from repoaegis.issue_content import Change, Issue, Media, Source, find_media, omit_media, version_at
from repoaegis.github_api import Response

REPO = "octo/demo"
LABELED_AT = "2026-10-25T10:00:00Z"
MAINTAINER, OUTSIDER = "maint", "stranger"


def issue(number, body="", title="标题", author=MAINTAINER, created_at="2026-10-20T08:00:00Z",
          edits=(), renames=(), state="open"):
    return Issue(number, state, title, body, author, created_at, tuple(edits), tuple(renames))


class VersionAtTest(unittest.TestCase):
    def test_never_edited(self):
        version = version_at(issue(8, "原文", author=OUTSIDER), LABELED_AT)
        self.assertEqual(version.body, "原文")
        self.assertIsNone(version.body_change)
        self.assertIsNone(version.title_change)

    def test_original_entry_is_not_a_change(self):
        # 改过一次之后，修改记录里有两条：最早一条是发出时的原文，时间等于创建时间
        item = issue(8, "第二版", created_at="2026-10-20T08:00:00Z", edits=[
            ("2026-10-26T09:00:00Z", OUTSIDER, "第二版"),
            ("2026-10-20T08:00:00Z", OUTSIDER, "原文"),
        ])
        version = version_at(item, LABELED_AT)
        self.assertEqual(version.body, "原文")
        self.assertIsNone(version.body_change)

    def test_last_edit_before_label(self):
        item = issue(8, "第三版", edits=[
            ("2026-10-26T09:00:00Z", MAINTAINER, "第三版"),
            ("2026-10-24T09:00:00Z", OUTSIDER, "第二版"),
            ("2026-10-20T08:00:00Z", MAINTAINER, "原文"),
        ])
        version = version_at(item, LABELED_AT)
        self.assertEqual(version.body, "第二版")
        self.assertEqual(version.body_change, Change(OUTSIDER, "2026-10-24T09:00:00Z"))

    def test_same_second_counts_as_before(self):
        item = issue(8, edits=[(LABELED_AT, OUTSIDER, "第二版"), ("2026-10-20T08:00:00Z", MAINTAINER, "原文")])
        self.assertEqual(version_at(item, LABELED_AT).body_change, Change(OUTSIDER, LABELED_AT))

    def test_title_renames(self):
        renames = [("2026-10-24T09:00:00Z", OUTSIDER, "旧标题", "中间标题"),
                   ("2026-10-26T09:00:00Z", MAINTAINER, "中间标题", "新标题")]
        version = version_at(issue(8, title="新标题", renames=renames), LABELED_AT)
        self.assertEqual(version.title, "中间标题")
        self.assertEqual(version.title_change, Change(OUTSIDER, "2026-10-24T09:00:00Z"))

    def test_title_renamed_only_after_label(self):
        renames = [("2026-10-26T09:00:00Z", OUTSIDER, "旧标题", "新标题")]
        version = version_at(issue(8, title="新标题", renames=renames), LABELED_AT)
        self.assertEqual(version.title, "旧标题")
        self.assertIsNone(version.title_change)

    def test_created_after_label(self):
        self.assertIsNone(version_at(issue(9, created_at="2026-10-26T00:00:00Z"), LABELED_AT))

    def test_deleted_revision(self):
        item = issue(8, edits=[("2026-10-24T09:00:00Z", MAINTAINER, None), ("2026-10-20T08:00:00Z", MAINTAINER, "原文")])
        self.assertIsNone(version_at(item, LABELED_AT).body)


class FindMediaTest(unittest.TestCase):
    def kinds(self, body):
        return [media.kind for media in find_media(body)]

    def test_markdown_and_html_images(self):
        body = "看图 ![截图](https://example.com/a.png) 和 <img src=\"https://example.com/b.jpg\" width=300>"
        self.assertEqual(self.kinds(body), ["image", "image"])

    def test_reference_style_image(self):
        self.assertEqual(self.kinds("![截图][1]\n\n[1]: https://example.com/a.png"), ["image"])

    def test_bare_upload_link_is_image_or_video(self):
        body = "录屏：\nhttps://github.com/user-attachments/assets/0f3c2a1b-1234-4c5d-9e8f-abcdef012345\n"
        self.assertEqual(self.kinds(body), ["image_or_video"])

    def test_uploaded_file(self):
        found = find_media("日志见 [crash.log](https://github.com/user-attachments/files/123/crash.log)")
        self.assertEqual(found, [Media("file", "https://github.com/user-attachments/files/123/crash.log", "crash.log")])

    def test_video_tag(self):
        self.assertEqual(self.kinds('<video src="https://example.com/a.mp4" controls></video>'), ["video"])

    def test_badges_are_ignored(self):
        body = "![CI](https://github.com/o/r/actions/workflows/ci.yml/badge.svg) ![](https://img.shields.io/pypi/v/x)"
        self.assertEqual(self.kinds(body), [])

    def test_code_is_ignored(self):
        body = "```markdown\n![例子](https://example.com/a.png)\n```\n行内 `![x](https://example.com/b.png)`"
        self.assertEqual(self.kinds(body), [])

    def test_paste_sites_and_plain_links_are_not_attachments(self):
        body = "完整输出 https://gist.github.com/someone/abc123 ，文档 https://docs.python.org/3/library/re.html"
        self.assertEqual(self.kinds(body), [])

    def test_omit_media(self):
        body = "前 ![x](https://example.com/a.png) 中 https://github.com/user-attachments/files/1/out.log 后\n`![留](u.png)`"
        self.assertEqual(omit_media(body),
                         "前 [image omitted] 中 [attached file omitted: out.log] 后\n`![留](u.png)`")


class FakeGitHub:
    """代替 GitHub：GraphQL 按查询里出现的关键字返回准备好的数据，GET 按路径返回。"""

    def __init__(self, graphql_routes, get_routes=None):
        self.graphql_routes = graphql_routes
        self.get_routes = get_routes or {}
        self.queries = []

    def graphql(self, query, variables=None):
        self.queries.append((query, variables))
        for key, response in self.graphql_routes:
            if key in query:
                return response
        raise AssertionError(f"没有准备这条查询：{query[:80]}")

    def get(self, path_or_url):
        return self.get_routes[path_or_url]


def page(nodes, has_next=False, cursor=None):
    return {"pageInfo": {"hasNextPage": has_next, "endCursor": cursor}, "nodes": nodes}


def issue_node(number, edits=(), renames=(), edits_next=False):
    return {"__typename": "Issue", "number": number, "state": "OPEN", "title": "标题", "body": "正文",
            "createdAt": "2026-10-20T08:00:00Z", "author": {"login": OUTSIDER},
            "userContentEdits": page(list(edits), edits_next, "c1"), "timelineItems": page(list(renames))}


class SourceTest(unittest.TestCase):
    def test_issues_pr_and_missing(self):
        data = {"data": {"repository": {"n8": issue_node(8), "n9": {"__typename": "PullRequest"}, "n10": None}},
                "errors": [{"type": "NOT_FOUND", "path": ["repository", "n10"]}]}
        github = FakeGitHub([("issueOrPullRequest", Response(200, data))])
        found = Source(github, REPO).issues([8, 9, 10])
        self.assertEqual(found[8], Issue(8, "open", "标题", "正文", OUTSIDER, "2026-10-20T08:00:00Z"))
        self.assertEqual((found[9], found[10]), ("PullRequest", None))
        self.assertEqual(github.queries[0][1], {"owner": "octo", "name": "demo"})

    def test_other_errors_raise(self):
        data = {"data": {"repository": {"n8": None}}, "errors": [{"type": "RATE_LIMITED"}]}
        with self.assertRaises(RuntimeError):
            Source(FakeGitHub([("issueOrPullRequest", Response(200, data))]), REPO).issues([8])

    def test_edits_are_paged(self):
        first = issue_node(8, [{"editedAt": "2026-10-24T09:00:00Z", "editor": None, "diff": "第二版"}], edits_next=True)
        more = {"data": {"repository": {"issue": {"userContentEdits": page(
            [{"editedAt": "2026-10-20T08:00:00Z", "editor": {"login": OUTSIDER}, "diff": "原文"}])}}}}
        github = FakeGitHub([("after: $after", Response(200, more)),
                             ("issueOrPullRequest", Response(200, {"data": {"repository": {"n8": first}}}))])
        found = Source(github, REPO).issues([8])[8]
        self.assertEqual(found.edits, (("2026-10-24T09:00:00Z", "", "第二版"),
                                       ("2026-10-20T08:00:00Z", OUTSIDER, "原文")))
        self.assertEqual(github.queries[1][1]["after"], "c1")

    def test_batches(self):
        asked = []

        def answer(query, variables=None):
            numbers = [int(n) for n in re.findall(r"n(\d+): issueOrPullRequest", query)]
            asked.append(len(numbers))
            return Response(200, {"data": {"repository": {f"n{n}": {"__typename": "PullRequest"} for n in numbers}}})

        github = FakeGitHub([])
        github.graphql = answer
        found = Source(github, REPO).issues(list(range(1, 46)))
        self.assertEqual(set(found.values()), {"PullRequest"})
        self.assertEqual(len(found), 45)
        self.assertEqual(asked, [20, 20, 5])

    def test_is_allowed_is_cached(self):
        path = f"/repos/{REPO}/collaborators/{MAINTAINER}/permission"
        github = FakeGitHub([], {path: Response(200, {"permission": "write", "role_name": "maintain"})})
        source = Source(github, REPO)
        self.assertTrue(source.is_allowed(MAINTAINER))
        github.get_routes.clear()
        self.assertTrue(source.is_allowed(MAINTAINER))
        self.assertFalse(source.is_allowed(""))


if __name__ == "__main__":
    unittest.main()
