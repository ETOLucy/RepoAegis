"""密钥代理的测试：上游是本机起的假服务，不连真实接口。"""

import http.client
import http.server
import threading
import unittest

from repoaegis.evaluation.keyproxy import PLACEHOLDER_KEY, KeyProxy

REAL_KEY = "sk-real-key-for-tests-only"
CHUNKS = [b'data: {"choices":[{"delta":{"content":"he"}}]}\n\n', b'data: {"choices":[{"delta":{"content":"y"}}]}\n\n',
          b"data: [DONE]\n\n"]


class FakeUpstream:
    """假的模型服务：记下收到的请求头和正文，分块流式回三段。"""

    def __init__(self):
        self.seen = []
        upstream = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                upstream.seen.append((self.path, dict(self.headers), body))
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                for chunk in CHUNKS:
                    self.wfile.write(b"%x\r\n%s\r\n" % (len(chunk), chunk))
                    self.wfile.flush()
                self.wfile.write(b"0\r\n\r\n")

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class KeyProxyTest(unittest.TestCase):
    def setUp(self):
        self.upstream = FakeUpstream()
        self.addCleanup(self.upstream.close)
        self.proxy = KeyProxy(REAL_KEY, self.upstream.url).__enter__()
        self.addCleanup(self.proxy.__exit__)

    def post(self, path="/chat/completions", key=PLACEHOLDER_KEY, body=b'{"stream": true}'):
        port = int(self.proxy.url.rsplit(":", 1)[1])
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        self.addCleanup(connection.close)
        connection.request("POST", path, body=body, headers={"Authorization": f"Bearer {key}",
                                                             "Content-Type": "application/json"})
        response = connection.getresponse()
        return response, response.read()

    def test_swaps_key_and_streams(self):
        response, body = self.post()
        self.assertEqual(response.status, 200)
        self.assertEqual(response.getheader("Content-Type"), "text/event-stream")
        self.assertEqual(body, b"".join(CHUNKS))
        path, headers, sent = self.upstream.seen[0]
        self.assertEqual(path, "/chat/completions")
        self.assertEqual(headers["Authorization"], f"Bearer {REAL_KEY}")
        self.assertEqual(sent, b'{"stream": true}')
        self.assertNotIn(REAL_KEY.encode(), body)
        self.assertEqual(self.proxy.requests, 1)

    def test_other_paths_refused(self):
        response, _ = self.post(path="/user/balance")
        self.assertEqual(response.status, 403)
        self.assertEqual(self.upstream.seen, [])

    def test_wrong_placeholder_refused(self):
        response, _ = self.post(key="sk-guess")
        self.assertEqual(response.status, 401)
        self.assertEqual(self.upstream.seen, [])

    def test_upstream_down(self):
        self.upstream.close()
        response, _ = self.post()
        self.assertEqual(response.status, 502)
        self.assertEqual(self.proxy.upstream_errors, 1)

    def test_empty_key_refused(self):
        with self.assertRaises(ValueError):
            KeyProxy("  ")


if __name__ == "__main__":
    unittest.main()
