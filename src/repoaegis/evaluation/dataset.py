"""题集清单：从 HuggingFace 取 SWE-bench 的题，排除不能用的，写成一份清单 JSON。

规则（依据 docs/调研/评测数据集与基线.md 第五节、docs/调研/评测设计.md 第一节）：

- 开发题集默认用 SWE-bench dev（约 225 题，有镜像的约 176 题）。数据集名、配置、切分都能换。
- 取题走 HuggingFace 的 datasets-server 接口（/rows，每页最多 100 行），不用 datasets 库，只用标准库。
  接口会把太长的单元格截断（返回里的 truncated_cells），也可能只给一部分行（partial），遇到就报错：
  补丁、评测脚本被截一半，后面评分会悄悄出错。
- 用任何 SWE 数据之前先拿 Verified 的编号核对、排除重叠（用户 2026-10-14 定）。dev 和 Verified 实测 0 重叠，
  这一步是防御性检查。Verified 的编号只在内存里比对，清单里只记重叠了几题，不写编号：
  Verified 的题号不进提示词、测试或调参依据。
- 没有镜像的题排除。哪些题有镜像由一个输入文件给出（之前查 Docker Hub 得到的名单），这里不去查。
- 清单记下数据集名、HF 提交号、取数日期和每题内容的哈希，以后换了数据版本能看出来。
  datasets-server 返回的内容不带提交号，提交号另从 HF 的数据集接口取，取数前后各取一次，
  两次不一致就报错（说明取数途中数据集更新了）。datasets-server 本身可能比最新提交晚，待验证。

字段名：新版数据集 SWE-bench/SWE-bench（2026-08 上传）每题带镜像名、评测脚本、日志解析器，
具体字段名没有核实，FIELD_CANDIDATES 里按顺序找，找不到镜像名时按 SWE-bench harness 的命名惯例拼一个（待验证）。
"""

import hashlib
import json
import time
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterable
from datetime import datetime, timezone

DATASET = "SWE-bench/SWE-bench"
CONFIG = "default"
SPLIT = "dev"
VERIFIED_DATASET = "SWE-bench/SWE-bench_Verified"
VERIFIED_SPLIT = "test"

ROWS_URL = "https://datasets-server.huggingface.co/rows"
INFO_URL = "https://huggingface.co/api/datasets/{name}"
PAGE = 100  # datasets-server /rows 一页最多 100 行
USER_AGENT = "repoaegis-eval"  # 通用的客户端名，不带个人信息
TIMEOUT_SECONDS = 60
RETRIES = 3

# 每题要用的字段 → 数据集里可能的字段名，按顺序找第一个有值的（待验证：新版数据集的实际字段名）
FIELD_CANDIDATES = {
    "image": ("image_name", "docker_image", "image"),
    "eval_script": ("eval_script",),
    "log_parser": ("log_parser",),
}
# 镜像名的命名惯例：swebench/sweb.eval.x86_64.<题号>，题号里的 "__" 换成 "_1776_"，全小写（按 SWE-bench harness，待验证）
IMAGE_TEMPLATE = "swebench/sweb.eval.x86_64.{key}:latest"
LIST_FIELDS = ("FAIL_TO_PASS", "PASS_TO_PASS")
KEEP_FIELDS = ("instance_id", "repo", "base_commit", "problem_statement", "patch", "test_patch", "version",
               "created_at", "environment_setup_commit", "issue_numbers")

GetJson = Callable[[str], dict]


class DatasetError(Exception):
    """取到的数据不能放心用：被截断、只给了一部分、取数途中数据集变了、缺字段。"""


def http_get_json(url: str) -> dict:
    """真正发请求的地方。测试里换成假的。临时错误重试几次。"""
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    for attempt in range(RETRIES + 1):
        try:
            with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
                return json.load(response)
        except OSError:
            if attempt == RETRIES:
                raise
            time.sleep(2 ** attempt)
    raise AssertionError("unreachable")


def rows_url(dataset: str, config: str, split: str, offset: int, length: int = PAGE) -> str:
    query = urllib.parse.urlencode({"dataset": dataset, "config": config, "split": split,
                                    "offset": offset, "length": length})
    return f"{ROWS_URL}?{query}"


def fetch_rows(dataset: str, config: str, split: str, get: GetJson = http_get_json) -> list[dict]:
    """一页一页取完整个切分。被截断或只给一部分就报错。"""
    rows, offset, total = [], 0, None
    while total is None or offset < total:
        page = get(rows_url(dataset, config, split, offset))
        if page.get("partial"):
            raise DatasetError(f"{dataset} 的 {split} 只返回了一部分行（partial），不能当完整题集用")
        total = page["num_rows_total"]
        items = page.get("rows") or []
        if not items:
            break
        for item in items:
            if item.get("truncated_cells"):
                raise DatasetError(f"第 {item.get('row_idx')} 行的这些字段被接口截断了：{item['truncated_cells']}")
            rows.append(item["row"])
        offset += len(items)
    if total is not None and len(rows) != total:
        raise DatasetError(f"{dataset} 的 {split} 应有 {total} 行，只取到 {len(rows)} 行")
    return rows


def fetch_revision(dataset: str, get: GetJson = http_get_json) -> str:
    """数据集在 HF 上当前的提交号。"""
    info = get(INFO_URL.format(name=urllib.parse.quote(dataset, safe="/")))
    sha = info.get("sha")
    if not sha:
        raise DatasetError(f"HF 没返回 {dataset} 的提交号")
    return sha


