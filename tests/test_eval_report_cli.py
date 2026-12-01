import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

from repoaegis.evaluation import cli, dataset, metrics, report

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_eval_fakes import GOLD, instance, manifest, trajectory  # noqa: E402

# 3 题、2 种做法、每种 2 次。解决情况和 test_eval_stats 里的手算例子一样
RESOLVED = {"keep_all": {1: [1, 0], 2: [1, 1], 3: [0, 0]}, "mask_batched": {1: [1, 1], 2: [1, 0], 3: [1, 0]}}


def result(strategy: str, number: int, repeat: int, resolved: bool) -> dict:
    measured = metrics.run_metrics(trajectory(strategy), patch=GOLD, gold_patch=GOLD)
    score = {"status": "resolved" if resolved else "unresolved", "resolved": resolved}
    return {"run_id": f"demo__demo-{number}__{strategy}__r{repeat}", "instance_id": f"demo__demo-{number}",
            "strategy": strategy, "repeat": repeat, "status": "done", "metrics": measured, "score": score,
            "failure": metrics.failure_labels(measured, score)}


def results() -> list[dict]:
    out = []
    for strategy, table in RESOLVED.items():
        for number, runs in table.items():
            for repeat, ok in enumerate(runs, 1):
                out.append(result(strategy, number, repeat, bool(ok)))
    out.append({"run_id": "x", "instance_id": "demo__demo-9", "strategy": "keep_all", "status": "infra_error"})
    return out


class ReportTest(unittest.TestCase):
    def test_build(self):
        data = report.build(results(), margin=0.03)
        self.assertEqual(data["excluded"], {"infra_error": 1})
        self.assertAlmostEqual(data["summary"]["keep_all"]["resolve"]["mean"], 0.5)
        self.assertEqual(data["summary"]["keep_all"]["pass_hat_k"][2], 1 / 3)  # 只有第 2 题两次都过
        row = data["comparisons"]["mask_batched"]["解决率"]
        self.assertAlmostEqual(row["mean_diff"], 1 / 6)
        self.assertAlmostEqual(row["population"]["se"], 1 / 3)
        self.assertIn("population", row["non_inferior"])
        cost = data["comparisons"]["mask_batched"]["花费（高峰价，美元）"]
        self.assertAlmostEqual(cost["mean_diff"], 0.0)  # 假轨迹两边一样
        plan = data["planning"]["mask_batched"]
        self.assertAlmostEqual(plan["omega2"], 1 / 3 - 0.25)

    def test_markdown(self):
        data = report.build(results())
        batch = {"started": "2026-12-01T00:00:00+00:00", "model": "deepseek-flash",
                 "model_version_documented": "DeepSeek-V4.1-Flash-1017", "dataset": "SWE-bench/SWE-bench",
                 "dataset_split": "dev", "dataset_revision": "f" * 40, "repoaegis": {"commit": "abc", "dirty": True},
                 "prices": {"source": "https://example", "checked": "2026-12-01"}}
        text = report.markdown(data, [batch])
        for heading in ("## 这些数从哪来", "## 各做法总表", "## 和基线 keep_all 逐题配对", "## 跑几次够"):
            self.assertIn(heading, text)
        self.assertIn("有未提交改动", text)
        self.assertIn("| mask_batched | 解决率 | 3 | +0.167 |", text)


class CliTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)

    def run_cli(self, *argv) -> tuple[int, str]:
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = cli.main(list(argv))
        return code, out.getvalue()

    def test_report(self):
        out_dir = self.dir.name
        for item in results():
            run_dir = os.path.join(out_dir, "runs", item["run_id"])
            os.makedirs(run_dir)
            dataset.write_json(os.path.join(run_dir, "result.json"), item)
        code, _ = self.run_cli("report", "--out-dir", out_dir)
        self.assertEqual(code, 0)
        with open(os.path.join(out_dir, "report.md"), encoding="utf-8") as file:
            self.assertIn("# 评测报告", file.read())
        with open(os.path.join(out_dir, "report.json"), encoding="utf-8") as file:
            self.assertIn("comparisons", json.load(file))

    def test_run_dry_run(self):
        manifest_path = os.path.join(self.dir.name, "manifest.json")
        dataset.write_json(manifest_path, manifest(instance(1)))
        config_path = os.path.join(self.dir.name, "run.json")
        dataset.write_json(config_path, {"manifest": manifest_path, "out_dir": self.dir.name, "python_dir": "/py",
                                         "budget_usd": 1, "strategies": ["keep_all", "source_reduction"]})
        code, text = self.run_cli("run", "--config", config_path, "--dry-run")
        self.assertEqual(code, 0)
        self.assertIn("共 2 次运行", text)

    def test_bad_config_reports_error(self):
        config_path = os.path.join(self.dir.name, "run.json")
        dataset.write_json(config_path, {"manifest": "m", "out_dir": "o", "python_dir": "p", "budget_usd": 0})
        code, text = self.run_cli("run", "--config", config_path)
        self.assertEqual(code, 1)
        self.assertIn("花费上限", text)

    def test_manifest_uses_fake_http(self):
        images = os.path.join(self.dir.name, "images.txt")
        with open(images, "w", encoding="utf-8") as file:
            file.write("demo__demo-1\n")
        row = {"instance_id": "demo__demo-1", "repo": "demo/demo", "base_commit": "0", "problem_statement": "T",
               "patch": GOLD}

        def fake_get(url):
            if url.startswith("https://huggingface.co/api/"):
                return {"sha": "abc"}
            return {"num_rows_total": 1, "rows": [{"row_idx": 0, "row": row, "truncated_cells": []}]}

        verified = os.path.join(self.dir.name, "verified.txt")
        with open(verified, "w", encoding="utf-8") as file:
            file.write("other__other-1\n")
        out = os.path.join(self.dir.name, "manifest.json")
        with mock.patch.object(dataset, "http_get_json", fake_get):
            code, text = self.run_cli("manifest", "--images", images, "--out", out, "--verified-ids", verified)
        self.assertEqual(code, 0, text)
        self.assertEqual(dataset.load_manifest(out)["counts"]["kept"], 1)


if __name__ == "__main__":
    unittest.main()
