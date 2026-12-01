"""在 Apptainer 里跑我们的 agent：一次运行怎么跑，一批运行怎么排、怎么并发、花费到上限就停。

和 Actions 上同样的结构（docs/安全设计.md）：agent 程序本身跑在沙箱里面，模型钥匙不进沙箱。

一次运行（一题 × 一种上下文做法 × 第几次）：
  1. 从这一题的 SIF 展开一个可写 sandbox（sandbox.py）。
  2. 只读绑定进去：RepoAegis 的源码、一个独立的 Python 3.14（例如 python-build-standalone 解压出来的目录，
     要先装好 flake8，编辑器要用）、这次的输入目录；可写绑定：输出目录（直接落在宿主机的结果目录里，不用再拷出来）。
  3. 工作目录 /testbed（SWE-bench 镜像里仓库的位置），按 agent.py 的环境变量约定传入输入输出路径，
     用 --env-file 传，执行 `python -P -B -m repoaegis.agent`。-P：不把当前目录（被修的仓库）放进模块搜索路径，
     免得仓库里恰好有个 json.py 之类的文件顶替标准库；-B：源码目录只读，不写字节码缓存。
  4. 沙箱里的模型地址是本机密钥代理（keyproxy.py），钥匙是占位值。
  5. 结束后删掉 sandbox，再在同一镜像的新 sandbox 里评分（scoring.py），从轨迹算指标（metrics.py）。

一批运行：
- 一个工作线程一次负责一题，把这一题的所有做法和重复次数跑完再换下一题；几题之间并发。
  同一题的各种做法交替跑（第 1 次的 A、B，第 2 次的 A、B……），让配对比较的两边在差不多的时间、
  差不多的价格时段里跑。一题跑完就删它的 SIF（除非 keep_images），控制磁盘。
- 花费上限：每次运行结束后按价目表从轨迹算出花费累加（已经跑完的旧结果也算进去，上限管整个实验）；
  到了上限就不再开始新的运行。正在跑的几次会跑完，所以最多超出"并发数 × 单次花费"；
  单次运行本身还有 agent 自己的 token 上限兜着。
- 能接着跑：已经有 result.json 的运行跳过（上次环境故障的除外，会重跑）；跑到一半的旧目录挪到 runs/_stale/ 下，不删。
- 环境故障（sandbox 建不起来、agent 没能开工、被兜底超时杀掉）和配置对不上（轨迹里的上下文做法和要求的不同）
  单独标出来，统计时排除，不算 agent 失败。

元数据（docs/调研/评测设计.md 第五节）：每批写 batch.json（模型名、价目页上写的版本、数据集名和提交号、
RepoAegis 提交号和工作区是否有未提交改动、价目表出处和日期、配置）；每次运行的 result.json 里另有
实际生效的模型参数（含思考强度）、上下文做法（从轨迹开头读）、镜像 digest。
"""

import glob
import json
import os
import shutil
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone

from repoaegis.context import STRATEGIES
from repoaegis.evaluation import dataset, metrics, scoring
from repoaegis.evaluation.keyproxy import PLACEHOLDER_KEY, UPSTREAM, KeyProxy
from repoaegis.evaluation.sandbox import (EXEC_FLAGS, INPUT_MOUNT, OUTPUT_MOUNT, PYTHON_MOUNT, SRC_MOUNT, WORKDIR,
                                          Bind, Executor, Image, Sandbox, SandboxError, docker_hub_digest,
                                          drop_image, ensure_image, env_file_text)

SRC_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))  # .../src
# SWE-bench 镜像里 conda 的 testbed 环境放最前面：agent 执行的命令里 python、pytest 指的是被修仓库的环境
# （镜像靠 .bashrc 激活它，agent 的 bash 工具不读 .bashrc）。路径按 SWE-bench 镜像的惯例，待验证
SANDBOX_PATH = ("/opt/miniconda3/envs/testbed/bin:/opt/miniconda3/bin:"
                "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin")
# 评测时没有读 issue 的服务。给一个连不上的本机地址（9 是 discard 端口），read_issue_ref 被调用时会报错；
# agent.py 目前不能关掉这个工具，见 docs/评测.md 待定
NO_ISSUE_SERVICE = "http://127.0.0.1:9"
MODEL_VERSION = "DeepSeek-V4.1-Flash-1017"  # 价目页 2026-12-01 写的 deepseek-flash 当前版本
AGENT_TIMEOUT = 70 * 60  # 秒：兜底。agent 自己 60 分钟到点会停，再留出提炼记忆和收尾的时间（AWF 上限是 65 分钟）

