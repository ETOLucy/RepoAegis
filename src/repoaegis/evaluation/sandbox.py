"""Apptainer 的命令怎么拼、镜像怎么拉、可写 sandbox 怎么建和删。

做法照 mini-swe-agent 的 singularity 环境（默认参数 --contain --cleanenv --fakeroot，每题新建、用完删）
和 OpenHands/benchmarks 的 apptainer_eval（把官方镜像展开成可写目录再打补丁、跑评测），
依据见 docs/调研/评测设计.md 第二节。

- 每题的镜像先拉成一个 SIF 文件（Apptainer 的单文件镜像）放进缓存目录，同一题的多次运行和评分共用它；
  每次运行或评分再从 SIF 展开一个可写的 sandbox 目录，用完就删。SIF 是只读的，重复展开保证每次起点一样。
- 拉镜像时按 digest（镜像内容的哈希）拉，并记进元数据：同一个标签以后可能指向新内容。
  Docker Hub 的 digest 用它的 registry 接口查（匿名令牌），其他仓库查不到就记 SIF 文件自己的 sha256。
- 运行参数：--contain（不带宿主机的 /tmp 和家目录）、--cleanenv（不继承宿主机环境变量）、--pid（单独的进程号
  空间，沙箱里看不到宿主机进程，读不到别的进程的 /proc/<号>/environ）、--fakeroot（镜像按 root 用户做的）、
  --writable、--no-home。网络和宿主机共用（这样才连得上本机的密钥代理），没有白名单，见 docs/评测.md 待定。
- 绑定进 sandbox 的目录，挂载点要先在 sandbox 里建好：--writable 时 Apptainer 不会替你建（待验证）。
- 删除 sandbox 前先把权限改成自己可写：镜像里有些目录是只读的，直接 rm -rf 会失败。
  里面若有镜像里别的用户（不是 root）建的文件，会映射成宿主机上的子用户号，普通 rm 删不掉，待验证。

真正执行命令只在 SubprocessExecutor 一处；其余都是拼命令的纯函数，测试里换成假的执行器。
传给 apptainer 进程本身的环境变量也只给最少几个（PATH、HOME、LANG），不给宿主机的其余变量：
即使哪天少写了 --cleanenv，模型钥匙也不在 apptainer 进程的环境里。
"""

import hashlib
import json
import os
import shlex
import signal
import subprocess
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field

APPTAINER = "apptainer"
EXEC_FLAGS = ("--contain", "--cleanenv", "--pid", "--fakeroot", "--writable", "--no-home")
OUTPUT_TAIL_CHARS = 4000  # 命令输出只在内存里留最后这么多字符，完整的写日志文件

# 沙箱里的固定路径
WORKDIR = "/testbed"
SRC_MOUNT = "/opt/repoaegis/src"
PYTHON_MOUNT = "/opt/repoaegis/python"
INPUT_MOUNT = "/repoaegis/input"
OUTPUT_MOUNT = "/repoaegis/output"
EVAL_MOUNT = "/repoaegis/eval"

DOCKER_HUB_TOKEN = "https://auth.docker.io/token?service=registry.docker.io&scope=repository:{repo}:pull"
DOCKER_HUB_MANIFEST = "https://registry-1.docker.io/v2/{repo}/manifests/{tag}"
MANIFEST_ACCEPT = ", ".join((
    "application/vnd.oci.image.index.v1+json", "application/vnd.docker.distribution.manifest.list.v2+json",
    "application/vnd.oci.image.manifest.v1+json", "application/vnd.docker.distribution.manifest.v2+json"))


@dataclass(frozen=True)
class Bind:
    source: str  # 宿主机路径
    target: str  # 沙箱里的路径
    read_only: bool = True

    def arg(self) -> str:
        return f"{os.path.abspath(self.source)}:{self.target}" + (":ro" if self.read_only else "")


@dataclass(frozen=True)
class Result:
    returncode: int | None  # 被超时杀掉时是 None
    timed_out: bool = False
    output_tail: str = ""  # 输出的最后一段，给报错用


class Executor:
    """执行一条命令。log_path 给了就把标准输出和标准错误都写进那个文件。"""

    def run(self, argv: Sequence[str], *, timeout: float | None = None, log_path: str | None = None,
            env: Mapping[str, str] | None = None) -> Result:
        raise NotImplementedError


