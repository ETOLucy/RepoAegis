"""运行中的回退点：主程序在每一步之后用 git 给仓库文件存一份快照，agent 走错路时由 rewind 工具退回去。

用户 2026-12-01 定的方案（依据见 docs/调研/运行中回退点.md 第六节方案 A）：agent 自己调回退工具，
主程序负责存档和恢复。这个文件只管存档和恢复文件；回退工具在 repoaegis.tools.rewind，
截对话在主循环 repoaegis.loop。

存档：
- 开工那一刻存第 0 号点。之后每一步（一条回复里的工具全部执行完）存一次，仓库文件和上一个点一样就跳过。
  只在一步结束时存，不在两个工具调用之间存：对话截到一半，会留下没有结果的工具调用，接口会拒绝。
- 照 Cline 的做法用临时索引文件（GIT_INDEX_FILE）：add -A、write-tree、commit-tree，
  再 update-ref 到 refs/repoaegis/checkpoints/<编号>。不碰工作区、不碰 agent 自己的暂存区、不动 HEAD。
- 包含没被跟踪的文件，不含被 .gitignore 忽略的（虚拟环境、编译产物这类本来就不该进快照）。
  agent 用 git add -f 强行加进暂存区的被忽略文件会进快照，和 submit 生成补丁的口径一样。
- 编号只增不减，退回去以后新存的点接着往后编，不会和被丢弃的点撞号。

恢复：
- 先核对引用：引用指向的提交、提交里的目录树都要和内存里记的一样。agent 和主程序是同一个用户，
  能删改这些引用；对不上就拒绝回退并说明，不去猜该信哪一边。
- 用一份临时索引记下现在的样子（add -A），再 read-tree --reset -u 到那个点的目录树：
  点里有的文件写回去，之后新建的文件删掉（连带空目录），被忽略的文件不动。
  点里有、现在却被忽略的文件（agent 后来往 .gitignore 里加了它）照样写回去（2026-12-01 在 WSL 实测）。
- 只恢复文件：HEAD、agent 自己的暂存区、装过的包、仓库外的改动都不恢复。
- 退回到第 N 号点以后，N 之后存的点都作废（它们对应的对话已经截掉了）。

和交卷的配合：交卷被审查打回时调 set_floor，此后不许退回到打回之前，免得把审查意见连同交过的卷一起截掉；
同时强制存一个点（文件没变也存），agent 至少能退回到"刚收到审查意见"的那一刻。
每个点还记着调用方要一起回退的状态（remember / restore，agent.py 用它记 submit 的待确认补丁），
退回时一并放回，对话和 submit 的状态才对得上。

安全：和 submit 生成补丁一样关掉 fsmonitor，环境变量用 agent 命令的那份白名单（repoaegis.command_env），
另外关掉钩子（update-ref 会触发 reference-transaction 钩子）。git add 仍会执行仓库里配置的 clean 过滤器，
这一点 submit 也一样，见 docs/checkpoint与监控.md 第二节"已知的缺口"。每条 git 命令限时，卡住就算失败。
"""

import os
import shutil
import subprocess
import tempfile
from collections.abc import Callable
from dataclasses import dataclass

from repoaegis.command_env import command_env

REF_PREFIX = "refs/repoaegis/checkpoints/"
GIT_TIMEOUT = 120  # 秒。默认值，待用户确认：每条 git 命令最多等这么久，大仓库第一次 add -A 也够用
# 快照提交的作者和提交者。容器里没配 git 用户名，commit-tree 不给就报错
IDENTITY = {"GIT_AUTHOR_NAME": "RepoAegis", "GIT_AUTHOR_EMAIL": "repoaegis@localhost",
            "GIT_COMMITTER_NAME": "RepoAegis", "GIT_COMMITTER_EMAIL": "repoaegis@localhost"}


@dataclass(frozen=True)
class Point:
    number: int
    commit: str  # 快照提交的哈希，恢复前拿它核对引用
    tree: str  # 快照的目录树哈希
    message_count: int  # 存这个点时对话有几条消息，回退时截到这里
    step: int  # 存在第几步之后，0 是开工那一刻
    extra: object = None  # 调用方要一起回退的状态


class CheckpointError(Exception):
    """不能退回到这个点（没有这个点、已作废、在打回之前、引用被改过）。消息是给模型看的英文。"""


