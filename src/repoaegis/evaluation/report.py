"""把一批运行汇总成表格和一份 Markdown 报告。

读 runs/*/result.json，按上下文做法分组：
- 每种做法一张总表：解决率（带区间）、pass^k、花费、token、命中率、步数、结局分布、编辑失败率、兜圈子、
  回退、审查打回、遮蔽后重读、失败题的花费、自动失败标签。
- 每种做法和基线（默认 keep_all）逐题配对：解决率、花费、输入 token、模型调用次数的差和区间，两种口径都给；
  解决率另做非劣效判断（容差是参数，用户还没定）。
- 跑几次够：用这批数据估出的 σ²、ω² 代回式 9、式 10，算分辨 2 个点、5 个点要跑几次，和现在能分辨多大差距。
- 环境故障、配置对不上的运行单列，不进统计。

报告开头抄每批的元数据（batch-*.json），看得出这些数是哪个模型、哪个提交、哪份数据跑出来的。
"""

import glob
import json
import os
from collections import Counter
from statistics import fmean

from repoaegis.evaluation import stats
from repoaegis.evaluation.metrics import FAILURE_LABELS
from repoaegis.evaluation.runner import DONE

COMPARED = (  # (名字, 从 result 取值, 越高越好吗, 显示格式)
    ("解决率", lambda r: 1.0 if (r.get("score") or {}).get("resolved") else 0.0, True, "{:+.3f}"),
    ("花费（高峰价，美元）", lambda r: r["metrics"]["cost"]["peak"] or 0.0, False, "{:+.4f}"),
    ("输入 token", lambda r: r["metrics"]["tokens"]["input"], False, "{:+,.0f}"),
    ("未命中输入 token", lambda r: r["metrics"]["tokens"]["miss"], False, "{:+,.0f}"),
    ("模型调用次数", lambda r: r["metrics"]["model_calls"], False, "{:+.1f}"),
)
DELTAS = (0.02, 0.05)


def load_results(runs_dir: str) -> list[dict]:
    results = []
    for path in sorted(glob.glob(os.path.join(runs_dir, "*", "result.json"))):
        with open(path, encoding="utf-8") as file:
            results.append(json.load(file))
    return results


def load_batches(out_dir: str) -> list[dict]:
    batches = []
    for path in sorted(glob.glob(os.path.join(out_dir, "batch-*.json"))):
        with open(path, encoding="utf-8") as file:
            batches.append(json.load(file))
    return batches


def usable(results: list[dict]) -> list[dict]:
    """进统计的运行：agent 跑完了而且评过分。"""
    return [r for r in results if r.get("status") == DONE and r.get("score") is not None]


def by_question(results: list[dict], value) -> dict[str, list[float]]:
    grouped: dict[str, list[float]] = {}
    for result in results:
        grouped.setdefault(result["instance_id"], []).append(float(value(result)))
    return grouped


def _mean(values) -> float | None:
    values = [v for v in values if v is not None]
    return fmean(values) if values else None


def summarize(results: list[dict]) -> dict:
    """一种做法的总表。"""
    resolved = by_question(results, COMPARED[0][1])
    counts = Counter(len(runs) for runs in resolved.values())
    k_min = min(counts) if counts else 0
    tokens = [r["metrics"]["tokens"] for r in results]
    hit, total = sum(t["hit"] for t in tokens), sum(t["input"] for t in tokens)
    edits = [r["metrics"]["edits"] for r in results]
    edit_total = sum(e["total"] for e in edits)
    rereads = [r["metrics"]["rereads"] for r in results]
    masked = sum(x["masked"] for x in rereads)
    failed = [r for r in results if not r["score"].get("resolved")]
    labels = Counter(label for r in results for label in (r.get("failure") or {}).get("labels", []))
    return {
        "runs": len(results), "questions": len(resolved),
        "resolve": stats.mean_ci(resolved),
        "pass_hat_k": {k: _mean(stats.pass_hat_k(len(runs), int(sum(runs)), k) for runs in resolved.values())
                       for k in range(1, k_min + 1)},
        "cost": {period: _mean(r["metrics"]["cost"][period] for r in results)
                 for period in ("actual", "peak", "offpeak")},
        "cost_failed_peak": _mean(r["metrics"]["cost"]["peak"] for r in failed),
        "tokens": {key: _mean(t[key] for t in tokens) for key in ("hit", "miss", "output", "reasoning", "input")},
        "hit_rate": hit / total if total else None,
        "model_calls": _mean(r["metrics"]["model_calls"] for r in results),
        "outcomes": dict(Counter(r["metrics"]["outcome"] for r in results)),
        "empty_patch_rate": _mean(1.0 if r["metrics"]["empty_patch"] else 0.0 for r in results),
        "edit_failure_rate": sum(e["failed"] for e in edits) / edit_total if edit_total else None,
        "stuck_rate": _mean(1.0 if r["metrics"]["stuck"]["total"] else 0.0 for r in results),
        "rewinds": _mean(r["metrics"]["rewinds"] for r in results),
        "review_sent_back_rate": _mean(1.0 if r["metrics"]["review_sent_back"] else 0.0 for r in results),
        "masked": masked,
        "reread_after_mask_rate": sum(x["after_mask"] for x in rereads) / masked if masked else None,
        "saved_output_reads": sum(x["saved_output_reads"] for x in rereads),
        "rereads_any": _mean(x["any"] for x in rereads),
        "labels": dict(labels.most_common()),
        "needs_human": sum(1 for r in results if (r.get("failure") or {}).get("needs_human")),
    }


