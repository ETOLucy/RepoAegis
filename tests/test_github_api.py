import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from repoaegis.github_api import GitHub, Response, is_allowed

REPO = "octo/demo"


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/moved":
            self.send_response(301)
            self.send_header("Location", "/elsewhere")
            self.end_headers()
        elif self.path == "/gone":
            self.send_response(410)
            self.end_headers()
        else:
            body = json.dumps([{"auth": self.headers["Authorization"]}]).encode()
            self.send_response(200)
            self.send_header("Link", '<http://x/page2>; rel="next", <http://x/page9>; rel="last"')
            self.end_headers()
            self.wfile.write(body)

    def do_POST(self):
        # 把收到的 JSON 原样还回去，检查 POST 带上了内容
        length = int(self.headers.get("Content-Length") or 0)
        payload = json.loads(self.rfile.read(length) or b"null")
        body = json.dumps({"got": payload, "type": self.headers.get("Content-Type")}).encode()
        self.send_response(201)
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class GitHubClientTest(unittest.TestCase):
    """用本机上的一个小 HTTP 服务代替 GitHub，检查客户端怎么处理状态码、分页和 POST。"""

    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.github = GitHub("t0ken", f"http://127.0.0.1:{cls.server.server_port}", retries=1)

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def test_redirect_is_not_followed(self):
        self.assertEqual(self.github.get("/moved").status, 301)

    def test_client_error_is_returned(self):
        self.assertEqual(self.github.get("/gone"), Response(410))

    def test_ok_with_token_and_next_link(self):
        response = self.github.get("/list")
        self.assertEqual(response, Response(200, [{"auth": "Bearer t0ken"}], "http://x/page2"))

    def test_post_sends_json(self):
        response = self.github.post("/comments", {"body": "你好"})
        self.assertEqual(response.status, 201)
        self.assertEqual(response.data, {"got": {"body": "你好"}, "type": "application/json"})


class FakeGitHub:
    def __init__(self, routes):
        self.routes = routes

    def get(self, path):
        return self.routes[path]


class IsAllowedTest(unittest.TestCase):
    def path(self, login):
        return f"/repos/{REPO}/collaborators/{login}/permission"

    def test_write_and_admin_are_allowed(self):
        # 接口把 Maintain 记作 write
        for permission, role in (("write", "maintain"), ("write", "write"), ("admin", "admin")):
            github = FakeGitHub({self.path("a"): Response(200, {"permission": permission, "role_name": role})})
            self.assertEqual(is_allowed(github, REPO, "a"), (True, role))

    def test_triage_and_read_are_not(self):
        github = FakeGitHub({self.path("a"): Response(200, {"permission": "read", "role_name": "triage"})})
        self.assertEqual(is_allowed(github, REPO, "a"), (False, "triage"))

    def test_not_a_collaborator(self):
        self.assertEqual(is_allowed(FakeGitHub({self.path("a"): Response(404)}), REPO, "a"), (False, "不是协作者"))

    def test_other_errors_raise(self):
        with self.assertRaises(RuntimeError):
            is_allowed(FakeGitHub({self.path("a"): Response(403)}), REPO, "a")

    def test_login_is_quoted(self):
        github = FakeGitHub({self.path("a%2Fb"): Response(404)})
        self.assertEqual(is_allowed(github, REPO, "a/b")[0], False)


if __name__ == "__main__":
    unittest.main()