DONE = "done"  # agent 跑完了（不管结局），评过分
INFRA_ERROR = "infra_error"
AGENT_KILLED = "agent_killed"
CONFIG_MISMATCH = "config_mismatch"
EXCLUDED = (INFRA_ERROR, AGENT_KILLED, CONFIG_MISMATCH)

Log = Callable[[str], None]


@dataclass(frozen=True)
class RunConfig:
    manifest: str
    out_dir: str
    python_dir: str  # 独立 Python 3.14 的根目录，里面有 bin/python3
    budget_usd: float  # 整个实验的花费上限（美元，按价目表算）
    strategies: tuple[str, ...] = ("keep_all",)
    repeats: int = 1
    concurrency: int = 2  # 调研报告的推断：7GB 内存开 2～3 个
    model: str = "deepseek-flash"
    model_version: str = MODEL_VERSION
    reasoning_effort: str = "high"  # 思考强度，经 REPOAEGIS_REASONING_EFFORT 传给 agent；和 model.py 的默认一致
    upstream: str = UPSTREAM
    key_file: str | None = None  # 优先从文件读真钥匙；没给再读环境变量 key_env
    key_env: str = "DEEPSEEK_API_KEY"
    instances: tuple[str, ...] = ()  # 只跑这几题；空表示清单里全部
    limit: int | None = None  # 只跑清单里前几题
    src_dir: str = SRC_DIR
    apptainer: str = "apptainer"
    image_cache: str | None = None  # SIF 放哪；默认 out_dir/images
    work_dir: str | None = None  # sandbox 建在哪；默认 out_dir/work。要放在空间够的盘上
    keep_images: bool = False
    score: bool = True
    eval_timeout: int = scoring.EVAL_TIMEOUT
    agent_timeout: int = AGENT_TIMEOUT
    budget_period: str = "actual"  # 累计花费按哪种时段价算
    holidays: tuple[str, ...] = ()  # 中国法定假日（YYYY-MM-DD），这些天全天按错峰价
    sandbox_path: str = SANDBOX_PATH
    exec_flags: tuple[str, ...] = EXEC_FLAGS

    @property
    def images_dir(self) -> str:
        return self.image_cache or os.path.join(self.out_dir, "images")

    @property
    def sandboxes_dir(self) -> str:
        return self.work_dir or os.path.join(self.out_dir, "work")

    @property
    def runs_dir(self) -> str:
        return os.path.join(self.out_dir, "runs")


def load_config(path: str) -> RunConfig:
    """读 JSON 配置文件并检查。列表字段转成元组。"""
    with open(path, encoding="utf-8") as file:
        raw = json.load(file)
    known = RunConfig.__dataclass_fields__
    unknown = sorted(set(raw) - set(known))
    if unknown:
        raise ValueError(f"配置里有不认识的字段：{', '.join(unknown)}")
    for name in ("strategies", "instances", "holidays", "exec_flags"):
        if name in raw:
            raw[name] = tuple(raw[name])
    config = RunConfig(**raw)
    check_config(config)
    return config


def check_config(config: RunConfig) -> None:
    bad = [name for name in config.strategies if name not in STRATEGIES]
    if bad or not config.strategies:
        raise ValueError(f"上下文做法不认识：{bad}，可选 {', '.join(STRATEGIES)}")
    if len(set(config.strategies)) != len(config.strategies):
        raise ValueError("上下文做法有重复")
    if config.repeats < 1 or config.concurrency < 1:
        raise ValueError("repeats 和 concurrency 至少是 1")
    if not config.budget_usd > 0:
        raise ValueError("必须给花费上限 budget_usd（美元）")
    if config.model not in metrics.PRICES["models"]:
        raise ValueError(f"价目表里没有 {config.model}，算不了花费，也就管不住花费上限")
    if config.budget_period not in metrics.PERIODS:
        raise ValueError(f"budget_period 只能是 {', '.join(metrics.PERIODS)}")


# ---- 计划 ----

@dataclass(frozen=True)
class RunSpec:
    instance_id: str
    strategy: str
    repeat: int  # 从 1 开始

    @property
    def run_id(self) -> str:
        return f"{self.instance_id}__{self.strategy}__r{self.repeat}"


