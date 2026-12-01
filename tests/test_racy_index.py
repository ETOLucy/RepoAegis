"""同一秒里改成同样大小的文件，补丁和回退点都不能漏掉（git 的 "racy git" 问题）。

submit 和回退点为了省时间，会复制 agent 的暂存区（.git/index）来用：git 能沿用里面记下的文件状态，
不用把每个文件重新算一遍。git 判断"文件没改"靠的是大小和修改时间；修改时间只精确到秒时，
同一秒里改成同样大小的文件看起来就像没改。git 自己的兜底是：文件修改时间不早于索引文件本身的时间，
就重新读内容核对。复制索引时如果不保留索引文件的时间，这个兜底就失效了，改动会被当成没有。
2026-12-01 查出这个问题（回退相关的测试偶发失败、结局是"没有改动"），改用 shutil.copy2 保留时间。
"""

import os
import time

from repoaegis.snapshots import Snapshots
from repoaegis.tools.submit import Submit

from test_snapshots import GitRepoCase


class RacyIndexTest(GitRepoCase):
    def change_in_same_second_then_wait(self):
        """提交 a.py（x = 1）后，在同一秒里把它改成同样大小的 x = 2，再等到下一秒才去比较。"""
        for _ in range(20):
            self.write("a.py", "x = 1\n")
            self.git("add", "-A")
            self.git("commit", "-qm", "again", "--allow-empty")
            started = int(time.time())
            self.write("a.py", "x = 2\n")
            if int(time.time()) == started and int(os.stat(self.path("a.py")).st_mtime) == started:
                break
        else:
            self.skipTest("没能在同一秒里做完提交和修改")
        while int(time.time()) == started:
            time.sleep(0.05)
        return self.git("rev-parse", "HEAD").strip()

    def test_submit_patch_sees_same_second_change(self):
        base = self.change_in_same_second_then_wait()
        submit = Submit(self.root, base, os.path.join(self.tmp.name, "out"), lambda patch, report: [], env=self.env)
        patch, _ = submit._diff()
        self.assertIn(b"+x = 2", patch)

    def test_checkpoint_sees_same_second_change(self):
        base = self.change_in_same_second_then_wait()
        snapshots = Snapshots(self.root, env=self.env)
        base_tree = self.git("rev-parse", f"{base}^{{tree}}").strip()
        self.assertNotEqual(snapshots._current(), base_tree)
