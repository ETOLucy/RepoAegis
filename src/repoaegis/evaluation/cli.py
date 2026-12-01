"""命令行：python -m repoaegis.evaluation <子命令>。

  manifest  生成题集清单（要联网读 HuggingFace，不调模型）
  run       按配置文件跑一批（调模型、花钱）；加 --dry-run 只列出计划和第一次运行的命令
  score     给还没评分的运行补评分；加 --gold 用标准答案验证评测本身（不调模型），并写出验证后的清单
  report    汇总成 Markdown 报告和 summary.json

run 和 score 读同一个 JSON 配置文件，字段见 runner.RunConfig，例子见 docs/评测.md。
"""

import argparse
import json
import os
import sys

from repoaegis.evaluation import dataset, report, runner
from repoaegis.evaluation.sandbox import SubprocessExecutor


def _log(text: str) -> None:
    print(text, flush=True)


def cmd_manifest(args) -> int:
    verified = dataset.read_available(args.verified_ids) if args.verified_ids else None
    manifest = dataset.make_manifest(args.images, dataset=args.dataset, config=args.config, split=args.split,
                                     verified_ids=verified)
    dataset.write_json(args.out, manifest)
    counts = manifest["counts"]
    _log(f"清单写到 {args.out}：共 {counts['total']} 题，和 Verified 重叠 {counts['verified_overlap']} 题，"
         f"没有镜像 {counts['no_image']} 题，留下 {counts['kept']} 题；提交号 {manifest['revision']}")
    return 0


def cmd_run(args) -> int:
    config = runner.load_config(args.config)
    if args.dry_run:
        _log(runner.describe_plan(config, dataset.load_manifest(config.manifest)))
        return 0
    runner.run_batch(config, SubprocessExecutor(), log=_log)
    return 0


def cmd_score(args) -> int:
    config = runner.load_config(args.config)
    if args.gold:
        validated = runner.score_gold(config, SubprocessExecutor(), log=_log)
        out = args.out or os.path.join(config.out_dir, "manifest.gold-validated.json")
        dataset.write_json(out, validated)
        _log(f"验证后的清单写到 {out}：留下 {validated['counts']['kept']} 题")
        return 0
    count = runner.rescore(config, SubprocessExecutor(), log=_log)
    _log(f"补评了 {count} 次运行")
    return 0


def cmd_report(args) -> int:
    results = report.load_results(os.path.join(args.out_dir, "runs"))
    data = report.build(results, baseline=args.baseline, margin=args.margin)
    text = report.markdown(data, report.load_batches(args.out_dir))
    path = args.out or os.path.join(args.out_dir, "report.md")
    with open(path, "w", encoding="utf-8") as file:
        file.write(text)
    with open(os.path.splitext(path)[0] + ".json", "w", encoding="utf-8") as file:
        json.dump(data, file, ensure_ascii=False, indent=2)
    _log(f"报告写到 {path}")
    return 0


def parser() -> argparse.ArgumentParser:
    top = argparse.ArgumentParser(prog="python -m repoaegis.evaluation", description="RepoAegis 评测工具")
    sub = top.add_subparsers(dest="command", required=True)

    p = sub.add_parser("manifest", help="生成题集清单")
    p.add_argument("--images", required=True, help="有镜像的名单文件：每行一个题号或镜像名")
    p.add_argument("--out", required=True, help="清单写到哪")
    p.add_argument("--dataset", default=dataset.DATASET)
    p.add_argument("--config", default=dataset.CONFIG)
    p.add_argument("--split", default=dataset.SPLIT)
    p.add_argument("--verified-ids", help="Verified 编号清单文件；不给就从 HF 取")
    p.set_defaults(func=cmd_manifest)

    p = sub.add_parser("run", help="按配置跑一批")
    p.add_argument("--config", required=True, help="JSON 配置文件")
    p.add_argument("--dry-run", action="store_true", help="只列出计划和命令，不执行")
    p.set_defaults(func=cmd_run)

    p = sub.add_parser("score", help="补评分，或用标准答案验证评测")
    p.add_argument("--config", required=True)
    p.add_argument("--gold", action="store_true", help="用标准答案补丁评每一题，写出验证后的清单")
    p.add_argument("--out", help="--gold 时验证后的清单写到哪")
    p.set_defaults(func=cmd_score)

    p = sub.add_parser("report", help="汇总报告")
    p.add_argument("--out-dir", required=True, help="run 配置里的 out_dir")
    p.add_argument("--baseline", default="keep_all", help="配对比较的基线做法")
    p.add_argument("--margin", type=float, default=0.03, help="解决率非劣效的容差（默认 0.03 是暂填的，待用户定）")
    p.add_argument("--out", help="报告写到哪，默认 out_dir/report.md")
    p.set_defaults(func=cmd_report)
    return top


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        return args.func(args)
    except (ValueError, LookupError, dataset.DatasetError, OSError) as exc:
        print(f"出错：{type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