def select_instances(manifest: dict, config: RunConfig) -> list[dict]:
    instances = manifest["instances"]
    if config.instances:
        wanted = set(config.instances)
        missing = wanted - {item["instance_id"] for item in instances}
        if missing:
            raise ValueError(f"清单里没有这些题：{', '.join(sorted(missing))}")
        instances = [item for item in instances if item["instance_id"] in wanted]
    if config.limit is not None:
        instances = instances[:config.limit]
    return instances


def plan_runs(instance_id: str, strategies: tuple[str, ...], repeats: int) -> list[RunSpec]:
    """一题的全部运行：按重复次数在外、做法在内交替排。"""
    return [RunSpec(instance_id, strategy, repeat) for repeat in range(1, repeats + 1) for strategy in strategies]


# ---- 一次运行的输入、命令（纯函数）----

def agent_env(spec: RunSpec, instance: dict, config: RunConfig, proxy_url: str, version: str) -> dict[str, str]:
    """沙箱里 agent 程序的全部环境变量。没有真钥匙，只有代理地址和占位值。"""
    return {
        "CONTENT_PATH": f"{INPUT_MOUNT}/content.json",
        "SNAPSHOT_PATH": f"{INPUT_MOUNT}/snapshot.json",
        "OUTPUT_DIR": OUTPUT_MOUNT,
        "ISSUE_SERVICE_URL": NO_ISSUE_SERVICE,
        "GITHUB_REPOSITORY": instance["repo"],
        "GITHUB_SERVER_URL": "https://github.com",
        "GITHUB_RUN_ID": "",
        "REPOAEGIS_VERSION": version,
        "REPOAEGIS_MODEL": config.model,
        "REPOAEGIS_REASONING_EFFORT": config.reasoning_effort,
        # 评测时没有读 issue 的服务，去掉 read_issue_ref 工具（agent.py）
        "REPOAEGIS_READ_ISSUE": "off",
        "REPOAEGIS_CONTEXT": spec.strategy,
        "OPENAI_BASE_URL": proxy_url,
        "OPENAI_API_KEY": PLACEHOLDER_KEY,
        "PYTHONPATH": SRC_MOUNT,
        "PYTHONNOUSERSITE": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PATH": config.sandbox_path,
        "HOME": "/root",
        "LANG": "C.UTF-8",
    }


def agent_binds(config: RunConfig, input_dir: str, output_dir: str) -> list[Bind]:
    return [Bind(os.path.abspath(config.src_dir), SRC_MOUNT), Bind(os.path.abspath(config.python_dir), PYTHON_MOUNT),
            Bind(input_dir, INPUT_MOUNT), Bind(output_dir, OUTPUT_MOUNT, read_only=False)]


def agent_argv() -> list[str]:
    return [f"{PYTHON_MOUNT}/bin/python3", "-P", "-B", "-m", "repoaegis.agent"]


def snapshot_for(now: str) -> dict:
    # 开工前检查的快照：评测时没有人打标签，标成评测，时间填开跑时间
    return {"labeler": "repoaegis-evaluation", "labeled_at": now}


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def write_inputs(input_dir: str, instance: dict, env: dict[str, str], now: str) -> str:
    """写 content.json、snapshot.json 和 --env-file 用的文件，返回 env 文件路径。"""
    os.makedirs(input_dir, exist_ok=True)
    dataset.write_json(os.path.join(input_dir, "content.json"), dataset.issue_content(instance))
    dataset.write_json(os.path.join(input_dir, "snapshot.json"), snapshot_for(now))
    env_path = os.path.join(input_dir, "agent.env")
    with open(env_path, "w", encoding="utf-8", newline="\n") as file:
        file.write(env_file_text(env))
    return env_path


# ---- 花费上限 ----

class Budget:
    """线程安全的花费累计。"""

    def __init__(self, limit: float, spent: float = 0.0):
        self.limit = limit
        self.spent = spent
        self._lock = threading.Lock()

    def allow(self) -> bool:
        with self._lock:
            return self.spent < self.limit

    def add(self, cost: float) -> None:
        with self._lock:
            self.spent += cost


# ---- 执行 ----

@dataclass
class Batch:
    """一批运行共用的东西。"""
    config: RunConfig
    executor: Executor
    proxy_url: str
    version: str
    budget: Budget
    log: Log
    digest_of: Callable[[str], str | None] = docker_hub_digest
    clock: Callable[[], str] = utc_now
    results: list[dict] = field(default_factory=list)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def record(self, result: dict) -> None:
        with self._lock:
            self.results.append(result)


