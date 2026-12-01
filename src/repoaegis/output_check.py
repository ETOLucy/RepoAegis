"""产出检查：agent 作业结束后、发布之前，检查补丁和汇报，不合格就不发布。

在工作流的 check 作业里用 `python -m repoaegis.output_check` 运行，只用标准库。这个作业不拿任何密钥，
令牌只有 contents: read（取目标仓库的开工提交），不运行仓库里的任何代码：只用 git 读文件、把补丁应用到一份临时暂存区。

规则 2026-11-03 定，写在 docs/安全设计.md"发布前检查产出"，依据见 docs/调研/产出检查规则.md 第五节。
每条规则的结果是"拦下"（不开 PR）或"标出"（照开草稿 PR，在描述顶部列出）：

  1. 受保护文件，拦下：仓库根目录下所有以点开头的目录里的文件（.github/、.repoaegis/、.husky/ 等；
     .repoaegis/ 里的记忆文件只能由程序按 memory.proposed.json 写，用户 2026-12-01 同意），
     任意深度的 AGENTS.md、CLAUDE.md、GEMINI.md、CODEOWNERS。
  2. 依赖清单和锁文件，标出。
  3. 补丁大小，拦下：超过 100 个文件或 4096 KB。
  4. 符号链接、子模块，拦下；可执行位、二进制文件，标出。
  5. 像密钥的字符串（补丁新增的行、汇报全文），拦下；不复述命中的原文。
  6. 新增被开工提交里的 .gitignore 忽略的文件，拦下。
  7. 汇报文字清洗：不拦不标，改写后再填进 PR 描述（clean_text）。

改了哪些文件看两处，取并集：补丁里每个 `diff --git` 开头行写的路径（解析不了就整个拦下），以及把补丁真的应用到
开工提交上以后 git 算出的实际改动（照 gh-aw 的"应用后按实际改动重查"）。应用不上也拦下：发布时一样应用不上。

agent 交上来的东西一律不信：输出目录在 AWF 容器里，agent 的命令能改里面任何文件（包括 review.json、
memory.proposed.json）。所以 issue 编号取自工作流（ISSUE_NUMBER），开工提交取自本作业自己的检出，
审查结论、开工前判断、记忆建议都在这里校验、清洗以后才拼进 PR 描述；发布作业只读本作业交出的东西。

一次检查走的路：

  第 1 步  读 agent 的产出：轨迹里的结局、补丁、汇报。                 read_outputs
  第 2 步  结局不是"交卷"就不用查补丁，记下结局。                     run_check
  第 3 步  查补丁（规则 1–6）和汇报里的密钥（规则 5）。                check_patch、check_report
  第 4 步  查记忆建议：格式、文字、密钥，不合格就丢掉这部分，不影响 PR。   check_memory
  第 5 步  清洗汇报、审查结论、开工前判断，拼 PR 标题和描述（规则 7）。   pr_body
  第 6 步  写 check.json，连同补丁、记忆文件放进交给发布作业的目录。     main

另外 submit_hints 给 agent 交卷时用：同一套规则先查一遍，有问题就提醒它趁早改（agent.py 2026-12-01 接上）。
"""

import hashlib
import json
import os
import re
import subprocess
import tempfile
import unicodedata
import urllib.parse
from dataclasses import asdict, dataclass

from repoaegis.memory import MAX_FILE_BYTES as MAX_MEMORY_BYTES
from repoaegis.memory import MEMORY_PATH, MemoryFormatError, parse_memory_file, text_problems
from repoaegis.sanitize import apply_to_non_code_regions, filter_invisible_characters, remove_xml_comments
from repoaegis.tools.submit import MAX_TITLE_CHARS, PATCH_FILE, REPORT_FILE
from repoaegis.tools.submit import _report_problems as report_problems  # 和交卷时用同一套字段校验

CHECK_FILE = "check.json"
CHECKED_MEMORY_FILE = "memory.json"  # 交给发布作业的、校验过的记忆文件
TRAJECTORY_FILE = "trajectory.jsonl"
REVIEW_FILE = "review.json"
PROPOSED_MEMORY_FILE = "memory.proposed.json"

BLOCK, FLAG = "block", "flag"

# 规则 3：两个数照 gh-aw 默认值
MAX_FILES = 100
MAX_PATCH_BYTES = 4096 * 1024

