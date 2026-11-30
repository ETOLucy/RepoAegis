import os
import subprocess
import tempfile
import unittest

from repoaegis.snapshots import REF_PREFIX, CheckpointError, Snapshots


class GitRepoCase(unittest.TestCase):
    """在临时目录里建一个真的 git 仓库：a.py、忽略 *.log 的 .gitignore，提交一次。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = os.path.join(self.tmp.name, "repo")
        os.makedirs(self.root)
        self.env = {"PATH": os.environ["PATH"], "HOME": self.tmp.name}
        self.git("init", "-q")
        self.write("a.py", "x = 1\n")
        self.write(".gitignore", "*.log\n")
        self.git("add", "-A")
        self.git("commit", "-qm", "base")

    def tearDown(self):
        self.tmp.cleanup()

    def git(self, *args):
        return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
                              cwd=self.root, env=self.env, check=True, capture_output=True, text=True).stdout

    def path(self, rel):
        return os.path.join(self.root, rel)

    def write(self, rel, content):
        os.makedirs(os.path.dirname(self.path(rel)), exist_ok=True)
        with open(self.path(rel), "w", encoding="utf-8") as out:
            out.write(content)

    def read(self, rel):
        with open(self.path(rel), encoding="utf-8") as source:
            return source.read()


class SnapshotsTest(GitRepoCase):
    def setUp(self):
        super().setUp()
        self.snapshots = Snapshots(self.root, env=self.env)

    def files_in(self, point):
        return set(self.git("ls-tree", "-r", "--name-only", point.commit).split())

    # ---- 存 ----

    def test_first_save_is_point_0_and_unchanged_steps_are_skipped(self):
        first = self.snapshots.save(2, 0)
        self.assertEqual((first.number, first.message_count, first.step), (0, 2, 0))
        self.assertIsNone(self.snapshots.save(5, 1))  # 什么都没改
        self.write("a.py", "x = 2\n")
        second = self.snapshots.save(8, 2)
        self.assertEqual((second.number, second.message_count, second.step), (1, 8, 2))
        self.assertEqual(self.git("rev-parse", REF_PREFIX + "1").strip(), second.commit)
        self.assertEqual(self.snapshots.available(), [0, 1])

    def test_untracked_files_are_saved_ignored_files_are_not(self):
        self.write("new/b.py", "y = 1\n")
        self.write("debug.log", "noise\n")
        point = self.snapshots.save(2, 0)
        self.assertEqual(self.files_in(point), {".gitignore", "a.py", "new/b.py"})
        # 只有被忽略的文件变了，不算变化
        self.write("other.log", "more noise\n")
        self.assertIsNone(self.snapshots.save(3, 1))

    def test_force_added_ignored_file_is_saved_like_submit(self):
        self.write("keep.log", "wanted\n")
        self.git("add", "-f", "keep.log")
        self.assertIn("keep.log", self.files_in(self.snapshots.save(2, 0)))

    def test_saving_leaves_worktree_index_and_head_alone(self):
        self.write("a.py", "x = 2\n")
        self.write("new.py", "z = 1\n")
        self.git("add", "a.py")  # agent 自己暂存了一部分
        before = (self.git("status", "--porcelain"), self.git("rev-parse", "HEAD"), self.git("diff", "--cached"))
        self.snapshots.save(2, 0)
        after = (self.git("status", "--porcelain"), self.git("rev-parse", "HEAD"), self.git("diff", "--cached"))
        self.assertEqual(before, after)
        self.assertNotIn("refs/repoaegis", self.git("log", "--oneline", "HEAD"))

    def test_git_hooks_do_not_run(self):
        # update-ref 会触发 reference-transaction 钩子；agent 能写 .git/hooks，主程序不能替它执行
        hook = self.path(".git/hooks/reference-transaction")
        marker = os.path.join(self.tmp.name, "hook-ran")
        with open(hook, "w", encoding="utf-8") as out:
            out.write(f"#!/bin/sh\ntouch {marker}\n")
        os.chmod(hook, 0o755)
        self.snapshots.save(2, 0)
        self.assertFalse(os.path.exists(marker))

    # ---- 退 ----

    def test_restore_deletes_new_files_restores_changed_and_keeps_ignored(self):
        self.snapshots.save(2, 0)
        self.write("pkg/deep/new.py", "n = 1\n")
        self.write("build.log", "keep me\n")
        os.remove(self.path("a.py"))  # 删掉的文件也要回来
        self.snapshots.save(5, 1)
        point, files_match = self.snapshots.restore(0)
        self.assertEqual(point.number, 0)
        self.assertTrue(files_match)
        self.assertEqual(self.read("a.py"), "x = 1\n")
        self.assertFalse(os.path.exists(self.path("pkg")))  # 新建的文件连同空目录一起删掉
        self.assertEqual(self.read("build.log"), "keep me\n")  # 被忽略的不动
        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_later_points_are_dropped_and_numbers_keep_growing(self):
        self.snapshots.save(2, 0)
        self.write("a.py", "x = 2\n")
        self.snapshots.save(4, 1)
        self.write("a.py", "x = 3\n")
        self.snapshots.save(6, 2)
        self.snapshots.restore(1)
        self.assertEqual(self.read("a.py"), "x = 2\n")
        self.assertEqual(self.snapshots.available(), [0, 1])
        with self.assertRaisesRegex(CheckpointError, "already rewound away from"):
            self.snapshots.check(2)
        with self.assertRaisesRegex(CheckpointError, "there is no checkpoint 9"):
            self.snapshots.check(9)
        # 退回去以后文件和 1 号一样，不存；改了再存，编号接着往后
        self.assertIsNone(self.snapshots.save(7, 3))
        self.write("a.py", "x = 4\n")
        self.assertEqual(self.snapshots.save(9, 4).number, 3)

    def test_file_ignored_later_is_still_restored(self):
        # 点里有 out.txt；后来 agent 把它加进 .gitignore 又改了它。退回去要恢复成点里的内容（2026-12-01 实测过）
        self.write("out.txt", "original\n")
        self.snapshots.save(2, 0)
        self.write(".gitignore", "*.log\nout.txt\n")
        self.write("out.txt", "changed\n")
        self.snapshots.save(4, 1)
        _, files_match = self.snapshots.restore(0)
        self.assertTrue(files_match)
        self.assertEqual(self.read("out.txt"), "original\n")
        self.assertEqual(self.read(".gitignore"), "*.log\n")

    def test_changed_ref_is_refused_and_files_are_left_alone(self):
        self.snapshots.save(2, 0)
        self.write("a.py", "x = 2\n")
        point = self.snapshots.save(4, 1)
        self.git("update-ref", REF_PREFIX + "0", point.commit)  # agent 把 0 号指向了别处
        with self.assertRaisesRegex(CheckpointError, "was changed after it was saved"):
            self.snapshots.restore(0)
        self.assertEqual(self.read("a.py"), "x = 2\n")
        self.git("update-ref", "-d", REF_PREFIX + "1")
        with self.assertRaisesRegex(CheckpointError, "was deleted after it was saved"):
            self.snapshots.restore(1)

    def test_floor_blocks_earlier_points_and_forced_save_gives_a_new_one(self):
        self.snapshots.save(2, 0)
        self.snapshots.set_floor()
        with self.assertRaisesRegex(CheckpointError, "before your submission was sent back"):
            self.snapshots.check(0)
        forced = self.snapshots.save(9, 3, force=True)  # 文件没变也存
        self.assertEqual(forced.number, 1)
        self.assertEqual(self.snapshots.available(), [1])

    def test_remembered_state_comes_back_on_restore(self):
        state = {"value": "at 0"}
        snapshots = Snapshots(self.root, env=self.env, remember=lambda: state["value"],
                              restore=lambda value: state.update(value=value))
        snapshots.save(2, 0)
        state["value"] = "at 1"
        self.write("a.py", "x = 2\n")
        snapshots.save(4, 1)
        snapshots.restore(0)
        self.assertEqual(state["value"], "at 0")


if __name__ == "__main__":
    unittest.main()