def compare(base: list[dict], other: list[dict], margin: float) -> dict:
    """other − base，逐题配对。"""
    rows = {}
    for name, value, higher_better, _ in COMPARED:
        result = stats.paired(by_question(base, value), by_question(other, value))
        if name == "解决率" and "population" in result:
            result["non_inferior"] = {
                scope: stats.non_inferior(result["mean_diff"], result[scope]["se"], margin, higher_better)
                for scope in ("population", "fixed") if scope in result}
        rows[name] = result
    return rows


def planning(comparison: dict) -> dict | None:
    """用解决率配对结果里估出的 σ²、ω² 算跑几次够（式 9、式 10）。每题至少跑 2 次才估得出。"""
    row = comparison.get("解决率") or {}
    if "sigma2_a" not in row:
        return None
    n, sa, sb, omega2 = row["n"], row["sigma2_a"], row["sigma2_b"], row.get("omega2", 0.0)
    return {
        "n": n, "sigma2_a": sa, "sigma2_b": sb, "omega2": omega2,
        "repeats_fixed": {d: stats.required_repeats(n, d, sa, sb) for d in DELTAS},
        "repeats_population": {d: stats.required_repeats(n, d, sa, sb, omega2) for d in DELTAS},
        "detectable_now_fixed": stats.min_detectable(n, sa, sb, 0.0, row["k_a"], row["k_b"]),
        "detectable_now_population": stats.min_detectable(n, sa, sb, omega2, row["k_a"], row["k_b"]),
    }


def build(results: list[dict], baseline: str = "keep_all", margin: float = 0.03) -> dict:
    good = usable(results)
    strategies = sorted({r["strategy"] for r in good}, key=lambda s: (s != baseline, s))
    groups = {s: [r for r in good if r["strategy"] == s] for s in strategies}
    summary = {s: summarize(groups[s]) for s in strategies}
    comparisons, plans = {}, {}
    if baseline in groups:
        for s in strategies:
            if s != baseline:
                comparisons[s] = compare(groups[baseline], groups[s], margin)
                plans[s] = planning(comparisons[s])
    kept = {id(r) for r in good}
    # 评分前就停下的（status 是 done 但没评分）也算在不进统计里，单独标出来
    excluded = Counter(r.get("status") if r.get("status") != DONE else "done_unscored"
                       for r in results if id(r) not in kept)
    return {"baseline": baseline, "margin": margin, "summary": summary, "comparisons": comparisons,
            "planning": plans, "excluded": dict(excluded), "total_runs": len(results)}


# ---- Markdown ----

def _f(value, pattern="{:.3f}") -> str:
    if value is None:
        return "—"
    if isinstance(value, float) and value == float("inf"):
        return "做不到"
    return pattern.format(value)


def _ci(ci, pattern="{:.3f}") -> str:
    return f"[{_f(ci[0], pattern)}, {_f(ci[1], pattern)}]" if ci else "—"


