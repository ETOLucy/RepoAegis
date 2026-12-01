import json
import os
import sys
import unittest

from repoaegis.evaluation import metrics

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_eval_fakes import GOLD, usage  # noqa: E402

PEAK = "2026-12-01T02:00:00+00:00"  # 星期二 UTC 02:00，高峰
OFFPEAK = "2026-12-01T05:00:00+00:00"  # 星期二 UTC 05:00，错峰
SATURDAY = "2026-12-05T02:00:00+00:00"  # 星期六，全天错峰


def call(call_id, name, **args):
    return {"id": call_id, "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}


def model_call(step, start, calls, use=None, finish="tool_calls"):
    event = {"type": "model_call", "step": step, "start": start,
             "response": {"role": "assistant", "content": "", **({"tool_calls": calls} if calls else {})},
             "finish_reason": finish}
    if use:
        event["usage"] = use
    return event


def tool_call(step, c, text="", error=False, details=None):
    return {"type": "tool_call", "step": step, "call_id": c["id"], "name": c["function"]["name"],
            "arguments": c["function"]["arguments"], "text": text, "error": error, "details": details or {}}


def sample() -> list[dict]:
    c1 = call("c1", "str_replace_editor", command="view", path="/testbed/pkg/a.py")
    c2 = call("c2", "bash", command="cat pkg/b.py | head -5")
    c3 = call("c3", "str_replace_editor", command="str_replace", path="/testbed/pkg/a.py", old_str="a", new_str="(")
    c4 = call("c4", "bash", command="sed -n 1,5p /testbed/pkg/a.py")
    c5 = call("c5", "bash", command="cat /repoaegis/output/context/c1.txt")
    return [
        {"type": "run_start", "time": PEAK, "model": "deepseek-flash", "context": {"strategy": "mask_batched"},
         "model_parameters": {"reasoning_effort": "high"}},
        model_call(1, PEAK, [c1], usage(1000, 800, 100)),
        tool_call(1, c1, "a" * 50),
        model_call(2, OFFPEAK, [c2, c3], usage(2000, 1500, 50)),
        tool_call(2, c2, "b" * 10),
        tool_call(2, c3, "Error", error=True, details={"lint_errors": ["1:1: E999 SyntaxError"], "reverted": True}),
        {"type": "context_edit", "time": SATURDAY, "step": 3, "strategy": "mask_batched", "chars_removed": 40,
         "masked": [{"tool_call_id": "c1", "tool": "str_replace_editor", "chars": 50,
                     "saved_to": "/repoaegis/output/context/c1.txt"}]},
        model_call(3, SATURDAY, [c4, c5], usage(10, 0, 1)),
        tool_call(3, c4, "a"),
        tool_call(3, c5, "a" * 50),
        {"type": "review", "round": 1, "start": "2026-12-01T02:10:00+00:00", "usage": usage(100, 0, 10),
         "sent_back": True, "verdict": "revise"},
        {"type": "rewind", "time": SATURDAY, "step": 3, "checkpoint": 0},
        model_call(4, SATURDAY, [], None, finish="length"),
        {"type": "run_end", "time": SATURDAY, "outcome": "submitted", "reason": "", "report": ""},
    ]


class MetricsTest(unittest.TestCase):
    def setUp(self):
        self.m = metrics.run_metrics(sample(), patch=GOLD, gold_patch=GOLD)

    def test_tokens_and_hit_rate(self):
        self.assertEqual(self.m["tokens"]["hit"], 2300)
        self.assertEqual(self.m["tokens"]["miss"], 810)  # 含审查的 100
        self.assertEqual(self.m["tokens"]["output"], 161)
        self.assertAlmostEqual(self.m["tokens"]["hit_rate"], 2300 / 3110)
        self.assertEqual(self.m["tokens_by_source"]["review"], {"hit": 0, "miss": 100, "output": 10})
        self.assertEqual(self.m["input_per_call"], [1000, 2000, 10])

    def test_bill_by_period(self):
        # 手算（美元/百万 token）：
        # 第 1 次 高峰：800×0.006 + 200×0.30 + 100×1.2 = 184.8
        # 第 2 次 错峰：1500×0.003 + 500×0.15 + 50×0.6 = 109.5（按高峰 219）
        # 第 3 次 星期六错峰：10×0.15 + 1×0.6 = 2.1（按高峰 4.2）
        # 审查 高峰：100×0.30 + 10×1.2 = 42（按错峰 21）
        self.assertAlmostEqual(self.m["cost"]["actual"], 338.4e-6)
        self.assertAlmostEqual(self.m["cost"]["peak"], 450e-6)
        self.assertAlmostEqual(self.m["cost"]["offpeak"], 225e-6)

    def test_holiday_is_offpeak(self):
        self.assertTrue(metrics.is_peak(PEAK))
        self.assertFalse(metrics.is_peak(PEAK, holidays=frozenset({"2026-12-01"})))

    def test_memory_usage_is_billed(self):
        m = metrics.run_metrics(sample(), memory_ops={"usage": usage(100, 0, 0)})
        self.assertEqual(m["tokens_by_source"]["memory"]["miss"], 100)
        self.assertAlmostEqual(m["cost"]["offpeak"], 225e-6 + 15e-6)

    def test_unknown_model_has_no_cost(self):
        events = sample()
        events[0]["model"] = "other"
        self.assertIsNone(metrics.run_metrics(events)["cost"]["peak"])

    def test_rereads(self):
        self.assertEqual(self.m["rereads"], {"masked": 1, "after_mask": 1, "saved_output_reads": 1, "any": 1})

    def test_counts(self):
        self.assertEqual(self.m["outcome"], "submitted")
        self.assertEqual(self.m["context"], "mask_batched")
        self.assertEqual(self.m["model_calls"], 4)
        self.assertEqual(self.m["rewinds"], 1)
        self.assertEqual(self.m["review_sent_back"], 1)
        self.assertEqual(self.m["model_truncated"], 1)
        self.assertEqual(self.m["tests_run"], 0)
        self.assertEqual(self.m["edits"], {"total": 1, "failed": 1, "lint_reverted": 1, "syntax_reverted": 1,
                                           "failure_rate": 1.0})
        self.assertEqual(self.m["context_edits"], 1)
        self.assertEqual(self.m["tool_output_lengths"]["bash"]["count"], 3)
        self.assertEqual(self.m["tool_output_lengths"]["str_replace_editor"]["max"], 50)

    def test_failure_labels(self):
        labels = metrics.failure_labels(self.m, {"status": "unresolved", "resolved": False})
        self.assertEqual(labels["labels"], ["model_truncated", "tests_not_run", "syntax_error", "edit_failed",
                                            "review_sent_back", "rewound"])
        self.assertTrue(labels["needs_human"])  # 交了卷、没解决、没有决定性的原因

    def test_decisive_label_needs_no_human(self):
        labels = metrics.failure_labels(self.m, {"status": "patch_apply_failed", "resolved": False})
        self.assertIn("patch_apply_failed", labels["labels"])
        self.assertFalse(labels["needs_human"])

    def test_truncated_last_line_is_skipped(self):
        import tempfile
        with tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False, encoding="utf-8") as file:
            file.write(json.dumps({"type": "run_start"}) + "\n" + '{"type": "model_')
        self.addCleanup(os.remove, file.name)
        events, bad = metrics.read_trajectory(file.name)
        self.assertEqual((len(events), bad), (1, 1))
        self.assertEqual(metrics.run_metrics(events)["outcome"], "unfinished")