def result_path(config: RunConfig, spec: RunSpec) -> str:
    return os.path.join(config.runs_dir, spec.run_id, "result.json")


def read_result(path: str) -> dict | None:
    if not os.path.exists(path):
        return None
    with open(path, encoding="utf-8") as file:
        return json.load(file)


def needs_run(result: dict | None) -> bool:
    """接着跑时哪些要（重）跑：没跑过的，和上次环境出故障的。agent 被杀、配置对不上的不自动重跑，要人先看原因。"""
    return result is None or result.get("status") == INFRA_ERROR


def _set_aside(run_dir: str) -> None:
    # 上次跑到一半的目录挪走，不删：里面可能有排查问题要用的日志
    if os.path.exists(run_dir):
        stale = os.path.join(os.path.dirname(run_dir), "_stale")
        os.makedirs(stale, exist_ok=True)
        shutil.move(run_dir, os.path.join(stale, f"{os.path.basename(run_dir)}.{int(time.time())}"))


def run_one(spec: RunSpec, instance: dict, image: Image, ctx: Batch) -> dict:
    """跑一次 agent、评分、算指标，写 result.json 并返回。"""
    config = ctx.config
    run_dir = os.path.join(config.runs_dir, spec.run_id)
    _set_aside(run_dir)
    input_dir, output_dir = os.path.join(run_dir, "input"), os.path.join(run_dir, "output")
    os.makedirs(output_dir)
    work = os.path.join(config.sandboxes_dir, spec.run_id)
    started = ctx.clock()
    env = agent_env(spec, instance, config, ctx.proxy_url, ctx.version)
    env_file = write_inputs(input_dir, instance, env, started)
    result = {"run_id": spec.run_id, **asdict(spec), "started": started, "image": image.image,
              "image_digest": image.digest, "image_sif_sha256": image.sif_sha256}

    try:
        with Sandbox(config.apptainer, image.sif, os.path.join(work, "agent"), ctx.executor,
                     log_path=os.path.join(run_dir, "sandbox.log")) as box:
            ran = box.exec(agent_argv(), binds=agent_binds(config, input_dir, output_dir), env_file=env_file,
                           timeout=config.agent_timeout, log_path=os.path.join(run_dir, "agent.log"),
                           flags=config.exec_flags)
        result |= {"exit_code": ran.returncode, "agent_timed_out": ran.timed_out}
        status = AGENT_KILLED if ran.timed_out else (DONE if ran.returncode == 0 else INFRA_ERROR)
    except SandboxError as exc:
        status, result["error"] = INFRA_ERROR, str(exc)

    events, patch, memory_ops, bad_lines = metrics.read_run_files(output_dir)
    measured = metrics.run_metrics(events, patch=patch, gold_patch=instance.get("patch"), memory_ops=memory_ops,
                                   holidays=frozenset(config.holidays))
    measured["bad_trajectory_lines"] = bad_lines
    if status == DONE and measured["context"] != spec.strategy:
        status = CONFIG_MISMATCH
        result["error"] = f"轨迹里的上下文做法是 {measured['context']!r}，要求的是 {spec.strategy!r}"

    score = None
    if status == DONE and config.score:
        score = scoring.score_patch(instance, patch, image.sif, os.path.join(work, "score"),
                                    apptainer=config.apptainer, executor=ctx.executor,
                                    eval_timeout=config.eval_timeout, flags=config.exec_flags)
        _keep_logs(score, run_dir)
        if score["status"] == scoring.INFRA_ERROR:
            status = INFRA_ERROR
    shutil.rmtree(work, ignore_errors=True)
    result |= {"status": status, "finished": ctx.clock(), "metrics": measured, "score": score,
               "failure": metrics.failure_labels(measured, score) if score else None}
    dataset.write_json(os.path.join(run_dir, "result.json"), result)
    return result


def _keep_logs(score: dict, run_dir: str) -> None:
    # 评分日志在 work 目录里，work 要删，挪到运行目录下
    log = score.get("log")
    if log and os.path.exists(log):
        target = os.path.join(run_dir, "score-" + os.path.basename(log))
        shutil.move(log, target)
        score["log"] = target


