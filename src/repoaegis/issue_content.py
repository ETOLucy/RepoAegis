"""issue 内容的几样检查：某一刻的版本、是谁改的，正文里有没有图片和附件。只用标准库。

两处在用（2026-12-01 起）：

- 开工前检查（repoaegis.precheck）用 find_media：被打标签的 issue 正文里有图片、视频或上传的文件，就不开工。
  被打标签的 issue 用事件里带的那一版，有打标签的人担保，不再倒推版本、不查修改人。
- 读 issue 服务（repoaegis.issue_service）用 Source、version_at、omit_media：agent 运行中读别的 issue 时，
  按打标签那一刻还原版本，最后写或改的人没有写权限就不给看，图片和附件换成一句说明。这些 issue 没人担保，
  所以比被打标签的 issue 严（规则见 docs/开工前检查.md 第十一节）。

图片只认代码以外的文字（代码块、行内代码里的不算），而且是在清洗过的正文上找（HTML 注释已删）。
"""

import os
import re
import urllib.parse
from dataclasses import dataclass
from datetime import datetime

from repoaegis.github_api import GitHub, expect_ok, is_allowed
from repoaegis.sanitize import apply_to_non_code_regions

# 一次 GraphQL 查询里最多查几个编号
BATCH = 20


def _time(text: str) -> datetime:
    return datetime.fromisoformat(text)


# ---------------------------------------------------------------------------
# 某一刻的版本
#
# 正文的修改记录（userContentEdits）每条存着那一版正文的全文；最早的一条是发出时的原文，
# 时间等于创建时间，不算修改。改标题不在这里，在改标题事件（RenamedTitleEvent）里，带改前和改后的标题。
# 2026-10-28 在 astral-sh/uv 的 issue 上实测过这两点。
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Change:
    """一次修改：谁、什么时候。login 为空表示账号已注销。"""

    login: str
    at: str


@dataclass(frozen=True)
class Issue:
    """查到的一个 issue，带全部修改记录。"""

    number: int
    state: str
    title: str
    body: str
    author: str
    created_at: str
    edits: tuple[tuple[str, str, str | None], ...] = ()  # (修改时间, 修改人, 这一版正文)；正文被删掉时为 None
    renames: tuple[tuple[str, str, str, str], ...] = ()  # (时间, 修改人, 改前标题, 改后标题)


@dataclass(frozen=True)
class Version:
    """一个 issue 在某一刻的样子。"""

    title: str
    body: str | None  # None：这一版的正文从修改记录里删掉了，读不到
    title_change: Change | None  # 这一刻之前最后一次改标题；没改过为 None
    body_change: Change | None


def version_at(issue: Issue, moment: str) -> Version | None:
    """issue 在 moment 那一刻的版本；那时还没发出来就返回 None。

    时间只精确到秒，和 moment 同一秒的修改算在之前：分不清先后时按"改过"处理，最多多拦一次。
    """
    t = _time(moment)
    if _time(issue.created_at) > t:
        return None

    edits = sorted(issue.edits, key=lambda edit: _time(edit[0]))
    before = [edit for edit in edits if _time(edit[0]) <= t]
    if not edits:
        body, body_change = issue.body, None
    elif not before:
        # 有修改记录，却连发出时的原文都在 moment 之后：记录不完整，这一版读不到
        body, body_change = None, None
    else:
        at, login, text = before[-1]
        original = len(before) == 1 and _time(at) == _time(issue.created_at)
        body, body_change = text, None if original else Change(login, at)

    renames = sorted(issue.renames, key=lambda rename: _time(rename[0]))
    done = [rename for rename in renames if _time(rename[0]) <= t]
    if done:
        at, login, _, current = done[-1]
        title, title_change = current, Change(login, at)
    elif renames:
        title, title_change = renames[0][2], None
    else:
        title, title_change = issue.title, None
    return Version(title, body, title_change, body_change)


