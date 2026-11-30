import os
import sys
import unittest

from repoaegis.snapshots import REF_PREFIX, Snapshots
from repoaegis.tools.rewind import MAX_REASON_CHARS, MAX_REWINDS, MIN_SECONDS_LEFT, Rewind

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))  # 单独运行这个文件时也能找到 test_snapshots
from test_snapshots import GitRepoCase  # noqa: E402


class RewindTest(GitRepoCase):
    def setUp(self):
        super().setUp()
        self.snapshots = Snapshots(self.root, env=self.env)
        self.snapshots.save(2, 0)
        self.write("a.py", "x = 2\n")
        self.write("new.py", "n = 1\n")
        self.point = self.snapshots.save(6, 3)
        self.left = 3600.0
        self.rewind = Rewind(self.snapshots, time_left=lambda: self.left)

    def call(self, **args):
        return self.rewind.run({"checkpoint": 0, "reason": "the patch broke parsing", **args})

    def test_success_restores_files_and_describes_what_happened(self):
        result = self.call()
        self.assertFalse(result.error)
        details = result.details
        self.assertEqual((details["rewound"], details["checkpoint"], details["message_count"],
                          details["checkpoint_step"], details["files_match"]), (True, 0, 2, 0, True))
        self.assertEqual((details["rewinds_used"], details["rewinds_left"]), (1, MAX_REWINDS - 1))
        self.assertEqual(self.read("a.py"), "x = 1\n")
        self.assertFalse(os.path.exists(self.path("new.py")))
        message = details["message"]
        self.assertIn("You rewound to checkpoint 0.", message)
        self.assertIn("the patch broke parsing", message)
        self.assertIn("NOT undone: installed packages", message)
        self.assertIn(f"Rewinds left: {MAX_REWINDS - 1}.", message)
        self.assertNotIn("Warning", message)

    def test_bad_arguments_are_refused_and_not_counted(self):
        for args in ({"checkpoint": True}, {"checkpoint": -1}, {"checkpoint": "0"}, {"reason": "  "},
                     {"reason": "x" * (MAX_REASON_CHARS + 1)}, {"extra": 1}):
            result = self.call(**args)
            self.assertTrue(result.error, args)
            self.assertEqual(result.details, {"rewound": False, "refused": "arguments"})
        self.assertEqual(self.rewind.used, 0)
        self.assertEqual(self.read("a.py"), "x = 2\n")

    def test_at_most_three_rewinds(self):
        for _ in range(MAX_REWINDS):
            self.assertFalse(self.call(checkpoint=1).error)
        result = self.call(checkpoint=1)
        self.assertTrue(result.error)
        self.assertEqual(result.details["refused"], "limit")
        self.assertIn(f"already rewound {MAX_REWINDS} times", result.text)
        self.assertEqual(self.rewind.used, MAX_REWINDS)

    def test_no_rewind_when_less_than_ten_minutes_left(self):
        self.left = MIN_SECONDS_LEFT - 1
        result = self.call()
        self.assertEqual(result.details["refused"], "time")
        self.assertIn("minutes are left", result.text)
        self.assertEqual(self.read("a.py"), "x = 2\n")  # 文件没动
        self.left = MIN_SECONDS_LEFT
        self.assertFalse(self.call().error)

    def test_unknown_or_tampered_checkpoint_is_refused_and_not_counted(self):
        result = self.call(checkpoint=5)
        self.assertEqual(result.details["refused"], "checkpoint")
        self.assertIn("Checkpoints you can rewind to: 0, 1.", result.text)
        self.git("update-ref", REF_PREFIX + "0", self.point.commit)
        result = self.call()
        self.assertEqual(result.details["refused"], "checkpoint")
        self.assertIn("was changed after it was saved", result.text)
        self.assertEqual(self.rewind.used, 0)
        self.assertEqual(self.read("a.py"), "x = 2\n")


if __name__ == "__main__":
    unittest.main()