def run_instance(instance: dict, ctx: Batch) -> None:
    """一个工作线程跑一题的全部运行。"""
    config = ctx.config
    specs = [spec for spec in plan_runs(instance["instance_id"], config.strategies, config.repeats)
             if needs_run(read_result(result_path(config, spec)))]
    if not specs or not ctx.budget.allow():
        return
    try:
        image = ensure_image(instance["image"], config.images_dir, config.apptainer, ctx.executor,
                             digest_of=ctx.digest_of)
    except SandboxError as exc:
        ctx.log(f"[评测] {instance['instance_id']}：{exc}")
        ctx.record({"instance_id": instance["instance_id"], "status": INFRA_ERROR, "error": str(exc)})
        return
    try:
        for spec in specs:
            if not ctx.budget.allow():
                ctx.log(f"[评测] 花费到了上限 {ctx.budget.limit} 美元，不再开始新的运行")
                return
            ctx.log(f"[评测] 开始 {spec.run_id}")
            result = run_one(spec, instance, image, ctx)
            cost = result["metrics"]["cost"][config.budget_period] or 0.0
            ctx.budget.add(cost)
            ctx.record(result)
            ctx.log(f"[评测] 结束 {spec.run_id}：{result['status']}，结局 {result['metrics']['outcome']}，"
                    f"解决 {bool((result['score'] or {}).get('resolved'))}，花费 {cost:.4f} 美元，"
                    f"累计 {ctx.budget.spent:.4f} 美元")
    finally:
        if not config.keep_images:
            drop_image(image)


def spent_so_far(config: RunConfig) -> float:
    """结果目录里已有运行的花费：上限管整个实验，接着跑时要算上。挪到 _stale 下的旧结果也算，钱已经花了。"""
    paths = glob.glob(os.path.join(config.runs_dir, "*", "result.json"))
    paths += glob.glob(os.path.join(config.runs_dir, "_stale", "*", "result.json"))
    total = 0.0
    for path in paths:
        result = read_result(path)
        if result:
            total += result["metrics"]["cost"].get(config.budget_period) or 0.0
    return total


def read_key(config: RunConfig, env=os.environ) -> str:
    if config.key_file:
        with open(os.path.expanduser(config.key_file), encoding="utf-8") as file:
            text = file.read()
        # 支持纯钥匙一行，或者 .env 里 NAME=值 的写法
        for line in text.splitlines():
            line = line.strip()
            if line.startswith(f"{config.key_env}="):
                return line.split("=", 1)[1].strip().strip("'\"")
        if "=" not in text.strip():
            return text.strip()
        raise ValueError(f"钥匙文件里没有 {config.key_env}=…")
    key = env.get(config.key_env, "").strip()
    if not key:
        raise ValueError(f"没有钥匙：配置里没给 key_file，环境变量 {config.key_env} 也是空的")
    return key


def repo_version(config: RunConfig, executor: Executor) -> dict:
    """RepoAegis 的提交号，和源码目录里有没有没提交的改动（有的话这批结果复现不了，要在报告里看到）。"""
    root = os.path.dirname(os.path.abspath(config.src_dir))
    head = executor.run(["git", "-C", root, "rev-parse", "HEAD"], timeout=30)
    status = executor.run(["git", "-C", root, "status", "--porcelain", "--", "src"], timeout=30)
    commit = head.output_tail.strip() if head.returncode == 0 else ""
    return {"commit": commit, "dirty": bool(status.output_tail.strip()) if status.returncode == 0 else None}


def preflight(config: RunConfig, executor: Executor) -> str:
    """开跑前查独立 Python：版本要 3.14，要能导入 flake8。返回版本文字。"""
    python = os.path.join(config.python_dir, "bin", "python3")
    if not os.path.exists(python):
        raise ValueError(f"找不到 {python}：python_dir 要指向独立 Python 解压后的根目录")
    result = executor.run([python, "-c", "import sys, flake8; print(sys.version.split()[0])"], timeout=60)
    version = result.output_tail.strip()
    if result.returncode != 0 or not version.startswith("3.14"):
        raise ValueError(f"独立 Python 不能用（要 3.14 且装了 flake8）：{result.output_tail[-300:]}")
    return version


def batch_metadata(config: RunConfig, manifest: dict, version: dict, python_version: str, now: str) -> dict:
    return {
        "started": now, "model": config.model, "model_version_documented": config.model_version,
        "dataset": manifest["dataset"], "dataset_split": manifest["split"], "dataset_revision": manifest["revision"],
        "dataset_fetched_at": manifest["fetched_at"], "repoaegis": version, "python": python_version,
        "prices": {"source": metrics.PRICES["source"], "checked": metrics.PRICES["checked"]},
        "config": asdict(config),
    }