def fetch_instance_ids(dataset: str, config: str, split: str, get: GetJson = http_get_json) -> set[str]:
    return {row["instance_id"] for row in fetch_rows(dataset, config, split, get)}


def default_image(instance_id: str) -> str:
    return IMAGE_TEMPLATE.format(key=instance_id.replace("__", "_1776_").lower())


def _pick(row: dict, names: Iterable[str]):
    for name in names:
        if row.get(name):
            return row[name]
    return None


def _as_list(value) -> list[str]:
    # 老版数据集把测试清单存成 JSON 字符串，新版可能直接是列表
    if value is None:
        return []
    if isinstance(value, str):
        return list(json.loads(value)) if value.strip() else []
    return list(value)


def normalize(row: dict) -> dict:
    """一行原始数据 → 清单里的一题。只留后面用得到的字段。"""
    missing = [name for name in ("instance_id", "repo", "base_commit", "problem_statement", "patch") if not row.get(name)]
    if missing:
        raise DatasetError(f"{row.get('instance_id', '某一题')} 缺字段：{', '.join(missing)}")
    item = {name: row.get(name) for name in KEEP_FIELDS}
    for name in LIST_FIELDS:
        item[name] = _as_list(row.get(name))
    item["image"] = _pick(row, FIELD_CANDIDATES["image"]) or default_image(row["instance_id"])
    item["eval_script"] = _pick(row, FIELD_CANDIDATES["eval_script"])
    item["log_parser"] = _pick(row, FIELD_CANDIDATES["log_parser"])
    # 内容哈希：只看会影响运行和评分的字段，换了数据版本能逐题看出哪题变了
    item["content_sha256"] = hashlib.sha256(json.dumps(item, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    return item


def read_available(path: str) -> set[str]:
    """有镜像的名单：每行一个题号或镜像名，# 开头是注释。也接受 JSON 数组。"""
    with open(path, encoding="utf-8") as file:
        text = file.read()
    if text.lstrip().startswith("["):
        return {str(name).strip() for name in json.loads(text)}
    return {line.split("#", 1)[0].strip() for line in text.splitlines()} - {""}


def _image_names(image: str) -> set[str]:
    # 名单里的镜像名可能带也可能不带 :latest
    return {image, image.rsplit(":", 1)[0]} if ":" in image.rsplit("/", 1)[-1] else {image}


def build_manifest(rows: list[dict], verified_ids: set[str], available: set[str], *, dataset: str, config: str,
                   split: str, revision: str, fetched_at: str) -> dict:
    """过滤并写成清单。排除的题记原因；和 Verified 重叠的只记个数（见文件开头）。"""
    kept, excluded, overlap = [], [], 0
    for row in rows:
        if row.get("instance_id") in verified_ids:
            overlap += 1
            continue
        item = normalize(row)
        if item["instance_id"] not in available and not (_image_names(item["image"]) & available):
            excluded.append({"instance_id": item["instance_id"], "reason": "没有镜像"})
            continue
        kept.append(item)
    kept.sort(key=lambda item: item["instance_id"])
    return {
        "dataset": dataset, "config": config, "split": split, "revision": revision, "fetched_at": fetched_at,
        "source": ROWS_URL,
        "counts": {"total": len(rows), "verified_overlap": overlap, "no_image": len(excluded), "kept": len(kept)},
        "excluded": excluded,
        "instances": kept,
    }


def make_manifest(available_path: str, *, dataset: str = DATASET, config: str = CONFIG, split: str = SPLIT,
                  verified_ids: set[str] | None = None, verified_dataset: str = VERIFIED_DATASET,
                  verified_split: str = VERIFIED_SPLIT, get: GetJson | None = None,
                  today: Callable[[], str] | None = None) -> dict:
    """整套流程：取提交号 → 取题 → 再取一次提交号核对 → 取 Verified 编号 → 过滤。"""
    get = get or http_get_json
    revision = fetch_revision(dataset, get)
    rows = fetch_rows(dataset, config, split, get)
    if fetch_revision(dataset, get) != revision:
        raise DatasetError(f"取数途中 {dataset} 有了新提交，请重新生成清单")
    if verified_ids is None:
        verified_ids = fetch_instance_ids(verified_dataset, CONFIG, verified_split, get)
    if not verified_ids:
        raise DatasetError("Verified 的编号清单是空的，不能做重叠检查")
    fetched_at = (today or (lambda: datetime.now(timezone.utc).date().isoformat()))()
    return build_manifest(rows, verified_ids, read_available(available_path), dataset=dataset, config=config,
                          split=split, revision=revision, fetched_at=fetched_at)


def load_manifest(path: str) -> dict:
    with open(path, encoding="utf-8") as file:
        return json.load(file)


def write_json(path: str, data) -> None:
    with open(path, "w", encoding="utf-8") as file:
        json.dump(data, file, ensure_ascii=False, indent=2)
        file.write("\n")


def issue_content(instance: dict) -> dict:
    """一题 → agent 要的 content.json（issue、title、body）。

    SWE-bench 的 problem_statement 是 issue 标题和正文拼在一起，第一行是标题。
    issue 编号：数据集带 issue_numbers 就用第一个，否则填 0（题号里的数字是修复 PR 的编号，不是 issue）。
    hints_text（issue 下的讨论）不给，和 SWE-bench 的标准设置一致。
    """
    text = (instance.get("problem_statement") or "").strip("\n")
    title, _, body = text.partition("\n")
    numbers = instance.get("issue_numbers") or []
    return {"issue": int(numbers[0]) if numbers else 0, "title": title.strip(), "body": body.strip("\n")}