class PatchTest(unittest.TestCase):
    def test_compare_with_gold(self):
        mine = GOLD + ("diff --git a/tests/test_core.py b/tests/test_core.py\n--- a/tests/test_core.py\n"
                       "+++ b/tests/test_core.py\n@@ -1 +1,2 @@\n x\n+y\n"
                       "diff --git a/pkg/other.py b/pkg/other.py\n--- a/pkg/other.py\n+++ b/pkg/other.py\n"
                       "@@ -1 +1 @@\n-a\n+b\n")
        result = metrics.compare_with_gold(mine, GOLD)
        self.assertEqual(result["files"], 3)
        self.assertEqual((result["added"], result["removed"]), (3, 2))
        self.assertEqual(result["test_files"], ["tests/test_core.py"])
        self.assertTrue(result["touched_all_gold"])
        self.assertEqual(result["extra_files"], ["pkg/other.py"])

    def test_wrong_files_label(self):
        other = "diff --git a/pkg/x.py b/pkg/x.py\n--- a/pkg/x.py\n+++ b/pkg/x.py\n@@ -1 +1 @@\n-a\n+b\n"
        m = metrics.run_metrics(sample(), patch=other, gold_patch=GOLD)
        self.assertFalse(m["patch"]["touched_any_gold"])
        self.assertIn("wrong_files", metrics.failure_labels(m, {"status": "unresolved"})["labels"])


def steps(*specs):
    """每个 spec 是 (命令, 输出, 是否报错)，或 None 表示这一步没调工具。"""
    events = []
    for i, spec in enumerate(specs, 1):
        if spec is None:
            events.append(model_call(i, PEAK, []))
            continue
        command, text, error = spec
        c = call(f"s{i}", "bash", command=command)
        events += [model_call(i, PEAK, [c]), tool_call(i, c, text, error)]
    return events


class StuckTest(unittest.TestCase):
    def test_same_action_same_result_four_times(self):
        result = metrics.stuck(steps(*[("ls", "x", False)] * 5))  # 连续 5 次只算一段
        self.assertEqual(result["repeat_same_result"], 1)
        self.assertEqual(metrics.stuck(steps(*[("ls", "x", False)] * 3))["repeat_same_result"], 0)

    def test_same_action_error_three_times(self):
        self.assertEqual(metrics.stuck(steps(*[("make", "e", True)] * 3))["repeat_error"], 1)

    def test_no_tool_three_times(self):
        self.assertEqual(metrics.stuck(steps(None, None, None))["no_tool"], 1)
        self.assertEqual(metrics.stuck(steps(None, None, ("ls", "", False), None))["no_tool"], 0)

    def test_alternating_six(self):
        a, b = ("ls", "x", False), ("pwd", "y", False)
        self.assertEqual(metrics.stuck(steps(a, b, a, b, a, b))["alternating"], 1)
        self.assertEqual(metrics.stuck(steps(a, b, a, b, a))["alternating"], 0)

    def test_bash_output_file_numbers_ignored(self):
        specs = [("ls", f"saved to bash-{i}.txt", False) for i in range(4)]
        self.assertEqual(metrics.stuck(steps(*specs))["repeat_same_result"], 1)


class FilesReadTest(unittest.TestCase):
    def test_bash_guesses(self):
        def read(command):
            return metrics.files_read({"name": "bash", "arguments": json.dumps({"command": command})})
        self.assertEqual(read("cat a.py && sed -n '1,9p' /testbed/pkg/b.py"), {"a.py", "pkg/b.py"})
        self.assertEqual(read("grep -n foo a.py"), set())  # 搜索不算读文件
        self.assertEqual(read("head -20 src/x.txt | nl"), {"src/x.txt"})


if __name__ == "__main__":
    unittest.main()