class Snapshots:
    """workdir 是仓库根目录。env 是 git 命令能看到的环境变量，为 None 时用白名单生成。

    remember 在每次存点时调用，返回值记进这个点；restore 在退回时调用，把那个值放回去。
    """

    def __init__(self, workdir: str, env: dict[str, str] | None = None,
                 remember: Callable[[], object] | None = None, restore: Callable[[object], None] | None = None,
                 timeout: float = GIT_TIMEOUT):
        self._workdir = workdir
        self._env = {**(command_env() if env is None else env), **IDENTITY}
        self._remember = remember
        self._restore = restore
        self._timeout = timeout
        self._points: list[Point] = []  # 还能退回的点，按存的先后
        self._next = 0
        self._current_tree: str | None = None  # 最近一次存下或退回到的那个点的目录树
        self._floor = 0  # self._points 里下标小于它的点不许退回（交卷被打回之前的）

    # ---- 存 ----

    def save(self, message_count: int, step: int, force: bool = False) -> Point | None:
        """存一个点；文件和上一个点一样就不存、返回 None（force 时照存）。git 出错抛 RuntimeError。"""
        tree = self._current()
        if not force and tree == self._current_tree:
            return None
        number = self._next
        commit = self._git("commit-tree", tree, "-m", f"RepoAegis checkpoint {number} (after step {step})").strip()
        self._git("update-ref", REF_PREFIX + str(number), commit)
        point = Point(number, commit, tree, message_count, step,
                      self._remember() if self._remember is not None else None)
        self._next += 1
        self._points.append(point)
        self._current_tree = tree
        return point

    def set_floor(self) -> None:
        """此后不许退回到现在已有的点（交卷被打回时调用）。"""
        self._floor = len(self._points)

    def available(self) -> list[int]:
        """现在能退回的点的编号。"""
        return [point.number for point in self._points[self._floor:]]

    # ---- 退 ----

    def check(self, number: int) -> Point:
        """能不能退回第 number 号点：能就返回这个点，不能抛 CheckpointError。不动任何文件。"""
        index = next((i for i, point in enumerate(self._points) if point.number == number), None)
        if index is None:
            if 0 <= number < self._next:
                raise CheckpointError(f"checkpoint {number} was saved on a path you already rewound away from, "
                                      f"so it no longer exists. {self._listing()}")
            raise CheckpointError(f"there is no checkpoint {number}. {self._listing()}")
        if index < self._floor:
            raise CheckpointError(f"checkpoint {number} is from before your submission was sent back for changes; "
                                  f"you cannot rewind to before that. {self._listing()}")
        point = self._points[index]
        ref = REF_PREFIX + str(number)
        found = self._git_maybe("rev-parse", "--verify", "--quiet", ref)
        tree = self._git_maybe("rev-parse", "--verify", "--quiet", point.commit + "^{tree}")
        if found != point.commit or tree != point.tree:
            what = "deleted" if not found else "changed"
            raise CheckpointError(f"the git ref {ref} that holds checkpoint {number} was {what} after it was "
                                  f"saved, so its files cannot be trusted. Do not modify refs under "
                                  f"{REF_PREFIX}. {self._listing()}")
        return point

    def restore(self, number: int) -> tuple[Point, bool]:
        """把文件退回第 number 号点，作废它之后的点，放回调用方记的状态。

        返回 (那个点, 恢复后文件是否和快照完全一致)。不能退抛 CheckpointError；git 出错抛 RuntimeError。
        """
        point = self.check(number)
        with tempfile.TemporaryDirectory() as tmp:
            index = self._index_of_now(tmp)
            # 临时索引里是现在的全部文件（不含被忽略的），一步换成那个点：写回点里的，删掉点里没有的
            self._git("read-tree", "--reset", "-u", point.tree, index=index)
        position = self._points.index(point)
        self._points = self._points[:position + 1]
        after = self._current()
        self._current_tree = after
        if self._restore is not None:
            self._restore(point.extra)
        return point, after == point.tree

    # ---- git ----

    def _current(self) -> str:
        """仓库现在的样子（含没被跟踪的、不含被忽略的）对应的目录树哈希。"""
        with tempfile.TemporaryDirectory() as tmp:
            index = self._index_of_now(tmp)
            return self._git("write-tree", index=index).strip()

    def _index_of_now(self, tmp: str) -> str:
        """在 tmp 里做一份临时索引，内容是仓库现在的全部文件，返回它的路径。"""
        index = os.path.join(tmp, "index")
        # 和 submit 一样从 agent 的暂存区复制一份：git 能沿用里面记下的文件状态，不用每个文件重新算；
        # agent 用 git add -f 强行加进去的被忽略文件也因此算在里面
        real_index = self._git("rev-parse", "--path-format=absolute", "--git-path", "index").strip()
        if os.path.exists(real_index):
            # copy2 保留索引文件的修改时间，原因同 submit.py（tests/test_racy_index.py）
            shutil.copy2(real_index, index)
        self._git("add", "-A", index=index)
        return index

    def _listing(self) -> str:
        numbers = self.available()
        return (f"Checkpoints you can rewind to: {', '.join(map(str, numbers))}." if numbers
                else "There is no checkpoint you can rewind to.")

    def _run(self, args: tuple[str, ...], index: str | None) -> subprocess.CompletedProcess:
        env = dict(self._env)
        if index is not None:
            env["GIT_INDEX_FILE"] = index
        try:
            return subprocess.run(["git", "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null", *args],
                                  cwd=self._workdir, env=env, capture_output=True, timeout=self._timeout)
        except subprocess.TimeoutExpired:
            raise RuntimeError(f"git {args[0]} 超过 {self._timeout:g} 秒没结束") from None

    def _git(self, *args: str, index: str | None = None) -> str:
        result = self._run(args, index)
        if result.returncode != 0:
            raise RuntimeError(f"git {args[0]} 失败（退出码 {result.returncode}）："
                               f"{result.stderr.decode('utf-8', 'replace').strip()}")
        return result.stdout.decode("utf-8", "replace")

    def _git_maybe(self, *args: str) -> str | None:
        """查引用、查对象用：查不到返回 None，不抛异常。"""
        result = self._run(args, None)
        return result.stdout.decode().strip() if result.returncode == 0 else None
