import os
import sys
import tempfile
import unittest

from repoaegis.evaluation import scoring

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_eval_fakes import EVAL_LOG_FAIL, GOLD, FakeExecutor, instance  # noqa: E402


class ParserTest(unittest.TestCase):
    def test_pytest(self):
        log = ("PASSED tests/a.py::test_x\nFAILED tests/a.py::test_y - AssertionError\n"
               "ERROR tests/a.py::test_z\nXFAIL tests/a.py::test_w\nsome other line\nPASSED\n")
        self.assertEqual(scoring.parse_log_pytest(log), {"tests/a.py::test_x": "PASSED", "tests/a.py::test_y": "FAILED",
                                                         "tests/a.py::test_z": "ERROR", "tests/a.py::test_w": "XFAIL"})

    def test_pytest_options_keeps_last_path_part(self):
        log = "PASSED tests/a.py::test_read[/home/user/data/file.dcm]\nPASSED tests/a.py::test_b[x]\n"
        self.assertEqual(scoring.parse_log_pytest_options(log),
                         {"tests/a.py::test_read[/file.dcm]": "PASSED", "tests/a.py::test_b[x]": "PASSED"})

    def test_parser_by_repo_when_dataset_has_none(self):
        self.assertIs(scoring.find_parser(None, "pydicom/pydicom"), scoring.parse_log_pytest_options)
        self.assertIs(scoring.find_parser("swebench.harness.log_parsers.parse_log_pytest", "x/y"),
                      scoring.parse_log_pytest)

    def test_test_output_between_marks(self):
        log = f"noise\n{scoring.START_MARK}\nPASSED a\n{scoring.END_MARK}\nPASSED after\n"
        self.assertEqual(scoring.test_output(log).strip(), "PASSED a")
        self.assertIsNone(scoring.test_output("no marks"))


class GradeTest(unittest.TestCase):
    def test_all_pass(self):
        result = scoring.grade({"a": "PASSED", "b": "XFAIL"}, ["a"], ["b"])
        self.assertTrue(result["resolved"])
        self.assertEqual(result["status"], "resolved")

    def test_missing_test_counts_as_failure(self):
        result = scoring.grade({"a": "PASSED"}, ["a"], ["b"])
        self.assertFalse(result["resolved"])
        self.assertEqual(result["PASS_TO_PASS"]["failure"], ["b"])


class ApplyScriptTest(unittest.TestCase):
    def test_tries_three_commands_in_order(self):
        script = scoring.apply_script("/p.diff")
        positions = [script.index(command) for command in scoring.APPLY_COMMANDS]
        self.assertEqual(positions, sorted(positions))
        self.assertIn("patch --batch --fuzz=5 -p1 -i /p.diff", script)
        self.assertEqual(scoring.applied_with(f"{scoring.APPLIED_MARK}git apply --verbose\n"), "git apply --verbose")


class ScorePatchTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.sif = os.path.join(self.dir.name, "image.sif")
        self.work = os.path.join(self.dir.name, "work")

    def score(self, executor, patch=GOLD, item=None):
        return scoring.score_patch(item or instance(), patch, self.sif, self.work, apptainer="apptainer",
                                   executor=executor, eval_timeout=100)

    def test_resolved(self):
        executor = FakeExecutor()
        result = self.score(executor)
        self.assertTrue(result["resolved"], result)
        self.assertEqual(result["applied_with"], "git apply --verbose")
        self.assertFalse(os.path.exists(os.path.join(self.work, "sandbox")))  # 评完删掉
        eval_call = next(argv for argv in executor.calls if "eval.sh" in " ".join(argv))
        self.assertEqual(eval_call[eval_call.index("timeout"):eval_call.index("timeout") + 3],
                         ["timeout", "--kill-after=30", "100"])
        with open(os.path.join(self.work, "eval", "patch.diff"), encoding="utf-8") as file:
            self.assertEqual(file.read(), GOLD)

    def test_unresolved(self):
        result = self.score(FakeExecutor(eval_log=EVAL_LOG_FAIL))
        self.assertEqual(result["status"], "unresolved")
        self.assertEqual(result["FAIL_TO_PASS"]["failure"], ["tests/test_core.py::test_new"])

    def test_patch_apply_failed(self):
        executor = FakeExecutor(apply_rc=1)
        result = self.score(executor)
        self.assertEqual(result["status"], "patch_apply_failed")
        self.assertFalse(any("eval.sh" in " ".join(argv) for argv in executor.calls))  # 没打上就不跑测试

    def test_eval_timeout(self):
        self.assertEqual(self.score(FakeExecutor(eval_rc=124))["status"], "eval_timeout")
        self.assertEqual(self.score(FakeExecutor(eval_timed_out=True))["status"], "eval_timeout")

    def test_no_start_mark(self):
        self.assertEqual(self.score(FakeExecutor(eval_log="conda activate failed\n"))["status"], "eval_error")

    def test_empty_patch_needs_no_sandbox(self):
        executor = FakeExecutor()
        self.assertEqual(self.score(executor, patch="  \n")["status"], "empty_patch")
        self.assertEqual(executor.calls, [])

    def test_unknown_parser_without_swebench(self):
        try:
            import swebench  # noqa: F401
            self.skipTest("装了 swebench，会走它的解析器")
        except ImportError:
            pass
        result = self.score(FakeExecutor(), item=instance(log_parser="parse_log_unknown"))
        self.assertEqual(result["status"], "eval_error")

    def test_sandbox_build_failure_is_infra(self):
        self.assertEqual(self.score(FakeExecutor(build_rc=1))["status"], "infra_error")


if __name__ == "__main__":
    unittest.main()