# 规则 1：受保护文件（按文件名、任意深度）；顶层点目录在 protected() 里按路径判断
PROTECTED_NAMES = frozenset({"AGENTS.md", "CLAUDE.md", "GEMINI.md", "CODEOWNERS"})
# 规则 2：依赖清单和锁文件，按文件名、任意深度。照调研第三节列出的 gh-aw 名单，另加 Rust 的两个；
# gh-aw 的原名单没有逐项对照（待核对）。只是标出，多列几个代价很小
DEPENDENCY_NAMES = frozenset({
    "package.json", "package-lock.json", "npm-shrinkwrap.json", "yarn.lock", "pnpm-lock.yaml", "pnpm-workspace.yaml",
    "bun.lock", "bun.lockb", "deno.json", "deno.jsonc", "deno.lock",
    "global.json", "NuGet.Config", "nuget.config", "Directory.Packages.props", "packages.lock.json",
    "go.mod", "go.sum", "go.work", "go.work.sum",
    "pom.xml", "build.gradle", "build.gradle.kts", "settings.gradle", "settings.gradle.kts", "gradle.lockfile",
    "requirements.txt", "Pipfile", "Pipfile.lock", "pyproject.toml", "setup.py", "setup.cfg", "uv.lock",
    "poetry.lock", "pdm.lock",
    "Gemfile", "Gemfile.lock", "gems.rb", "gems.locked",
    "mix.exs", "mix.lock", "stack.yaml", "stack.yaml.lock", "cabal.project", "cabal.project.freeze",
    "Cargo.toml", "Cargo.lock",
})
DEPENDENCY_PATTERNS = (re.compile(r"requirements.*\.(?:txt|in)"), re.compile(r".*\.cabal"))