# ---------------------------------------------------------------------------
# 图片和附件
#
# 识别规则沿用 2026-10-24 统计图片频率时的那套（docs/调研/issue附件与图片频率.md 第二节），
# 在 348 条样本上没有漏检。不读渲染后的网页：上传的视频在原文里只是一条裸链接，和图片分不清，
# 统一记作"图片或视频"，反正两种都不开工。另加了 ![说明][名字] 这种引用式图片写法。
# ---------------------------------------------------------------------------

_MD_IMAGE = re.compile(r"!\[[^\]]*\]\(\s*<?([^)\s>]+)>?[^)]*\)")
_MD_IMAGE_REF = re.compile(r"!\[[^\]]*\]\[[^\]]*\]")
# 链接定义行 [名字]: 网址。它本身不显示，网址由用到它的 ![说明][名字] 算一次，不再当裸链接算
_LINK_DEFINITION = re.compile(r"^ {0,3}\[[^\]]+\]:[ \t]*\S.*$", re.M)
_HTML_IMG = re.compile(r"<img\b[^>]*>", re.I)
_HTML_VIDEO = re.compile(r"<video\b[^>]*>(?:.*?</video\s*>)?|<source\b[^>]*\bsrc\s*=[^>]*>", re.I | re.S)
_SRC = re.compile(r"\bsrc\s*=\s*[\"']?([^\"'\s>]+)", re.I)
_URL = re.compile(r"https?://[^\s<>\")\]]+")
_UPLOADED_ASSET = re.compile(r"https://github\.com/user-attachments/assets/[0-9a-fA-F-]{20,}")
_OLD_ASSET = re.compile(r"https://github\.com/[\w.-]+/[\w.-]+/assets/\d+/[0-9a-fA-F-]{20,}")
_UPLOADED_FILE = re.compile(r"https://github\.com/(?:user-attachments|[\w.-]+/[\w.-]+)/files/\d+/([^\s)\]\"'<>]+)")
_OLD_IMAGE_HOST = re.compile(r"https://(?:private-)?user-images\.githubusercontent\.com/")

VIDEO_EXT = {".mp4", ".mov", ".webm", ".mkv", ".avi", ".m4v"}
IMAGE_EXT = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".svg", ".avif", ".heic", ".tiff"}
# 徽章、状态图标、头像、各种工具自动插的按钮图，不是人贴的图
_NOISE = re.compile(r"shields\.io|/badge|badge\.|badgen|codecov|vercel\.com|vercel\.sh|avatars\.githubusercontent|"
                    r"deepwiki|coderabbit|gitpod\.io/button|camo\.githubusercontent|github\.com/[^/]+\.png|"
                    r"readthedocs|pkg\.pr\.new|netlify|/actions/workflows/.*\.svg|emoji|stackblitz|"
                    r"cursor\.com/assets/images/open-in|cubic\.dev/buttons|static\.devin\.ai/assets|"
                    r"codesandbox\.io/static/img|^data:|^\\", re.I)

# 读 issue 服务交给 agent 的 issue 里，图片和附件换成这几句（给模型看，用英文）
_PLACEHOLDER = {
    "image": "[image omitted]",
    "video": "[video omitted]",
    "image_or_video": "[image or video omitted]",
    "file": "[attached file omitted: {name}]",
}


@dataclass(frozen=True)
class Media:
    kind: str  # image、video、image_or_video（裸的上传链接）、file（上传的文件）
    text: str  # 原文里的那一段
    name: str = ""  # 上传文件的文件名


def _ext(url: str) -> str:
    return os.path.splitext(urllib.parse.unquote(urllib.parse.urlparse(url).path))[1].lower()


