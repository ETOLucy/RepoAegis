"""GitHub 接口客户端，开工前检查、内容检查和读 issue 服务共用。只用标准库。"""

import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass

# 接口返回的基础权限里，Maintain 记作 write，Triage 记作 read
ALLOWED_PERMISSIONS = {"admin", "write"}


@dataclass(frozen=True)
class Response:
    status: int
    data: object = None
    next_url: str | None = None


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    # issue 被转移时接口返回 301，不跟过去，交给调用方判断
    def redirect_request(self, *args, **kwargs):
        return None


class GitHub:
    """GitHub 接口客户端。服务器出错或网络出错时重试，其他状态码原样返回。"""

    def __init__(self, token: str, api_url: str = "https://api.github.com", retries: int = 3,
                 graphql_url: str | None = None):
        self._token = token
        self._api_url = api_url.rstrip("/")
        # 工作流里有 GITHUB_GRAPHQL_URL；自建的 GitHub 服务器上它不是 api_url + /graphql
        self._graphql_url = graphql_url or self._api_url + "/graphql"
        self._retries = retries
        self._opener = urllib.request.build_opener(_NoRedirect)

    def get(self, path_or_url: str) -> Response:
        return self._request("GET", path_or_url)

    def post(self, path: str, payload: dict | None = None) -> Response:
        return self._request("POST", path, payload)

    def patch(self, path: str, payload: dict) -> Response:
        # 收尾和定时对账改开工说明那条评论时用
        return self._request("PATCH", path, payload)

    def delete(self, path: str) -> Response:
        return self._request("DELETE", path)

    def graphql(self, query: str, variables: dict | None = None) -> Response:
        """调 GraphQL 接口（只用来查询）。查询本身出错时 HTTP 状态仍是 200，错误在返回内容的 errors 里。"""
        return self._request("POST", self._graphql_url, {"query": query, "variables": variables or {}})

    def _request(self, method: str, path_or_url: str, payload: dict | None = None) -> Response:
        url = path_or_url if path_or_url.startswith("http") else self._api_url + path_or_url
        headers = {
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {self._token}",
            "User-Agent": "RepoAegis",
        }
        data = None
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(url, data=data, method=method, headers=headers)
        for attempt in range(1, self._retries + 1):
            try:
                with self._opener.open(request, timeout=30) as resp:
                    body = resp.read()
                    return Response(resp.status, json.loads(body) if body else None,
                                    _next_link(resp.headers.get("Link")))
            except urllib.error.HTTPError as error:
                error.close()
                if error.code < 500:
                    return Response(error.code)
                if attempt == self._retries:
                    raise
            except urllib.error.URLError:
                if attempt == self._retries:
                    raise
            time.sleep(2 ** attempt)
        raise AssertionError("unreachable")


def _next_link(header: str | None) -> str | None:
    # 分页信息在 Link 头里，形如 <https://...&page=2>; rel="next", <...>; rel="last"
    for part in (header or "").split(","):
        match = re.search(r'<([^>]+)>;\s*rel="next"', part)
        if match:
            return match.group(1)
    return None


def expect_ok(response: Response, what: str, ok: tuple[int, ...] = (200,)) -> None:
    if response.status not in ok:
        raise RuntimeError(f"{what}失败：HTTP {response.status}")


def is_allowed(github: GitHub, repo: str, login: str) -> tuple[bool, str]:
    """这个人在仓库里有没有 Write 以上的权限；返回 (是否允许, 角色名)。不是协作者算没有，其他错误抛出。"""
    response = github.get(f"/repos/{repo}/collaborators/{urllib.parse.quote(login, safe='')}/permission")
    if response.status == 404:
        return False, "不是协作者"
    expect_ok(response, "读取协作者权限")
    return response.data["permission"] in ALLOWED_PERMISSIONS, response.data["role_name"]