def markdown(data: dict, batches: list[dict]) -> str:
    out = ["# 评测报告", ""]
    if batches:
        out += ["## 这些数从哪来", "", "| 开始时间 | 模型 | 文档上的版本 | 数据集 | 提交号 | RepoAegis | 价目表 |", "|---|---|---|---|---|---|---|"]
        for b in batches:
            repo = b["repoaegis"]["commit"][:12] + ("（有未提交改动）" if b["repoaegis"].get("dirty") else "")
            out.append(f"| {b['started']} | {b['model']} | {b['model_version_documented']} | {b['dataset']} {b['dataset_split']} "
                       f"| {b['dataset_revision'][:12]} | {repo} | {b['prices']['source']}（{b['prices']['checked']}） |")
        out.append("")
        out.append("每次运行实际生效的模型参数（含思考强度）、镜像 digest 在各自的 result.json 里。")
        out.append("")
    out += [f"共 {data['total_runs']} 次运行；不进统计的：{data['excluded'] or '无'}。", ""]

    out += ["## 各做法总表", "",
            "| 做法 | 题数 | 运行 | 解决率 | 95% 区间 | 花费均值（实际/高峰/错峰） | 失败题花费（高峰） | 命中率 | 输入 token | 输出 token | 模型调用 |",
            "|---|---|---|---|---|---|---|---|---|---|---|"]
    for name, s in data["summary"].items():
        cost = " / ".join(_f(s["cost"][p], "{:.4f}") for p in ("actual", "peak", "offpeak"))
        out.append(f"| {name} | {s['questions']} | {s['runs']} | {_f(s['resolve']['mean'])} | {_ci(s['resolve']['ci'])} "
                   f"| {cost} | {_f(s['cost_failed_peak'], '{:.4f}')} | {_f(s['hit_rate'])} "
                   f"| {_f(s['tokens']['input'], '{:,.0f}')} | {_f(s['tokens']['output'], '{:,.0f}')} "
                   f"| {_f(s['model_calls'], '{:.1f}')} |")
    out += ["", "| 做法 | pass^k | 空补丁率 | 编辑失败率 | 兜圈子的运行 | 回退均值 | 被打回的运行 | 遮蔽后重读率 | 读存下的原文 | 重读（任何） | 要人看的 |",
            "|---|---|---|---|---|---|---|---|---|---|---|"]
    for name, s in data["summary"].items():
        passk = "，".join(f"k={k}: {_f(v)}" for k, v in s["pass_hat_k"].items()) or "—"
        out.append(f"| {name} | {passk} | {_f(s['empty_patch_rate'])} | {_f(s['edit_failure_rate'])} | {_f(s['stuck_rate'])} "
                   f"| {_f(s['rewinds'], '{:.2f}')} | {_f(s['review_sent_back_rate'])} | {_f(s['reread_after_mask_rate'])} "
                   f"| {s['saved_output_reads']} | {_f(s['rereads_any'], '{:.1f}')} | {s['needs_human']} |")
    out += ["", "结局分布和自动失败标签：", ""]
    for name, s in data["summary"].items():
        labels = "，".join(f"{FAILURE_LABELS.get(k, k)} {v}" for k, v in s["labels"].items()) or "无"
        out.append(f"- **{name}**：结局 {s['outcomes']}；标签：{labels}")
    out.append("")

    if data["comparisons"]:
        out += [f"## 和基线 {data['baseline']} 逐题配对（差 = 做法 − 基线）", "",
                "population 口径推广到这一类题（式 7），fixed 口径只说这批题（每题至少跑 2 次才有）。", "",
                "| 做法 | 指标 | 题数 | 差 | population 95% 区间 | fixed 95% 区间 |", "|---|---|---|---|---|---|"]
        for name, rows in data["comparisons"].items():
            for metric, pattern in ((m, p) for m, _, _, p in COMPARED):
                row = rows[metric]
                if not row.get("n"):
                    continue
                plain = pattern.replace("+", "")
                out.append(f"| {name} | {metric} | {row['n']} | {_f(row['mean_diff'], pattern)} "
                           f"| {_ci((row.get('population') or {}).get('ci'), plain)} "
                           f"| {_ci((row.get('fixed') or {}).get('ci'), plain)} |")
        out += ["", f"解决率非劣效判断（容差 {data['margin']}，单侧 95%）：", ""]
        for name, rows in data["comparisons"].items():
            verdicts = rows["解决率"].get("non_inferior") or {}
            text = "；".join(f"{scope}：下界 {_f(v['bound'])}，{'非劣' if v['non_inferior'] else '判不出非劣'}"
                            for scope, v in verdicts.items()) or "数据不够"
            out.append(f"- **{name}**：{text}")
        out.append("")

    plans = {k: v for k, v in data["planning"].items() if v}
    if plans:
        out += ["## 跑几次够（式 9、式 10，α=0.05、功效 80%）", "",
                "| 做法 | 题数 | σ²基线 | σ²做法 | ω² | 分辨 2 点要跑（fixed / population） | 分辨 5 点要跑 | 现在能分辨（fixed / population） |",
                "|---|---|---|---|---|---|---|---|"]
        for name, p in plans.items():
            out.append(f"| {name} | {p['n']} | {_f(p['sigma2_a'])} | {_f(p['sigma2_b'])} | {_f(p['omega2'])} "
                       f"| {_f(p['repeats_fixed'][0.02], '{:.0f}')} / {_f(p['repeats_population'][0.02], '{:.0f}')} "
                       f"| {_f(p['repeats_fixed'][0.05], '{:.0f}')} / {_f(p['repeats_population'][0.05], '{:.0f}')} "
                       f"| {_f(p['detectable_now_fixed'])} / {_f(p['detectable_now_population'])} |")
        out.append("")
    return "\n".join(out) + "\n"