def _classify_url(url: str) -> tuple[str, str]:
    """一条裸链接是不是图片、视频或上传的文件；返回 (种类, 文件名)，都不是时种类为空。"""
    uploaded = _UPLOADED_FILE.match(url)
    if uploaded:
        return "file", urllib.parse.unquote(uploaded.group(1))
    if _UPLOADED_ASSET.match(url) or _OLD_ASSET.match(url):
        return "image_or_video", ""
    ext = _ext(url)
    if _OLD_IMAGE_HOST.match(url):
        return ("video" if ext in VIDEO_EXT else "image"), ""
    if ext in VIDEO_EXT:
        return "video", ""
    if ext in IMAGE_EXT and not _NOISE.search(url) and "github.com" not in urllib.parse.urlparse(url).netloc:
        return "image", ""
    return "", ""


def _scan(text: str) -> list[tuple[int, int, Media]]:
    """在一段普通文字（不含代码）里找图片和附件，返回 [(起点, 终点, 找到的), ...]，按位置排好、互不重叠。"""
    found = []
    taken = []  # 已经认过的段落，包括被当作徽章跳过的，免得里面的链接再被当成裸链接

    def free(start, end):
        return all(end <= s or e <= start for s, e in taken)

    taken.extend(match.span() for match in _LINK_DEFINITION.finditer(text))
    for pattern in (_HTML_VIDEO, _HTML_IMG, _MD_IMAGE, _MD_IMAGE_REF):
        for match in pattern.finditer(text):
            if not free(*match.span()):
                continue
            taken.append(match.span())
            if pattern is _HTML_VIDEO:
                kind = "video"
            elif pattern is _MD_IMAGE_REF:
                kind = "image"
            else:
                src = match.group(1) if pattern is _MD_IMAGE else (_SRC.search(match.group(0)) or [None, ""])[1]
                if src and _NOISE.search(src):
                    continue
                kind = "video" if _ext(src) in VIDEO_EXT else "image"
            found.append((match.start(), match.end(), Media(kind, match.group(0))))

    for match in _URL.finditer(text):
        url = match.group(0).rstrip(".,;:")
        start, end = match.start(), match.start() + len(url)
        if not free(start, end):
            continue
        kind, name = _classify_url(url)
        if kind:
            found.append((start, end, Media(kind, url, name)))
    return sorted(found, key=lambda item: item[0])


def find_media(body: str) -> list[Media]:
    """正文里代码以外的图片、视频和上传的文件。"""
    found = []

    def collect(segment):
        found.extend(media for _, _, media in _scan(segment))
        return segment

    apply_to_non_code_regions(body, collect)
    return found


def omit_media(body: str) -> str:
    """把代码以外的图片、视频和上传的文件换成一句说明。"""
    def replace(segment):
        parts, position = [], 0
        for start, end, media in _scan(segment):
            parts.append(segment[position:start])
            parts.append(_PLACEHOLDER[media.kind].format(name=media.name))
            position = end
        parts.append(segment[position:])
        return "".join(parts)

    return apply_to_non_code_regions(body, replace)


# ---------------------------------------------------------------------------
# 向 GitHub 查
# ---------------------------------------------------------------------------

_EDITS = "pageInfo { hasNextPage endCursor } nodes { editedAt editor { login } diff }"
_RENAMES = ("pageInfo { hasNextPage endCursor } "
            "nodes { ... on RenamedTitleEvent { createdAt actor { login } previousTitle currentTitle } }")
_ISSUE_FIELDS = (f"number state title body createdAt author {{ login }} "
                 f"userContentEdits(first: 100) {{ {_EDITS} }} "
                 f"timelineItems(itemTypes: [RENAMED_TITLE_EVENT], first: 100) {{ {_RENAMES} }}")
_MORE_EDITS = (f"query($owner: String!, $name: String!, $number: Int!, $after: String!) "
               f"{{ repository(owner: $owner, name: $name) {{ issue(number: $number) "
               f"{{ userContentEdits(first: 100, after: $after) {{ {_EDITS} }} }} }} }}")