class SubprocessExecutor(Executor):
    """真正执行命令的唯一地方。超时后杀掉整个进程组。"""

    def run(self, argv, *, timeout=None, log_path=None, env=None) -> Result:
        out = open(log_path, "wb") if log_path else subprocess.PIPE
        try:
            process = subprocess.Popen(list(argv), stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT,
                                       env=dict(env) if env is not None else minimal_env(), start_new_session=True)
            try:
                stdout, _ = process.communicate(timeout=timeout)
                timed_out = False
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
                stdout, _ = process.communicate()
                timed_out = True
        finally:
            if log_path:
                out.close()
        if log_path:
            with open(log_path, "rb") as file:
                file.seek(max(0, os.path.getsize(log_path) - OUTPUT_TAIL_CHARS))
                tail = file.read().decode("utf-8", "replace")
        else:
            tail = (stdout or b"").decode("utf-8", "replace")[-OUTPUT_TAIL_CHARS:]
        return Result(None if timed_out else process.returncode, timed_out, tail)


def minimal_env(source: Mapping[str, str] | None = None) -> dict[str, str]:
    """交给 apptainer 进程的环境变量：只有找程序和写缓存要用的几个。"""
    source = os.environ if source is None else source
    env = {name: source[name] for name in ("PATH", "HOME", "LANG") if name in source}
    # Apptainer 的缓存和临时目录（拉镜像时用），放在用户指定的地方，免得塞满 C 盘上的 WSL 磁盘
    for name in ("APPTAINER_CACHEDIR", "APPTAINER_TMPDIR"):
        if name in source:
            env[name] = source[name]
    return env


# ---- 拼命令（纯函数）----

def pull_command(apptainer: str, sif: str, image_ref: str) -> list[str]:
    return [apptainer, "pull", "--force", sif, f"docker://{image_ref}"]


def build_sandbox_command(apptainer: str, sandbox: str, sif: str) -> list[str]:
    return [apptainer, "build", "--force", "--sandbox", sandbox, sif]


def exec_command(apptainer: str, sandbox: str, argv: Sequence[str], *, binds: Sequence[Bind] = (),
                 env_file: str | None = None, pwd: str = WORKDIR, flags: Sequence[str] = EXEC_FLAGS) -> list[str]:
    command = [apptainer, "exec", *flags, "--pwd", pwd]
    for bind in binds:
        command += ["--bind", bind.arg()]
    if env_file:
        command += ["--env-file", env_file]
    return command + [sandbox, *argv]


def env_file_text(env: Mapping[str, str]) -> str:
    """--env-file 的内容：一行一个 KEY=值，值用 shell 引号包好（Apptainer 按 shell 语法读这个文件）。"""
    for name in env:
        if not name.replace("_", "a").isalnum() or name[0].isdigit():
            raise ValueError(f"环境变量名不对：{name!r}")
    return "".join(f"{name}={shlex.quote(value)}\n" for name, value in env.items())


def make_mount_points(sandbox: str, binds: Sequence[Bind]) -> None:
    for bind in binds:
        os.makedirs(os.path.join(sandbox, bind.target.lstrip("/")), exist_ok=True)


def remove_tree(path: str, executor: Executor) -> Result:
    """删掉一个 sandbox 目录：先加上自己的写权限再删（见文件开头）。"""
    if not os.path.lexists(path):
        return Result(0)
    result = executor.run(["chmod", "-R", "u+rwX", path], timeout=600)
    if result.returncode != 0:
        return result
    return executor.run(["rm", "-rf", "--", path], timeout=600)


@dataclass
class Sandbox:
    """一个从 SIF 展开的可写 sandbox。用 with 保证用完删掉。"""
    apptainer: str
    sif: str
    path: str
    executor: Executor
    log_path: str | None = None
    built: bool = field(default=False, init=False)

    def __enter__(self) -> "Sandbox":
        os.makedirs(os.path.dirname(os.path.abspath(self.path)), exist_ok=True)
        result = self.executor.run(build_sandbox_command(self.apptainer, self.path, self.sif), timeout=1800,
                                   log_path=self.log_path)
        if result.returncode != 0:
            remove_tree(self.path, self.executor)
            raise SandboxError(f"展开 sandbox 失败：{result.output_tail[-500:]}")
        self.built = True
        return self

    def exec(self, argv: Sequence[str], *, binds: Sequence[Bind] = (), env_file: str | None = None,
             timeout: float | None = None, log_path: str | None = None, flags: Sequence[str] = EXEC_FLAGS) -> Result:
        make_mount_points(self.path, binds)
        return self.executor.run(exec_command(self.apptainer, self.path, argv, binds=binds, env_file=env_file,
                                              flags=flags), timeout=timeout, log_path=log_path)

    def __exit__(self, *exc) -> None:
        result = remove_tree(self.path, self.executor)
        if result.returncode != 0:
            # 删不掉不抛异常盖住原来的错误，只留话；磁盘满了会在下一次展开时暴露
            print(f"[评测] 警告：sandbox {self.path} 没删掉：{result.output_tail[-300:]}", flush=True)