def run_batch(config: RunConfig, executor: Executor, *, log: Log = print,
              proxy_factory: Callable[[str, str], KeyProxy] = KeyProxy,
              digest_of: Callable[[str], str | None] = docker_hub_digest, env=os.environ) -> list[dict]:
    """跑一批。返回这次新跑的每次运行的结果。"""
    manifest = dataset.load_manifest(config.manifest)
    instances = select_instances(manifest, config)
    python_version = preflight(config, executor)
    version = repo_version(config, executor)
    if version["dirty"]:
        log("[评测] 警告：src/ 下有没提交的改动，这批结果按提交号复现不了")
    os.makedirs(config.runs_dir, exist_ok=True)
    dataset.write_json(os.path.join(config.out_dir, f"batch-{int(time.time())}.json"),
                       batch_metadata(config, manifest, version, python_version, utc_now()))
    budget = Budget(config.budget_usd, spent_so_far(config))
    if not budget.allow():
        log(f"[评测] 已有结果的花费 {budget.spent:.4f} 美元已经到了上限，什么都不跑")
        return []
    label = version["commit"][:12] + ("-dirty" if version["dirty"] else "")
    with proxy_factory(read_key(config, env), config.upstream) as proxy:
        ctx = Batch(config, executor, proxy.url, label, budget, log, digest_of)
        with ThreadPoolExecutor(max_workers=config.concurrency) as pool:
            for future in [pool.submit(run_instance, instance, ctx) for instance in instances]:
                future.result()
    log(f"[评测] 这批结束：新跑 {len(ctx.results)} 次，累计花费 {budget.spent:.4f} 美元（上限 {budget.limit}）")
    return ctx.results


def describe_plan(config: RunConfig, manifest: dict) -> str:
    """不执行，只列出要跑多少次、第一次运行的完整命令，给人开跑前核对。"""
    from repoaegis.evaluation.sandbox import build_sandbox_command, exec_command, pull_command
    instances = select_instances(manifest, config)
    if not instances:
        return "没有要跑的题"
    first = instances[0]
    spec = plan_runs(first["instance_id"], config.strategies, config.repeats)[0]
    run_dir = os.path.join(config.runs_dir, spec.run_id)
    sandbox = os.path.join(config.sandboxes_dir, spec.run_id, "agent")
    sif = os.path.join(config.images_dir, "<镜像>.sif")
    env = agent_env(spec, first, config, "http://127.0.0.1:<代理端口>", "<提交号>")
    lines = [
        f"题数 {len(instances)}，做法 {', '.join(config.strategies)}，每种重复 {config.repeats} 次，"
        f"共 {len(instances) * len(config.strategies) * config.repeats} 次运行；并发 {config.concurrency}；"
        f"花费上限 {config.budget_usd} 美元（{config.budget_period} 价）",
        "", f"第一次运行 {spec.run_id} 的命令：",
        " ".join(pull_command(config.apptainer, sif, first["image"] + "（按 digest）")),
        " ".join(build_sandbox_command(config.apptainer, sandbox, sif)),
        " ".join(exec_command(config.apptainer, sandbox, agent_argv(),
                              binds=agent_binds(config, os.path.join(run_dir, "input"), os.path.join(run_dir, "output")),
                              env_file=os.path.join(run_dir, "input", "agent.env"), flags=config.exec_flags)),
        "", "沙箱里的环境变量：", *(f"  {name}={value}" for name, value in env.items()),
        "", f"工作目录 {WORKDIR}；SIF 缓存 {config.images_dir}；sandbox 目录 {config.sandboxes_dir}",
    ]
    return "\n".join(lines)


# ---- 单独评分 ----