_MORE_RENAMES = (f"query($owner: String!, $name: String!, $number: Int!, $after: String!) "
                 f"{{ repository(owner: $owner, name: $name) {{ issue(number: $number) "
                 f"{{ timelineItems(itemTypes: [RENAMED_TITLE_EVENT], first: 100, after: $after) {{ {_RENAMES} }} }} }} }}")


def _login(account: dict | None) -> str:
    return (account or {}).get("login", "")


class Source:
    """读 issue 服务要向 GitHub 查的几件事，每件事一个方法。"""

    def __init__(self, github: GitHub, repo: str):
        self.repo = repo
        self._github = github
        self._owner, self._name = repo.split("/", 1)
        self._allowed = {}

    def issues(self, numbers: list[int]) -> dict[int, Issue | str | None]:
        """按编号查本仓库：issue 返回带全部修改记录的 Issue，PR 返回 "PullRequest"，查不到返回 None。"""
        return self._batch(numbers, f"__typename ... on Issue {{ {_ISSUE_FIELDS} }}")

    def is_allowed(self, login: str) -> bool:
        """有没有 Write 以上的权限；已注销的账号算没有。同一个人只查一次。"""
        if not login:
            return False
        if login not in self._allowed:
            self._allowed[login] = is_allowed(self._github, self.repo, login)[0]
        return self._allowed[login]

    def _batch(self, numbers: list[int], fields: str) -> dict[int, Issue | str | None]:
        found = {}
        numbers = list(dict.fromkeys(numbers))
        for i in range(0, len(numbers), BATCH):
            chunk = numbers[i:i + BATCH]
            parts = " ".join(f"n{number}: issueOrPullRequest(number: {number}) {{ {fields} }}" for number in chunk)
            data = self._query(f"query($owner: String!, $name: String!) "
                               f"{{ repository(owner: $owner, name: $name) {{ {parts} }} }}")
            for number in chunk:
                node = data["repository"].get(f"n{number}")
                if node is None:
                    found[number] = None
                elif node["__typename"] == "Issue":
                    found[number] = self._complete(node) if "userContentEdits" in node else Issue(number, "", "", "", "", "")
                else:
                    found[number] = node["__typename"]
        return found

    def _complete(self, node: dict) -> Issue:
        """修改记录超过一页时接着往后翻，拿全。"""
        number = node["number"]
        edits, page = list(node["userContentEdits"]["nodes"]), node["userContentEdits"]["pageInfo"]
        while page["hasNextPage"]:
            more = self._query(_MORE_EDITS, number=number, after=page["endCursor"])["repository"]["issue"]["userContentEdits"]
            edits, page = edits + more["nodes"], more["pageInfo"]
        renames, page = list(node["timelineItems"]["nodes"]), node["timelineItems"]["pageInfo"]
        while page["hasNextPage"]:
            more = self._query(_MORE_RENAMES, number=number, after=page["endCursor"])["repository"]["issue"]["timelineItems"]
            renames, page = renames + more["nodes"], more["pageInfo"]
        return Issue(
            number=number, state=node["state"].lower(), title=node["title"], body=node["body"] or "",
            author=_login(node["author"]), created_at=node["createdAt"],
            edits=tuple((edit["editedAt"], _login(edit["editor"]), edit["diff"]) for edit in edits),
            renames=tuple((item["createdAt"], _login(item["actor"]), item["previousTitle"], item["currentTitle"])
                          for item in renames if item),
        )

    def _query(self, query: str, **variables) -> dict:
        response = self._github.graphql(query, {"owner": self._owner, "name": self._name, **variables})
        expect_ok(response, "GraphQL 查询")
        # 编号不存在（或是讨论区帖子）时，那一项为 null，另报一条 NOT_FOUND，不算出错
        errors = [error for error in response.data.get("errors") or [] if error.get("type") != "NOT_FOUND"]
        if errors or not response.data.get("data"):
            raise RuntimeError(f"GraphQL 查询出错：{errors or response.data}")
        return response.data["data"]
