import json
import os
import tempfile
import unittest
import urllib.parse

from repoaegis.evaluation import dataset


def raw_row(number: int, **extra) -> dict:
    row = {"instance_id": f"demo__demo-{number}", "repo": "demo/demo", "base_commit": "0" * 40,
           "problem_statement": "Title\nBody", "patch": "diff", "test_patch": "", "version": "1.0",
           "created_at": "2023", "FAIL_TO_PASS": json.dumps(["t::a"]), "PASS_TO_PASS": "[]",
           "hints_text": "discussion"}
    row.update(extra)
    return row


class FakeHF:
    """按网址回假的接口数据。rows 按 dataset 分；revisions 依次返回。"""

    def __init__(self, rows: dict[str, list[dict]], revisions=("r1", "r1"), truncated=(), partial=False):
        self.rows, self.revisions, self.truncated, self.partial = rows, list(revisions), truncated, partial
        self.urls = []

    def __call__(self, url: str) -> dict:
        self.urls.append(url)
        if url.startswith("https://huggingface.co/api/datasets/"):
            return {"sha": self.revisions.pop(0)}
        query = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))
        rows = self.rows[query["dataset"]]
        offset, length = int(query["offset"]), int(query["length"])
        page = rows[offset:offset + length]
        return {"num_rows_total": len(rows), "partial": self.partial,
                "rows": [{"row_idx": offset + i, "row": row,
                          "truncated_cells": ["patch"] if offset + i in self.truncated else []}
                         for i, row in enumerate(page)]}


class FetchRowsTest(unittest.TestCase):
    def test_pages_through_all_rows(self):
        rows = [raw_row(i) for i in range(250)]
        fake = FakeHF({"d": rows})
        self.assertEqual(dataset.fetch_rows("d", "default", "dev", fake), rows)
        self.assertEqual(len(fake.urls), 3)  # 每页 100 行

    def test_truncated_cell_is_an_error(self):
        with self.assertRaisesRegex(dataset.DatasetError, "截断"):
            dataset.fetch_rows("d", "default", "dev", FakeHF({"d": [raw_row(1), raw_row(2)]}, truncated=(1,)))

    def test_partial_dataset_is_an_error(self):
        with self.assertRaisesRegex(dataset.DatasetError, "partial"):
            dataset.fetch_rows("d", "default", "dev", FakeHF({"d": [raw_row(1)]}, partial=True))


class ManifestTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.images = os.path.join(self.dir.name, "images.txt")

    def write_images(self, text: str) -> None:
        with open(self.images, "w", encoding="utf-8") as file:
            file.write(text)

    def test_filters_overlap_and_missing_images(self):
        rows = [raw_row(1), raw_row(2), raw_row(3, image_name="example/three:latest"), raw_row(4)]
        # 第 1 题按题号有镜像；第 3 题按镜像名（名单里没写标签）有；第 2 题没有；第 4 题假装和 Verified 重叠
        self.write_images("# 有镜像的\ndemo__demo-1\nexample/three\n")
        fake = FakeHF({"SWE-bench/SWE-bench": rows, "V": [raw_row(4)]})
        result = dataset.make_manifest(self.images, verified_dataset="V", get=fake, today=lambda: "2026-12-01")
        self.assertEqual([item["instance_id"] for item in result["instances"]], ["demo__demo-1", "demo__demo-3"])
        self.assertEqual(result["counts"], {"total": 4, "verified_overlap": 1, "no_image": 1, "kept": 2})
        self.assertEqual(result["excluded"], [{"instance_id": "demo__demo-2", "reason": "没有镜像"}])
        # 和 Verified 重叠的只记个数，题号不写进清单
        self.assertNotIn("demo__demo-4", json.dumps(result))
        self.assertEqual(result["revision"], "r1")
        self.assertEqual(result["fetched_at"], "2026-12-01")

    def test_normalized_fields(self):
        item = dataset.normalize(raw_row(7))
        self.assertEqual(item["FAIL_TO_PASS"], ["t::a"])  # JSON 字符串转成列表
        self.assertEqual(item["PASS_TO_PASS"], [])
        self.assertEqual(item["image"], "swebench/sweb.eval.x86_64.demo_1776_demo-7:latest")
        self.assertNotIn("hints_text", item)  # issue 下的讨论不给 agent
        self.assertEqual(len(item["content_sha256"]), 64)

    def test_revision_change_during_fetch_is_an_error(self):
        self.write_images("demo__demo-1\n")
        fake = FakeHF({"SWE-bench/SWE-bench": [raw_row(1)]}, revisions=("r1", "r2"))
        with self.assertRaisesRegex(dataset.DatasetError, "新提交"):
            dataset.make_manifest(self.images, verified_ids={"x"}, get=fake)

    def test_empty_verified_list_is_refused(self):
        self.write_images("demo__demo-1\n")
        fake = FakeHF({"SWE-bench/SWE-bench": [raw_row(1)]})
        with self.assertRaisesRegex(dataset.DatasetError, "Verified"):
            dataset.make_manifest(self.images, verified_ids=set(), get=fake)

    def test_available_list_accepts_json(self):
        self.write_images('["a", " b "]')
        self.assertEqual(dataset.read_available(self.images), {"a", "b"})


class IssueContentTest(unittest.TestCase):
    def test_first_line_is_title(self):
        content = dataset.issue_content({"problem_statement": "Crash on empty input\n\nSteps:\n1. run\n"})
        self.assertEqual(content, {"issue": 0, "title": "Crash on empty input", "body": "Steps:\n1. run"})

    def test_issue_number_when_known(self):
        self.assertEqual(dataset.issue_content({"problem_statement": "T", "issue_numbers": ["12"]})["issue"], 12)


if __name__ == "__main__":
    unittest.main()