def score_gold(config: RunConfig, executor: Executor, *, log: Log = print,
               digest_of: Callable[[str], str | None] = docker_hub_digest) -> dict:
    """用标准答案（gold 补丁）把每题的评测跑一遍，不调模型（调研报告第八节第 1 条）。

    结果写进 out_dir/gold/<题号>.json；返回一份新清单，只留标准答案能通过的题，其余记进 excluded。
    已经评过的题直接读结果，能接着跑。
    """
    manifest = dataset.load_manifest(config.manifest)
    instances = select_instances(manifest, config)
    gold_dir = os.path.join(config.out_dir, "gold")
    os.makedirs(gold_dir, exist_ok=True)

    def one(instance: dict) -> dict:
        path = os.path.join(gold_dir, f"{instance['instance_id']}.json")
        done = read_result(path)
        if done and done["status"] != scoring.INFRA_ERROR:
            return done
        work = os.path.join(config.sandboxes_dir, "gold", instance["instance_id"])
        try:
            image = ensure_image(instance["image"], config.images_dir, config.apptainer, executor, digest_of=digest_of)
        except SandboxError as exc:
            return {"instance_id": instance["instance_id"], "status": scoring.INFRA_ERROR, "resolved": False,
                    "error": str(exc)}
        try:
            score = scoring.score_patch(instance, instance["patch"], image.sif, work, apptainer=config.apptainer,
                                        executor=executor, eval_timeout=config.eval_timeout, flags=config.exec_flags)
            score |= {"image_digest": image.digest, "image_sif_sha256": image.sif_sha256}
            _keep_logs(score, gold_dir)
        finally:
            if not config.keep_images:
                drop_image(image)
            shutil.rmtree(work, ignore_errors=True)
        dataset.write_json(path, score)
        log(f"[评测] gold {instance['instance_id']}：{score['status']}")
        return score

    with ThreadPoolExecutor(max_workers=config.concurrency) as pool:
        scores = list(pool.map(one, instances))
    return validated_manifest(manifest, instances, scores)


def validated_manifest(manifest: dict, instances: list[dict], scores: list[dict]) -> dict:
    """只留标准答案通过的题。评分环境出故障的题也剔掉，原因写清楚，修好环境可以再评。"""
    kept, excluded = [], list(manifest.get("excluded") or [])
    for instance, score in zip(instances, scores):
        if score.get("resolved"):
            kept.append(instance)
        else:
            reason = ("评分环境故障" if score["status"] == scoring.INFRA_ERROR
                      else f"标准答案评测不通过（{score['status']}）")
            excluded.append({"instance_id": instance["instance_id"], "reason": reason})
    result = dict(manifest)
    result["instances"] = kept
    result["excluded"] = excluded
    result["counts"] = dict(manifest.get("counts") or {}) | {"gold_checked": len(scores), "kept": len(kept)}
    result["gold_validated"] = utc_now()
    return result


def rescore(config: RunConfig, executor: Executor, *, log: Log = print,
            digest_of: Callable[[str], str | None] = docker_hub_digest) -> int:
    """给 status 为 done 但还没评分的运行补评分（例如 run 时关了 score）。返回补评了几次。"""
    manifest = dataset.load_manifest(config.manifest)
    by_id = {item["instance_id"]: item for item in manifest["instances"]}
    pending: dict[str, list[str]] = {}
    for name in sorted(os.listdir(config.runs_dir)) if os.path.isdir(config.runs_dir) else []:
        result = read_result(os.path.join(config.runs_dir, name, "result.json"))
        if result and result.get("status") == DONE and result.get("score") is None \
                and result.get("instance_id") in by_id:
            pending.setdefault(result["instance_id"], []).append(name)
    count = 0
    for instance_id, names in pending.items():
        instance = by_id[instance_id]
        image = ensure_image(instance["image"], config.images_dir, config.apptainer, executor, digest_of=digest_of)
        try:
            for name in names:
                run_dir = os.path.join(config.runs_dir, name)
                result = read_result(os.path.join(run_dir, "result.json"))
                _, patch, _, _ = metrics.read_run_files(os.path.join(run_dir, "output"))
                work = os.path.join(config.sandboxes_dir, name, "score")
                score = scoring.score_patch(instance, patch, image.sif, work, apptainer=config.apptainer,
                                            executor=executor, eval_timeout=config.eval_timeout,
                                            flags=config.exec_flags)
                _keep_logs(score, run_dir)
                shutil.rmtree(work, ignore_errors=True)
                result["score"] = score
                if score["status"] == scoring.INFRA_ERROR:
                    result["status"] = INFRA_ERROR
                else:
                    result["failure"] = metrics.failure_labels(result["metrics"], score)
                dataset.write_json(os.path.join(run_dir, "result.json"), result)
                count += 1
                log(f"[评测] 补评 {name}：{score['status']}")
        finally:
            if not config.keep_images:
                drop_image(image)
    return count
