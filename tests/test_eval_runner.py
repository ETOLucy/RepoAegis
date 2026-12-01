import io
import json
import os
import sys
import tempfile
import unittest

from repoaegis.evaluation import dataset, runner, sandbox

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_eval_fakes import FakeExecutor, instance, manifest  # noqa: E402

REAL_KEY = "sk-real-key-for-tests-only"


class FakeProxy:
    """假的密钥代理：只记下拿到的真钥匙，不开端口。"""
    seen: list[str] = []

    def __init__(self, key, upstream):
        FakeProxy.seen.append(key)
        self.url = "http://127.0.0.1:12345"

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        pass


class SandboxCommandTest(unittest.TestCase):
    def test_exec_command(self):
        command = sandbox.exec_command("apptainer", "/sb", ["python3", "-V"],
                                       binds=[sandbox.Bind("/src", "/opt/src"), sandbox.Bind("/out", "/o", False)],
                                       env_file="/in/agent.env")
        self.assertEqual(command, ["apptainer", "exec", "--contain", "--cleanenv", "--pid", "--fakeroot", "--writable",
                                   "--no-home", "--pwd", "/testbed", "--bind", "/src:/opt/src:ro", "--bind", "/out:/o",
                                   "--env-file", "/in/agent.env", "/sb", "python3", "-V"])

    def test_env_file_quotes_values(self):
        self.assertEqual(sandbox.env_file_text({"A": "x y", "B": "it's"}), "A='x y'\nB='it'\"'\"'s'\n")
        with self.assertRaises(ValueError):
            sandbox.env_file_text({"BAD NAME": "x"})

    def test_split_and_pin_image(self):
        self.assertEqual(sandbox.split_image("swebench/sweb.eval.x86_64.a:latest"),
                         ("docker.io", "swebench/sweb.eval.x86_64.a", "latest"))
        self.assertEqual(sandbox.split_image("ubuntu"), ("docker.io", "library/ubuntu", "latest"))
        self.assertEqual(sandbox.split_image("ghcr.io/o/i:v1"), ("ghcr.io", "o/i", "v1"))
        self.assertEqual(sandbox.pinned_ref("o/i:latest", "sha256:ab"), "o/i@sha256:ab")
        self.assertEqual(sandbox.pinned_ref("o/i:latest", None), "o/i:latest")

    def test_docker_hub_digest(self):
        requests = []

        class Response(io.BytesIO):
            def __init__(self, body=b"", headers=None):
                super().__init__(body)
                self.headers = headers or {}

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                pass

        def fake_open(request, timeout):
            requests.append(request)
            if "auth.docker.io" in request.full_url:
                return Response(json.dumps({"token": "t"}).encode())
            return Response(headers={"Docker-Content-Digest": "sha256:ff"})

        self.assertEqual(sandbox.docker_hub_digest("o/i:v1", fake_open), "sha256:ff")
        self.assertEqual(requests[1].get_method(), "HEAD")
        self.assertIn("/v2/o/i/manifests/v1", requests[1].full_url)
        self.assertIsNone(sandbox.docker_hub_digest("ghcr.io/o/i:v1", fake_open))

    def test_ensure_image_uses_cache(self):
        with tempfile.TemporaryDirectory() as cache:
            executor = FakeExecutor()
            first = sandbox.ensure_image("o/i:v1", cache, "apptainer", executor, digest_of=lambda _: "sha256:aa")
            second = sandbox.ensure_image("o/i:v1", cache, "apptainer", executor, digest_of=lambda _: "sha256:bb")
            pulls = [argv for argv in executor.calls if argv[1] == "pull"]
            self.assertEqual(len(pulls), 1)
            self.assertEqual(pulls[0][-1], "docker://o/i@sha256:aa")  # 按 digest 拉
            self.assertEqual(second.digest, "sha256:aa")
            self.assertTrue(first.sif_sha256.startswith("sha256:"))
            sandbox.drop_image(first)
            self.assertEqual(os.listdir(cache), [])

    def test_minimal_env_drops_key(self):
        env = sandbox.minimal_env({"PATH": "/bin", "DEEPSEEK_API_KEY": "x", "APPTAINER_CACHEDIR": "/d"})
        self.assertEqual(env, {"PATH": "/bin", "APPTAINER_CACHEDIR": "/d"})