# 规则 5：带固定前缀的密钥格式，自写正则。覆盖调研里 gh-aw 那约 15 条、claude-code-action 多出的几条和私钥文件头；
# 是按调研的描述写的，没有和 gh-aw 的原正则逐条对照（待核对）。名字只用来写原因，不复述命中的原文
SECRET_PATTERNS = (
    ("GitHub token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{36,}")),
    ("GitHub token", re.compile(r"\bghs_[A-Za-z0-9._-]{36,}")),  # 2026 年起的新格式带点
    ("GitHub token", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{22,}")),
    ("Anthropic API key", re.compile(r"\bsk-ant-[A-Za-z0-9_-]{20,}")),
    ("OpenAI-style API key", re.compile(r"\bsk-[A-Za-z0-9_-]{20,}")),  # OpenAI、DeepSeek、Langfuse 都是 sk- 开头
    ("AWS access key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("Google API key", re.compile(r"\bAIza[0-9A-Za-z_-]{35}")),
    ("Google OAuth secret", re.compile(r"\bGOCSPX-[A-Za-z0-9_-]{28}")),
    ("Azure client secret", re.compile(r"\b[A-Za-z0-9_~.-]{3}\dQ~[A-Za-z0-9_~.-]{31,34}")),
    ("Linear API key", re.compile(r"\blin_api_[A-Za-z0-9]{40}")),
    ("Grafana token", re.compile(r"\bglc_[A-Za-z0-9+/]{32,}")),
    ("Grafana token", re.compile(r"\bglsa_[A-Za-z0-9]{32}_[A-Fa-f0-9]{8}")),
    ("Slack token", re.compile(r"\bxox[abposr]-[A-Za-z0-9-]{10,}")),
    ("Slack webhook", re.compile(r"hooks\.slack\.com/services/[A-Za-z0-9/]{20,}")),
    ("JWT", re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}")),
    ("private key", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")),
)

# 规则 7：这些域名（本身和子域名）的 https 链接保留可点击，其余改成代码样式。
# 调研写"照 gh-aw 的默认名单"，名单原文没抄下来，这里只放 GitHub 自己的两个（待核对）
GITHUB_HOSTS = ("github.com", "githubusercontent.com")
MAX_BODY_CHARS = 60_000  # GitHub 的 PR 描述上限是 65536 字符，留出余量
MAX_FINDING_CHARS = 500  # PR 描述里每条审查意见的每个字段最多这么长
MAX_SUMMARY_CHARS = 500  # 没有改动时，收尾留言里引用 agent 说明的最多字数


@dataclass(frozen=True)
class Finding:
    level: str  # block（拦下）或 flag（标出）
    rule: str  # protected、dependency、size、symlink、submodule、executable、binary、secret、ignored、patch、report、review
    message: str  # 英文一句，交卷时提醒 agent，拦下时写进 issue 留言，标出时写进 PR 描述；路径都经 code() 处理


def code(text: str, limit: int = 200) -> str:
    """把 agent 给的一段文字（路径、链接）放进行内代码：渲染时不解析 HTML、@提及和链接。"""
    text = " ".join(str(text).replace("`", "'").split())
    if len(text) > limit:
        text = text[:limit] + "..."
    return f"`{text}`" if text else "``"


# ---------------------------------------------------------------------------
# 第 3 步：查补丁
# ---------------------------------------------------------------------------

def protected(path: str) -> bool:
    """规则 1：顶层点目录里的文件、任意深度的 agent 指令文件和 CODEOWNERS。文件名区分大小写。"""
    parts = path.split("/")
    return (len(parts) > 1 and parts[0].startswith(".")) or parts[-1] in PROTECTED_NAMES


def dependency(path: str) -> bool:
    name = path.rsplit("/", 1)[-1]
    return name in DEPENDENCY_NAMES or any(pattern.fullmatch(name) for pattern in DEPENDENCY_PATTERNS)


_C_ESCAPES = {"a": 7, "b": 8, "t": 9, "n": 10, "v": 11, "f": 12, "r": 13, '"': 34, "\\": 92}


def _unquote(text: str) -> tuple[str, str] | None:
    """git 给特殊路径加的引号："a/\\t\\303\\251"。返回 (路径, 引号后面剩下的)，写法不对返回 None。"""
    if not text.startswith('"'):
        return None
    out, i = bytearray(), 1
    while i < len(text):
        ch = text[i]
        if ch == '"':
            return out.decode("utf-8", "surrogateescape"), text[i + 1:]
        if ch == "\\":
            nxt = text[i + 1:i + 2]
            if nxt in _C_ESCAPES:
                out.append(_C_ESCAPES[nxt])
                i += 2
            elif re.fullmatch(r"[0-7]{3}", text[i + 1:i + 4]):
                out.append(int(text[i + 1:i + 4], 8))
                i += 4
            else:
                return None
        else:
            out += ch.encode("utf-8", "surrogateescape")
            i += 1
    return None


def parse_header(line: str) -> tuple[str, str] | None:
    """`diff --git a/旧路径 b/新路径` → (旧路径, 新路径)；解析不了返回 None（整个补丁拦下）。

    路径里可以有空格，所以不带引号时有歧义：先按"新旧同名"拆，再找唯一的 " b/"。
    """
    rest = line[len("diff --git "):]
    if rest.startswith('"'):
        first = _unquote(rest)
        if not first or not first[1].startswith(" "):
            return None
        old, tail = first[0], first[1][1:]
        if tail.startswith('"'):
            second = _unquote(tail)
            if not second or second[1]:
                return None
            new = second[0]
        else:
            new = tail
    elif ' "b/' in rest:
        old, tail = rest.split(' "b/', 1)
        second = _unquote('"b/' + tail)
        if not second or second[1]:
            return None
        new = second[0]
    else:
        # 新旧同名时 rest 正好是 "a/" + P + " b/" + P
        length = len(rest) - 5
        same = rest[2:2 + length // 2] if length > 0 and length % 2 == 0 else None
        if same is not None and rest == f"a/{same} b/{same}":
            old, new = "a/" + same, "b/" + same
        elif rest.count(" b/") == 1:
            old, tail = rest.split(" b/")
            new = "b/" + tail
        else:
            return None
    if not old.startswith("a/") or not new.startswith("b/") or len(old) < 3 or len(new) < 3:
        return None
    return old[2:], new[2:]


@dataclass(frozen=True)
class Change:
    """补丁应用到开工提交上以后，git 算出的一处实际改动（不认改名：改名记成删旧的、加新的）。"""
    path: str
    status: str  # A 新增、M 修改、D 删除、T 类型变了
    old_mode: str
    new_mode: str
    binary: bool


def _git(repo: str, *args: str, index: str | None = None, data: bytes | None = None,
         ok: tuple[int, ...] = (0,)) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    if index is not None:
        env["GIT_INDEX_FILE"] = index
    # 关掉 fsmonitor、外部 diff 程序和 textconv：仓库配置里的这些都会执行外部命令
    result = subprocess.run(["git", "-c", "core.fsmonitor=false", "-c", "core.quotePath=false",
                             "-c", "core.hooksPath=/dev/null", *args],
                            cwd=repo, env=env, input=data, capture_output=True)
    if result.returncode not in ok:
        raise RuntimeError(f"git {args[0]} 失败（退出码 {result.returncode}）："
                           f"{result.stderr.decode('utf-8', 'replace').strip()}")
    return result


def applied_changes(repo: str, base: str, patch: bytes) -> list[Change] | None:
    """把补丁应用到开工提交的一份临时暂存区上（不碰工作区），返回实际改动；应用不上返回 None。"""
    with tempfile.TemporaryDirectory() as tmp:
        index = os.path.join(tmp, "index")
        patch_path = os.path.join(tmp, PATCH_FILE)
        with open(patch_path, "wb") as out:
            out.write(patch)
        _git(repo, "read-tree", base, index=index)
        if _git(repo, "apply", "--cached", "--whitespace=nowarn", patch_path, index=index, ok=(0, 1, 128)).returncode:
            return None
        diff = ("diff", "--cached", "--no-renames", "--no-ext-diff", "--no-textconv", "-z")
        raw = _git(repo, *diff, "--raw", base, index=index).stdout.decode("utf-8", "surrogateescape")
        numstat = _git(repo, *diff, "--numstat", base, index=index).stdout.decode("utf-8", "surrogateescape")
    binary = set()
    for item in numstat.split("\0"):
        added, _, rest = item.partition("\t")
        deleted, _, path = rest.partition("\t")
        if added == "-" and deleted == "-":
            binary.add(path)
    fields = raw.split("\0")
    changes = []
    # --raw -z 的格式：":旧模式 新模式 旧哈希 新哈希 状态" \0 路径 \0
    for meta, path in zip(fields[0::2], fields[1::2]):
        if not meta.startswith(":"):
            continue
        old_mode, new_mode, _, _, status = meta[1:].split(" ")
        changes.append(Change(path, status[0], old_mode, new_mode, path in binary))
    return changes


def added_lines(patch: bytes):
    """补丁新增的行：逐个给出 (文件路径, 这一行)。二进制补丁的编码数据不看（二进制文件另外标出）。

    按每段 `@@ -旧起点,旧行数 +新起点,新行数 @@` 记的行数数着走，数完才回到文件头，
    所以内容恰好以 "++ " 开头的新增行不会被当成 `+++ b/路径`。
    """
    path, old_left, new_left = "", 0, 0
    for raw in patch.split(b"\n"):
        line = raw.decode("utf-8", "replace")
        if old_left > 0 or new_left > 0:
            if line.startswith("+"):
                new_left -= 1
                yield path, line[1:]
            elif line.startswith("-"):
                old_left -= 1
            elif line.startswith(" ") or line == "":
                old_left, new_left = old_left - 1, new_left - 1
            continue
        hunk = re.match(r"@@ -\d+(?:,(\d+))? \+\d+(?:,(\d+))? @@", line)
        if hunk:
            old_left = int(hunk.group(1)) if hunk.group(1) is not None else 1
            new_left = int(hunk.group(2)) if hunk.group(2) is not None else 1
        elif line.startswith("+++ "):
            target = line[4:]
            quoted = _unquote(target)
            target = quoted[0] if quoted else target
            path = target[2:] if target.startswith("b/") else target


def secret_kind(text: str) -> str | None:
    for name, pattern in SECRET_PATTERNS:
        if pattern.search(text):
            return name
    return None


def ignored_paths(repo: str, paths: list[str]) -> set[str]:
    """规则 6：在开工提交的检出里，哪些路径会被 .gitignore 忽略（文件不用真的存在）。"""
    if not paths:
        return set()
    data = "\0".join(paths).encode("utf-8", "surrogateescape") + b"\0"
    result = _git(repo, "check-ignore", "--no-index", "-z", "--stdin", data=data, ok=(0, 1))
    return {item for item in result.stdout.decode("utf-8", "surrogateescape").split("\0") if item}


def check_patch(patch: bytes, repo: str, base: str) -> list[Finding]:
    """规则 1–6 里看补丁的部分。repo 是开工提交的检出（工作区里的 .gitignore 要是开工时的样子）。"""
    findings: list[Finding] = []
    header_paths, file_count = set(), 0
    for raw in patch.split(b"\n"):
        if not raw.startswith(b"diff --git "):
            continue
        parsed = parse_header(raw.decode("utf-8", "surrogateescape"))
        if parsed is None:
            findings.append(Finding(BLOCK, "patch", "a `diff --git` line in the patch could not be parsed"))
            file_count += 1  # 解析不了的开头行各算一个，宁多不少
            continue
        if parsed[1] not in header_paths:
            file_count += 1
        header_paths.update(parsed)

    if file_count > MAX_FILES:
        findings.append(Finding(BLOCK, "size", f"the patch changes {file_count} files; the limit is {MAX_FILES}"))
    if len(patch) > MAX_PATCH_BYTES:
        findings.append(Finding(BLOCK, "size", f"the patch is {len(patch) // 1024} KB; "
                                               f"the limit is {MAX_PATCH_BYTES // 1024} KB"))

    changes = applied_changes(repo, base, patch)
    if changes is None:
        findings.append(Finding(BLOCK, "patch", "the patch does not apply to the original commit"))
        changes = []
    paths = sorted(header_paths | {change.path for change in changes})
    for path in paths:
        if protected(path):
            findings.append(Finding(BLOCK, "protected", f"{code(path)} is a protected file (files in top-level "
                                    f"dot directories such as `.github/` and `.repoaegis/`, AGENTS.md, CLAUDE.md, "
                                    f"GEMINI.md, CODEOWNERS)"))
        elif dependency(path):
            findings.append(Finding(FLAG, "dependency", f"{code(path)} is a dependency manifest or lock file"))

    for change in changes:
        if change.new_mode == "120000":
            findings.append(Finding(BLOCK, "symlink", f"{code(change.path)} is a symbolic link"))
        elif change.new_mode == "160000":
            findings.append(Finding(BLOCK, "submodule", f"{code(change.path)} is a submodule"))
        else:
            if change.new_mode == "100755" and change.old_mode != "100755":
                findings.append(Finding(FLAG, "executable", f"{code(change.path)} is made executable"))
            if change.binary and change.status != "D":
                findings.append(Finding(FLAG, "binary", f"{code(change.path)} is a binary file"))

    seen = set()
    for path, line in added_lines(patch):
        kind = secret_kind(line)
        if kind and (path, kind) not in seen:
            seen.add((path, kind))
            findings.append(Finding(BLOCK, "secret", f"an added line in {code(path)} looks like a {kind}"))

    added = [change.path for change in changes if change.status == "A"]
    for path in sorted(ignored_paths(repo, added)):
        findings.append(Finding(BLOCK, "ignored", f"{code(path)} is a new file that the repository's "
                                                  f".gitignore ignores"))
    return findings


def check_report(report: dict) -> list[Finding]:
    """规则 5 里看汇报的部分：每个字段全文找像密钥的字符串。"""
    findings = []
    for name, value in report.items():
        kind = secret_kind(value) if isinstance(value, str) else None
        if kind:
            findings.append(Finding(BLOCK, "secret", f"the report field `{name}` looks like it contains a {kind}"))
    return findings


def submit_hints(workdir: str, base_commit: str):
    """给 submit 第一次调用时用的检查：返回 check(patch, report) -> 英文提醒列表，接口和 Submit 的 check 参数一致。

    在 agent 的容器里跑：规则 6 用的是工作区里现在的 .gitignore（agent 可能改过），只是提醒，以检查作业为准。
    """
    def check(patch: bytes, report: dict) -> list[str]:
        findings = check_report(report) + (check_patch(patch, workdir, base_commit) if patch else [])
        notes = {BLOCK: "blocks publishing", FLAG: "will be pointed out to reviewers"}
        return [f"{finding.message} ({notes[finding.level]})" for finding in findings]
    return check


# ---------------------------------------------------------------------------
# 第 4 步：查记忆建议
# ---------------------------------------------------------------------------

def check_memory(data: bytes) -> str | None:
    """memory.proposed.json 能不能写进 PR；能返回 None，不能返回原因（中文，写进日志和 check.json）。

    agent 能改输出目录里的这个文件，所以照开工时读记忆的规则重查一遍：格式、条数和大小、每条的文字、密钥。
    文件出处这里不核对（要应用补丁后的工作区），由审 PR 的人看。
    """
    if len(data) > MAX_MEMORY_BYTES:
        return f"有 {len(data)} 字节，超过上限 {MAX_MEMORY_BYTES}"
    try:
        entries = parse_memory_file(data.decode("utf-8"))
    except UnicodeDecodeError:
        return "不是 UTF-8 文本"
    except MemoryFormatError as exc:
        return f"格式不对：{exc}"
    for entry in entries:
        citation = entry["citation"]
        problems = text_problems({"subject": entry["subject"], "fact": entry["fact"], "reason": entry["reason"],
                                  "citation.quote": citation.get("quote"), "citation.command": citation.get("command")})
        if problems:
            return f"「{entry['subject']}」{'；'.join(problems)}"
    kind = secret_kind(data.decode("utf-8"))
    if kind:
        return f"含像 {kind} 的字符串"
    return None


# ---------------------------------------------------------------------------
# 第 5 步：清洗文字，拼 PR 描述（规则 7）
# ---------------------------------------------------------------------------

_IMAGE = re.compile(r"!\[[^\]\n]*\]\s*(?:\([^)\n]*\)|\[[^\]\n]*\])")
_LINK = re.compile(r"\[([^\]\n]*)\]\(\s*<?([^)\s>]+)>?(?:\s+[^)\n]*)?\)")
# 只认 ASCII：2026-12-01 实跑（#14）里链接后面紧跟中文，整句被当成链接包进代码样式，反引号错位。
# 忽略大小写只用在协议名上：整体加 IGNORECASE 时，排除非 ASCII 的范围会按大小写折叠把 i、k、s 也排除掉
# （U+0131、U+212A、U+017F 折叠成它们）
_URL = re.compile(r"(?<![\w`])(?i:(?:https?|ftp)://|www\.)[^\s<>`\"'\]\u0080-\U0010ffff]+")
_MENTION = re.compile(r"(?<![\w`])@([A-Za-z0-9][A-Za-z0-9-]*(?:/[A-Za-z0-9._-]+)?)")
_CLOSING = re.compile(r"\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)\b:?[ \t]*"
                      r"(?:(?:[\w.-]+/[\w.-]+)?#\d+|https://(?:www\.)?github\.com/[^\s/]+/[^\s/]+/(?:issues|pull)/\d+)",
                      re.IGNORECASE)
_FENCE_LINE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")


def github_link(url: str) -> bool:
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError:
        return False
    host = (parts.hostname or "").lower()
    return (parts.scheme == "https" and not parts.username and not parts.password
            and any(host == name or host.endswith("." + name) for name in GITHUB_HOSTS))


def _link(match: re.Match) -> str:
    text, url = match.group(1), match.group(2)
    return match.group(0) if github_link(url) else f"{text} ({code(url)})"


def _url(match: re.Match) -> str:
    url = match.group(0)
    tail = ""
    while url and url[-1] in ".,;:!?)":
        url, tail = url[:-1], url[-1] + tail
    return (url if github_link(url) else code(url)) + tail


def _strip_controls(text: str) -> str:
    text = filter_invisible_characters(text.replace("\r\n", "\n"))
    return "".join(ch for ch in text if ch in "\n\t" or unicodedata.category(ch) != "Cc")


def close_fences(text: str) -> str:
    """补上没闭合的代码围栏：否则后面 RepoAegis 自己写的几节（包括 Closes #N）都会被当成代码。"""
    fence = None
    for line in text.split("\n"):
        match = _FENCE_LINE.match(line)
        if not match:
            continue
        marker = match.group(1)
        if fence is None:
            if marker[0] != "`" or "`" not in match.group(2):
                fence = marker
        elif marker[0] == fence[0] and len(marker) >= len(fence) and not match.group(2).strip():
            fence = None
    return text if fence is None else f"{text}\n{fence}"


def clean_text(text: str) -> str:
    """agent 或模型写的文字填进 PR 描述、issue 留言之前的清洗（规则 7）。代码块和行内代码里的不动。

    删不可见字符、控制字符、HTML 注释；图片整个去掉；不是 GitHub 自己的链接改成代码样式；
    @提及和关闭关键字包进反引号；& < > 转义；补上没闭合的代码围栏。不做全角转半角。
    每一步都只改代码以外的文字，前一步包进反引号的，后一步就不会再碰。
    """
    text = _strip_controls(text)
    steps = (
        remove_xml_comments,
        lambda part: _IMAGE.sub("", part),
        lambda part: _LINK.sub(_link, part),
        lambda part: _URL.sub(_url, part),
        lambda part: _MENTION.sub(r"`@\1`", part),
        lambda part: _CLOSING.sub(lambda m: code(m.group(0)), part),
        lambda part: part.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace("![", "!\\["),
    )
    for step in steps:
        text = apply_to_non_code_regions(text, step)
    return close_fences(text.strip())


def clean_title(title: str) -> str:
    """PR 标题：一行、最多 100 字符。标题里不渲染 HTML，不转义 &<>，只删看不见的、包住 @提及。"""
    text = " ".join(remove_xml_comments(_strip_controls(title)).split())
    text = _MENTION.sub(r"`@\1`", text)
    return text[:MAX_TITLE_CHARS].rstrip() or "RepoAegis fix"


def one_line(text: str, limit: int) -> str:
    """收尾留言里引用 agent 的说明：先截短、并成一行，再清洗（先截再洗，免得截断在一段代码中间）。"""
    text = " ".join(_strip_controls(text).split())
    if len(text) > limit:
        text = text[:limit].rstrip() + "..."
    return clean_text(text).replace("\n", " ")


REVIEW_VERDICTS = {"approve": "approved", "revise": "changes requested"}


def review_section(review, patch: bytes) -> list[str]:
    """审查结论（review.json）→ PR 描述里的几行。形状不对、和补丁对不上的都只写一句说明。"""
    if not isinstance(review, dict):
        return ["No review result was found."]
    if review.get("reviewed") is False:
        return ["The patch was not reviewed."]
    if review.get("patch_sha256") != hashlib.sha256(patch).hexdigest():
        return ["The review result does not match the submitted patch, so it is not shown."]
    verdict, findings, error = review.get("verdict"), review.get("findings"), review.get("error")
    if verdict not in REVIEW_VERDICTS or not isinstance(findings, list):
        return ["The review result is malformed, so it is not shown."]
    if error:
        return ["The automated review failed, so the patch was treated as approved. Please review it yourself."]
    lines = [f"Verdict: **{REVIEW_VERDICTS[verdict]}**"
             + (" (after the agent had already revised the patch once)" if verdict == "revise" else "")]
    for finding in findings[:20]:
        if not isinstance(finding, dict) or not all(isinstance(finding.get(k), str) for k in
                                                    ("file", "problem", "suggestion")):
            continue
        where = code(finding["file"]) if finding["file"] else "Whole patch"
        lines.append(f"- {where}: {one_line(finding['problem'], MAX_FINDING_CHARS)} "
                     f"Suggestion: {one_line(finding['suggestion'], MAX_FINDING_CHARS)}")
    return lines


def review_unresolved(review, patch: bytes) -> bool:
    """审查结果和这份补丁对得上，并且最后结论仍是要求修改。对不上的由 review_section 另写说明。"""
    return (isinstance(review, dict) and review.get("verdict") == "revise" and not review.get("error")
            and review.get("patch_sha256") == hashlib.sha256(patch).hexdigest())


def pr_body(report: dict, triage: dict | None, review, patch: bytes, flagged: list[Finding], memory: bool,
            issue: int, run_url: str) -> str:
    """草稿 PR 的描述。agent 和模型写的每一段都经过 clean_text；Closes #N、运行链接由程序加。"""
    parts = []
    if flagged:
        parts.append("> [!CAUTION]\n> Check these closely before merging:\n"
                     + "\n".join(f"> - {finding.message}" for finding in flagged))
    parts.append(f"## Summary\n\n{clean_text(report['summary'])}")
    parts.append(f"## Testing\n\n{clean_text(report['testing'])}")
    if report["assumptions"].strip():
        parts.append(f"## Decisions the agent made\n\n{clean_text(report['assumptions'])}")
    if report["skipped_requests"].strip():
        parts.append(f"## Requests not carried out\n\n{clean_text(report['skipped_requests'])}")
    assumptions = (triage or {}).get("assumptions")
    if isinstance(assumptions, list) and any(isinstance(item, str) and item.strip() for item in assumptions):
        parts.append("## Assumptions from the check before starting\n\n"
                     + "\n".join(f"- {one_line(item, MAX_FINDING_CHARS)}" for item in assumptions
                                 if isinstance(item, str) and item.strip()))
    parts.append("## Automated review\n\n" + "\n".join(review_section(review, patch)))
    if memory:
        parts.append(f"## Repository memory (please review)\n\nA separate commit in this pull request updates "
                     f"`{MEMORY_PATH}`, the notes that later RepoAegis runs on this repository read before they start. "
                     f"Check each note against the code. If you disagree, drop that commit or edit the file before "
                     f"merging.")
    body = "\n\n".join(parts)
    if len(body) > MAX_BODY_CHARS:
        body = close_fences(body[:MAX_BODY_CHARS]) + "\n\n_(Description shortened.)_"
    footer = (f"---\n\nCloses #{issue}\n\nRun: {run_url}\n\n"
              f"_This pull request was generated by AI (RepoAegis). Review it carefully before merging._")
    return f"{body}\n\n{footer}"


# ---------------------------------------------------------------------------
# 第 1、2 步：读产出、决定结果
# ---------------------------------------------------------------------------

OUTCOME_TEXT = {"timeout": "超时", "limit": "达到上限", "error": "出错", "unfinished": "轨迹中途结束"}


def run_end(trajectory_path: str) -> dict:
    """轨迹最后一行 run_end；没有轨迹、没写到结尾都算 unfinished。"""
    end = {"outcome": "unfinished", "reason": "没有轨迹文件"}
    if not os.path.isfile(trajectory_path):
        return end
    end["reason"] = "轨迹里没有 run_end"
    with open(trajectory_path, encoding="utf-8", errors="replace") as file:
        for line in file:
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if isinstance(event, dict) and event.get("type") == "run_end":
                end = {"outcome": str(event.get("outcome")), "reason": str(event.get("reason", ""))}
    return end


def _read_json(path: str):
    try:
        with open(path, encoding="utf-8") as file:
            return json.load(file)
    except (OSError, ValueError):
        return None


def _read_bytes(path: str) -> bytes | None:
    try:
        with open(path, "rb") as file:
            return file.read()
    except OSError:
        return None


def run_check(output_dir: str, content: dict, repo: str, issue: int, run_url: str) -> tuple[dict, bytes, bytes | None]:
    """返回 (check.json 的内容, 补丁, 校验过的记忆文件或 None)。

    result 是下面一种：publish（可以发布，可能带标出项）、blocked（拦下）、no_change（没有改动）、
    not_submitted（超时、到上限、出错、中途结束）。
    """
    base = _git(repo, "rev-parse", "HEAD").stdout.decode().strip()
    end = run_end(os.path.join(output_dir, TRAJECTORY_FILE))
    patch = _read_bytes(os.path.join(output_dir, PATCH_FILE)) or b""
    report = _read_json(os.path.join(output_dir, REPORT_FILE))
    result = {"result": "", "reason": "", "outcome": end["outcome"], "base_commit": base, "blocked": [],
              "flagged": [], "summary": None, "title": None, "body": None, "patch_sha256": None,
              "memory": {"included": False, "reason": None, "sha256": None}}

    if end["outcome"] not in ("submitted", "no_change"):
        result.update(result="not_submitted", reason=f"agent 没有交卷：{OUTCOME_TEXT.get(end['outcome'], end['outcome'])}"
                                                      f"（{end['reason']}）")
        return result, b"", None
    problems = report_problems(report) if isinstance(report, dict) else ["report.json 不存在或不是 JSON 对象"]
    if problems:
        finding = Finding(BLOCK, "report", "the agent's report is missing or malformed")
        result.update(result="blocked", reason=f"汇报不合格：{'；'.join(problems)}", blocked=[asdict(finding)])
        return result, b"", None

    report_findings = check_report(report)
    if end["outcome"] == "no_change" or not patch:
        # 没有改动：收尾留言里引用 agent 说的原因；汇报里像有密钥就不引用
        summary = None if report_findings else one_line(report["summary"], MAX_SUMMARY_CHARS)
        result.update(result="no_change", reason="agent 交卷了，没有改动", summary=summary)
        return result, b"", None

    findings = report_findings + check_patch(patch, repo, base)
    blocked = [finding for finding in findings if finding.level == BLOCK]
    flagged = [finding for finding in findings if finding.level == FLAG]
    # 2026-12-01 实跑（#17，运行 46665976049）：打回一次以后，最后一次审查仍要求修改，PR 照开，
    # 可意见埋在描述中间。照开不变（人来定），只在顶部标出
    review = _read_json(os.path.join(output_dir, REVIEW_FILE))
    if review_unresolved(review, patch):
        flagged.append(Finding(FLAG, "review",
                               "the automated review still requested changes after the agent revised the patch"))
    result.update(blocked=[asdict(f) for f in blocked], flagged=[asdict(f) for f in flagged],
                  patch_sha256=hashlib.sha256(patch).hexdigest())
    if blocked:
        result.update(result="blocked", reason=f"产出检查没过：拦下 {len(blocked)} 项")
        return result, b"", None

    memory_data = _read_bytes(os.path.join(output_dir, PROPOSED_MEMORY_FILE))
    memory_problem = check_memory(memory_data) if memory_data else "没有记忆建议"
    if memory_data and not memory_problem:
        result["memory"] = {"included": True, "reason": None, "sha256": hashlib.sha256(memory_data).hexdigest()}
    else:
        result["memory"]["reason"] = memory_problem
        memory_data = None
    result.update(result="publish", reason=f"可以发布，标出 {len(flagged)} 项", title=clean_title(report["title"]),
                  body=pr_body(report, content.get("triage"), review, patch, flagged, memory_data is not None,
                               issue, run_url))
    return result, patch, memory_data


def main() -> None:
    env = os.environ
    repo_name = env["GITHUB_REPOSITORY"]
    run_url = f"{env.get('GITHUB_SERVER_URL', 'https://github.com')}/{repo_name}/actions/runs/{env['GITHUB_RUN_ID']}"
    issue = int(env["ISSUE_NUMBER"])
    content = _read_json(env["CONTENT_PATH"]) or {}
    check_dir = env["CHECK_DIR"]
    os.makedirs(check_dir, exist_ok=True)

    result, patch, memory = run_check(env["AGENT_OUTPUT"], content, env["REPO_DIR"], issue, run_url)
    if result["result"] == "publish":
        with open(os.path.join(check_dir, PATCH_FILE), "wb") as out:
            out.write(patch)
        if memory is not None:
            with open(os.path.join(check_dir, CHECKED_MEMORY_FILE), "wb") as out:
                out.write(memory)
    with open(os.path.join(check_dir, CHECK_FILE), "w", encoding="utf-8") as out:
        json.dump(result, out, ensure_ascii=False, indent=2)

    print(f"{result['result']}: {result['reason']}", flush=True)
    for finding in result["blocked"] + result["flagged"]:
        print(f"  [{finding['level']}] {finding['message']}", flush=True)
    if result["memory"]["reason"] and result["memory"]["reason"] != "没有记忆建议":
        print(f"  记忆建议不写进 PR：{result['memory']['reason']}", flush=True)
    with open(env["GITHUB_OUTPUT"], "a", encoding="utf-8") as out:
        out.write(f"result={result['result']}\n")
    summary = env.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as out:
            out.write(f"### RepoAegis 产出检查：{result['result']}\n\n{result['reason']}\n")


if __name__ == "__main__":
    main()