class SandboxError(Exception):
    """sandbox 或镜像出了问题。属于环境故障，不算 agent 的失败。"""


# ---- 镜像 ----

def split_image(image: str) -> tuple[str, str, str]:
    """镜像名 → (仓库地址, 仓库路径, 标签)。Docker Hub 的官方镜像补上 library/。"""
    name, tag = image, "latest"
    if "@" in name:
        name, tag = name.split("@", 1)
    elif ":" in name.rsplit("/", 1)[-1]:
        name, tag = name.rsplit(":", 1)
    first = name.split("/", 1)[0]
    if "/" in name and ("." in first or ":" in first or first == "localhost"):
        registry, path = name.split("/", 1)
    else:
        registry, path = "docker.io", name
    if registry == "docker.io" and "/" not in path:
        path = f"library/{path}"
    return registry, path, tag


def docker_hub_digest(image: str, open_url: Callable = urllib.request.urlopen) -> str | None:
    """查 Docker Hub 上某个标签现在对应的 digest。不是 Docker Hub 的镜像返回 None。"""
    registry, path, tag = split_image(image)
    if registry != "docker.io":
        return None
    if tag.startswith("sha256:"):
        return tag
    with open_url(urllib.request.Request(DOCKER_HUB_TOKEN.format(repo=path)), timeout=60) as response:
        token = json.load(response)["token"]
    request = urllib.request.Request(DOCKER_HUB_MANIFEST.format(repo=path, tag=tag), method="HEAD",
                                     headers={"Authorization": f"Bearer {token}", "Accept": MANIFEST_ACCEPT})
    with open_url(request, timeout=60) as response:
        return response.headers.get("Docker-Content-Digest")


def pinned_ref(image: str, digest: str | None) -> str:
    """按 digest 拉的写法：仓库名@sha256:…；没查到 digest 就用原名。"""
    if not digest:
        return image
    name = image.split("@", 1)[0]
    if ":" in name.rsplit("/", 1)[-1]:
        name = name.rsplit(":", 1)[0]
    return f"{name}@{digest}"


def file_sha256(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as file:
        for block in iter(lambda: file.read(1 << 20), b""):
            digest.update(block)
    return "sha256:" + digest.hexdigest()


@dataclass(frozen=True)
class Image:
    image: str  # 清单里的镜像名
    sif: str  # 本机 SIF 文件
    digest: str | None  # 镜像仓库给的 digest，查不到是 None
    sif_sha256: str  # SIF 文件的哈希：digest 查不到时也能确认几次运行用的是同一份


def ensure_image(image: str, cache_dir: str, apptainer: str, executor: Executor, *,
                 digest_of: Callable[[str], str | None] = docker_hub_digest, log_path: str | None = None) -> Image:
    """SIF 已在缓存里就直接用（旁边的 .json 记着当时的 digest），否则按 digest 拉一个。"""
    os.makedirs(cache_dir, exist_ok=True)
    key = hashlib.sha256(image.encode()).hexdigest()[:16]
    sif = os.path.join(cache_dir, f"{key}.sif")
    info_path = sif + ".json"
    if os.path.exists(sif) and os.path.exists(info_path):
        with open(info_path, encoding="utf-8") as file:
            info = json.load(file)
        if info.get("image") == image:
            return Image(image, sif, info.get("digest"), info["sif_sha256"])
    try:
        digest = digest_of(image)
    except OSError as exc:
        raise SandboxError(f"查 {image} 的 digest 失败：{exc}") from None
    result = executor.run(pull_command(apptainer, sif, pinned_ref(image, digest)), timeout=3600, log_path=log_path)
    if result.returncode != 0:
        raise SandboxError(f"拉镜像 {image} 失败：{result.output_tail[-500:]}")
    info = {"image": image, "digest": digest, "sif_sha256": file_sha256(sif)}
    with open(info_path, "w", encoding="utf-8") as file:
        json.dump(info, file)
    return Image(image, sif, digest, info["sif_sha256"])


def drop_image(image: Image) -> None:
    for path in (image.sif, image.sif + ".json"):
        if os.path.exists(path):
            os.remove(path)