class ConfigTest(unittest.TestCase):
    def write(self, data) -> str:
        file = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8")
        json.dump(data, file)
        file.close()
        self.addCleanup(os.remove, file.name)
        return file.name

    def base(self, **extra):
        return {"manifest": "m.json", "out_dir": "out", "python_dir": "py", "budget_usd": 5, **extra}

    def test_valid(self):
        config = runner.load_config(self.write(self.base(strategies=["keep_all", "mask_batched"], repeats=3)))
        self.assertEqual(config.strategies, ("keep_all", "mask_batched"))

    def test_rejections(self):
        for bad, pattern in ((self.base(strategies=["nope"]), "不认识"), (self.base(budget_usd=0), "花费上限"),
                             (self.base(colour="red"), "不认识的字段"), (self.base(model="gpt"), "价目表"),
                             (self.base(strategies=["keep_all", "keep_all"]), "重复")):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, pattern):
                runner.load_config(self.write(bad))

    def test_read_key_from_env_file(self):
        path = self.write({})
        with open(path, "w", encoding="utf-8") as file:
            file.write("OTHER=1\nDEEPSEEK_API_KEY='sk-abc'\n")
        config = runner.RunConfig(manifest="m", out_dir="o", python_dir="p", budget_usd=1, key_file=path)
        self.assertEqual(runner.read_key(config, env={}), "sk-abc")
        config = runner.RunConfig(manifest="m", out_dir="o", python_dir="p", budget_usd=1)
        self.assertEqual(runner.read_key(config, env={"DEEPSEEK_API_KEY": " sk-env "}), "sk-env")
        with self.assertRaises(ValueError):
            runner.read_key(config, env={})


class PlanTest(unittest.TestCase):
    def test_interleaves_strategies(self):
        ids = [spec.run_id for spec in runner.plan_runs("demo__demo-1", ("a", "b"), 2)]
        self.assertEqual(ids, ["demo__demo-1__a__r1", "demo__demo-1__b__r1", "demo__demo-1__a__r2",
                               "demo__demo-1__b__r2"])

    def test_agent_env_has_no_real_key(self):
        config = runner.RunConfig(manifest="m", out_dir="o", python_dir="p", budget_usd=1)
        env = runner.agent_env(runner.RunSpec("demo__demo-1", "mask_batched", 1), instance(), config,
                               "http://127.0.0.1:1", "abc")
        self.assertEqual(env["OPENAI_API_KEY"], "sk-placeholder-for-key-proxy")
        self.assertEqual(env["OPENAI_BASE_URL"], "http://127.0.0.1:1")
        self.assertEqual(env["REPOAEGIS_CONTEXT"], "mask_batched")
        self.assertEqual(env["GITHUB_REPOSITORY"], "demo/demo")
        self.assertTrue(env["PATH"].startswith("/opt/miniconda3/envs/testbed/bin:"))
        self.assertNotIn(REAL_KEY, json.dumps(env))


class BatchTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        root = self.dir.name
        self.manifest_path = os.path.join(root, "manifest.json")
        dataset.write_json(self.manifest_path, manifest(instance(1), instance(2)))
        self.python = os.path.join(root, "python")
        os.makedirs(os.path.join(self.python, "bin"))
        open(os.path.join(self.python, "bin", "python3"), "w").close()
        self.out = os.path.join(root, "out")
        self.logs: list[str] = []

    def config(self, **extra) -> runner.RunConfig:
        values = {"manifest": self.manifest_path, "out_dir": self.out, "python_dir": self.python, "budget_usd": 10.0,
                  "strategies": ("keep_all", "mask_batched"), "repeats": 2, "concurrency": 2}
        values.update(extra)
        config = runner.RunConfig(**values)
        runner.check_config(config)
        return config

    def run_batch(self, config, executor):
        FakeProxy.seen = []
        return runner.run_batch(config, executor, log=self.logs.append, proxy_factory=FakeProxy,
                                digest_of=lambda image: "sha256:" + "a" * 64, env={"DEEPSEEK_API_KEY": REAL_KEY})

    def results(self) -> dict[str, dict]:
        runs = os.path.join(self.out, "runs")
        return {name: runner.read_result(os.path.join(runs, name, "result.json"))
                for name in os.listdir(runs) if not name.startswith("_")}

    def test_full_batch(self):
        executor = FakeExecutor()
        results = self.run_batch(self.config(), executor)
        self.assertEqual(len(results), 8)  # 2 题 × 2 种做法 × 2 次
        saved = self.results()
        self.assertEqual(len(saved), 8)
        one = saved["demo__demo-1__mask_batched__r2"]
        self.assertEqual(one["status"], "done")
        self.assertTrue(one["score"]["resolved"])
        self.assertEqual(one["image_digest"], "sha256:" + "a" * 64)
        self.assertEqual(one["metrics"]["context"], "mask_batched")
        self.assertEqual(one["metrics"]["model_parameters"]["reasoning_effort"], "high")
        # 真钥匙只交给了代理，没有进任何 env 文件和命令
        self.assertEqual(FakeProxy.seen, [REAL_KEY])
        self.assertTrue(executor.env_files)
        everything = json.dumps(executor.calls) + "".join(executor.env_files)
        self.assertNotIn(REAL_KEY, everything)
        # sandbox 和 SIF 都删掉了
        self.assertEqual(os.listdir(os.path.join(self.out, "images")), [])
        self.assertFalse(any(os.scandir(os.path.join(self.out, "work"))))
        # agent 用 -P 启动，源码和 Python 只读绑定，输出目录可写
        agent_call = next(argv for argv in executor.calls if "repoaegis.agent" in argv)
        self.assertEqual(agent_call[-5:], ["/opt/repoaegis/python/bin/python3", "-P", "-B", "-m", "repoaegis.agent"])
        binds = [agent_call[i + 1] for i, word in enumerate(agent_call) if word == "--bind"]
        self.assertTrue(binds[0].endswith(":/opt/repoaegis/src:ro"))
        self.assertFalse(binds[3].endswith(":ro"))
        # 每批写元数据
        batch = [name for name in os.listdir(self.out) if name.startswith("batch-")]
        with open(os.path.join(self.out, batch[0]), encoding="utf-8") as file:
            meta = json.load(file)
        self.assertEqual(meta["repoaegis"]["commit"], "abc123def4567890")
        self.assertEqual(meta["dataset_revision"], "f" * 40)
        self.assertEqual(meta["python"], "3.14.4")

    def test_resume_skips_finished_runs(self):
        self.run_batch(self.config(repeats=1), FakeExecutor())
        executor = FakeExecutor()
        self.assertEqual(len(self.run_batch(self.config(repeats=2), executor)), 4)  # 只跑新增的第 2 次

    def test_budget_stops_new_runs(self):
        # 假轨迹一次约 0.000185 美元（实际价，高峰）；上限 0.0003：跑完 2 次就超了
        results = self.run_batch(self.config(budget_usd=0.0003, concurrency=1), FakeExecutor())
        self.assertEqual(len(results), 2)
        self.assertTrue(any("上限" in line for line in self.logs))
        # 再跑一次：已有结果的花费已经超了上限，什么都不跑
        self.assertEqual(self.run_batch(self.config(budget_usd=0.0003, concurrency=1), FakeExecutor()), [])

    def test_strategy_mismatch_is_flagged(self):
        results = self.run_batch(self.config(strategies=("mask_batched",), repeats=1),
                                 FakeExecutor(agent_strategy="keep_all"))
        self.assertTrue(all(r["status"] == "config_mismatch" for r in results))
        self.assertTrue(all(r["score"] is None for r in results))  # 配置不对就不评分

    def test_agent_failure_is_infra(self):
        results = self.run_batch(self.config(repeats=1, strategies=("keep_all",)), FakeExecutor(agent_rc=1))
        self.assertTrue(all(r["status"] == "infra_error" for r in results))
        results = self.run_batch(self.config(repeats=2, strategies=("keep_all",)), FakeExecutor(agent_timed_out=True))
        self.assertTrue(all(r["status"] == "agent_killed" for r in results))

    def test_stale_directory_set_aside(self):
        stale = os.path.join(self.out, "runs", "demo__demo-1__keep_all__r1")
        os.makedirs(stale)
        self.run_batch(self.config(repeats=1, strategies=("keep_all",)), FakeExecutor())
        self.assertEqual(len(os.listdir(os.path.join(self.out, "runs", "_stale"))), 1)

    def test_preflight_rejects_wrong_python(self):
        with self.assertRaisesRegex(ValueError, "3.14"):
            self.run_batch(self.config(), FakeExecutor(python_version="3.12.1"))

    def test_rescore_and_gold(self):
        self.run_batch(self.config(repeats=1, strategies=("keep_all",), score=False), FakeExecutor())
        self.assertTrue(all(r["score"] is None for r in self.results().values()))
        self.assertEqual(runner.rescore(self.config(), FakeExecutor(), log=self.logs.append,
                                        digest_of=lambda _: None), 2)
        self.assertTrue(all(r["score"]["resolved"] for r in self.results().values()))

        validated = runner.score_gold(self.config(), FakeExecutor(apply_rc=1), log=self.logs.append,
                                      digest_of=lambda _: None)
        self.assertEqual(validated["instances"], [])
        self.assertEqual(validated["counts"]["gold_checked"], 2)
        self.assertIn("标准答案评测不通过", validated["excluded"][0]["reason"])

    def test_describe_plan(self):
        text = runner.describe_plan(self.config(), dataset.load_manifest(self.manifest_path))
        self.assertIn("共 8 次运行", text)
        self.assertIn("apptainer exec --contain --cleanenv --pid", text)
        self.assertIn("OPENAI_API_KEY=sk-placeholder-for-key-proxy", text)


if __name__ == "__main__":
    unittest.main()
