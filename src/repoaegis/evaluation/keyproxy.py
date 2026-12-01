"""本机的小密钥代理：沙箱里只有代理地址和占位钥匙，真钥匙只在这个进程里。

和 Actions 上 AWF 的密钥代理同一个做法（docs/安全设计.md、docs/调研/AWF沙箱实测.md：容器里
OPENAI_API_KEY 是占位值，代理换上真钥匙再转发）。agent 程序和它执行的命令都在沙箱里，
它们能读到的环境变量、文件、进程里都没有真钥匙。

- 只听 127.0.0.1，端口由系统分配（传 0）或指定。沙箱和宿主机共用网络，所以沙箱里连得上。
- 只放行 POST /chat/completions（agent 的 model.py 只调这一个接口）。别的路径一律 403：
  钥匙能做的事不止聊天（比如查余额），沙箱里的命令不该借代理去做。
- 进来的请求必须带占位钥匙，换成真钥匙再发给上游；别的请求头只转发少数几个。
- 上游的响应原样转发：状态码、内容类型照抄，正文边收边发（流式输出一块一块到达，不攒）。
  对客户端统一用分块传输编码，上游给的是定长还是分块都一样处理。
- 不记请求和响应的内容，只数请求次数和上游出错次数。
- 真钥匙从哪来由调用方决定（runner 从钥匙文件或环境变量读），这里只接收字符串。
"""

import http.client
import http.server
import threading
import urllib.parse

PLACEHOLDER_KEY = "sk-placeholder-for-key-proxy"
UPSTREAM = "https://api.deepseek.com"
ALLOWED = {("POST", "/chat/completions")}
FORWARD_HEADERS = ("Content-Type", "Accept", "Accept-Encoding", "User-Agent")
UPSTREAM_TIMEOUT = 600  # 秒：DeepSeek 思考模式一次回答可能很久；model.py 自己还有出字间隔的超时
MAX_BODY = 64 * 1024 * 1024
HOP_HEADERS = {"connection", "keep-alive", "transfer-encoding", "content-length", "proxy-authenticate",
               "proxy-authorization", "te", "trailer", "upgrade"}


class KeyProxy:
    """用法：with KeyProxy(真钥匙) as proxy: 沙箱里 OPENAI_BASE_URL=proxy.url、OPENAI_API_KEY=PLACEHOLDER_KEY。"""

    def __init__(self, api_key: str, upstream: str = UPSTREAM, port: int = 0, placeholder: str = PLACEHOLDER_KEY):
        if not api_key.strip():
            raise ValueError("没有模型服务的钥匙")
        url = urllib.parse.urlsplit(upstream)
        if url.scheme not in ("http", "https") or not url.hostname:
            raise ValueError(f"上游地址不对：{upstream!r}")
        self._key = api_key.strip()
        self._upstream = url
        self._placeholder = placeholder
        self.requests = 0
        self.upstream_errors = 0
        self._lock = threading.Lock()
        self._server = http.server.ThreadingHTTPServer(("127.0.0.1", port), self._handler())
        self._server.daemon_threads = True
        self._thread: threading.Thread | None = None

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self._server.server_address[1]}"

    def __enter__(self) -> "KeyProxy":
        self._thread = threading.Thread(target=self._server.serve_forever, name="key-proxy", daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *exc) -> None:
        self._server.shutdown()
        self._server.server_close()

    def _count(self, error: bool = False) -> None:
        with self._lock:
            self.requests += 1
            self.upstream_errors += error

    def _connection(self) -> http.client.HTTPConnection:
        cls = http.client.HTTPSConnection if self._upstream.scheme == "https" else http.client.HTTPConnection
        return cls(self._upstream.hostname, self._upstream.port, timeout=UPSTREAM_TIMEOUT)

    def _handler(self):
        proxy = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"  # 分块传输要 1.1

            def log_message(self, format, *args):  # noqa: A002 - 基类的参数名
                pass  # 不往标准错误打每个请求

            def _refuse(self, status: int, text: str) -> None:
                body = text.encode()
                self.send_response(status)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(body)
                self.close_connection = True

            def do_GET(self):
                self._refuse(403, "only POST /chat/completions is allowed")

            def do_POST(self):
                path = urllib.parse.urlsplit(self.path).path
                if ("POST", path) not in ALLOWED:
                    return self._refuse(403, "only POST /chat/completions is allowed")
                if self.headers.get("Authorization") != f"Bearer {proxy._placeholder}":
                    return self._refuse(401, "missing or wrong placeholder key")
                length = int(self.headers.get("Content-Length") or 0)
                if not 0 < length <= MAX_BODY:
                    return self._refuse(400, "a request body with Content-Length is required")
                body = self.rfile.read(length)
                headers = {name: self.headers[name] for name in FORWARD_HEADERS if self.headers.get(name)}
                headers["Authorization"] = f"Bearer {proxy._key}"
                connection = proxy._connection()
                try:
                    connection.request("POST", proxy._upstream.path.rstrip("/") + path, body=body, headers=headers)
                    response = connection.getresponse()
                except (OSError, http.client.HTTPException) as exc:
                    proxy._count(error=True)
                    return self._refuse(502, f"upstream unreachable: {type(exc).__name__}")
                try:
                    self._relay(response)
                    proxy._count(error=response.status >= 500)
                finally:
                    connection.close()

            def _relay(self, response: http.client.HTTPResponse) -> None:
                self.send_response(response.status, response.reason)
                for name, value in response.getheaders():
                    if name.lower() not in HOP_HEADERS:
                        self.send_header(name, value)
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                try:
                    while True:
                        chunk = response.read1(64 * 1024)
                        if not chunk:
                            break
                        self.wfile.write(b"%x\r\n%s\r\n" % (len(chunk), chunk))
                        self.wfile.flush()
                    self.wfile.write(b"0\r\n\r\n")
                    self.wfile.flush()
                except (OSError, http.client.HTTPException):
                    # 上游或客户端中途断开：客户端会看到流不完整，model.py 按临时错误重试
                    self.close_connection = True

        return Handler
