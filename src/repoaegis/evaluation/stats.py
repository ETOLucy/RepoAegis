"""统计：配对差分的标准误、样本量、能分辨的最小差距、非劣效判断、pass^k。

公式出自 Evan Miller《Adding Error Bars to Evals: A Statistical Approach to Language Model Evaluations》
（arXiv 2411.00640），代入我们情况的算法见 docs/调研/评测设计.md 第三节。符号：

- n：题数；K：每题跑几次（K_A、K_B 是两种配置各自的次数）；
- 每题跑多次先取平均，得到这一题的得分 a_i、b_i（解决率就是 0/1 的平均）；
- d_i = b_i − a_i：同一题上 B 比 A 多多少（B 是新做法，A 是基线）；
- σ²：同一题跑多次的波动（每题样本方差的平均）；
- ω²：两种配置的真实差距在不同题之间差多少。

两种口径（用户还没定，调研报告第九节第 4 条），报告里都给：
- population（推广到"这一类题"）：式 7，SE = √(Var(d)/n)。Var(d) 同时包含 ω² 和每题跑有限次的波动。
- fixed（只问"在这批题上谁更好"）：把这批题当成固定的，只剩跑有限次的波动，
  SE = √(Σ_i (s²_{A,i}/K_{A,i} + s²_{B,i}/K_{B,i})) / n，要每题至少跑 2 次才能算。
所需次数、能分辨的最小差距照式 9、式 10；fixed 口径就是把 ω² 取 0。
"""

import math
from statistics import NormalDist, fmean

ALPHA = 0.05
POWER = 0.8


def z(p: float) -> float:
    return NormalDist().inv_cdf(p)


def sample_var(values: list[float]) -> float | None:
    """样本方差（除以 k−1）。少于 2 个值算不了。"""
    if len(values) < 2:
        return None
    mean = fmean(values)
    return sum((x - mean) ** 2 for x in values) / (len(values) - 1)


def mean_ci(per_question: dict[str, list[float]], confidence: float = 0.95) -> dict:
    """一种配置的均值和标准误：先每题取平均，再按题算（式 2 的做法，题是抽样单位）。"""
    means = [fmean(runs) for runs in per_question.values() if runs]
    if not means:
        return {"n": 0, "mean": None, "se": None, "ci": None}
    mean = fmean(means)
    var = sample_var(means)
    se = math.sqrt(var / len(means)) if var is not None else None
    half = z(0.5 + confidence / 2) * se if se is not None else None
    return {"n": len(means), "mean": mean, "se": se, "ci": [mean - half, mean + half] if half is not None else None}


def paired(a: dict[str, list[float]], b: dict[str, list[float]], confidence: float = 0.95) -> dict:
    """配对比较 B − A。只用两边都有结果的题。"""
    questions = sorted(q for q in a.keys() & b.keys() if a[q] and b[q])
    n = len(questions)
    if n == 0:
        return {"n": 0}
    d = [fmean(b[q]) - fmean(a[q]) for q in questions]
    mean_d = fmean(d)
    var_d = sample_var(d)
    zc = z(0.5 + confidence / 2)
    result = {"n": n, "mean_diff": mean_d, "var_diff": var_d, "k_a": fmean(len(a[q]) for q in questions),
              "k_b": fmean(len(b[q]) for q in questions)}
    # population 口径，式 7
    if var_d is not None:
        se = math.sqrt(var_d / n)
        result["population"] = {"se": se, "ci": [mean_d - zc * se, mean_d + zc * se]}
    # fixed 口径：每题都要至少跑 2 次
    var_a = [sample_var(a[q]) for q in questions]
    var_b = [sample_var(b[q]) for q in questions]
    if all(v is not None for v in var_a + var_b):
        noise = [va / len(a[q]) + vb / len(b[q]) for q, va, vb in zip(questions, var_a, var_b)]
        se = math.sqrt(sum(noise)) / n
        result["fixed"] = {"se": se, "ci": [mean_d - zc * se, mean_d + zc * se]}
        result["sigma2_a"] = fmean(var_a)
        result["sigma2_b"] = fmean(var_b)
        if var_d is not None:
            # Var(d) ≈ ω² + 跑有限次的波动；减出来是负数说明估不出，按 0 算
            result["omega2"] = max(0.0, var_d - fmean(noise))
    return result


def _coefficient(alpha: float, power: float) -> float:
    return (z(1 - alpha / 2) + z(power)) ** 2


def required_questions(delta: float, sigma2_a: float, sigma2_b: float, omega2: float = 0.0, k_a: float = 1,
                       k_b: float = 1, alpha: float = ALPHA, power: float = POWER) -> int:
    """式 9：要分辨 δ 的差距需要多少题。"""
    return math.ceil(_coefficient(alpha, power) * (omega2 + sigma2_a / k_a + sigma2_b / k_b) / delta ** 2)


def required_repeats(n: int, delta: float, sigma2_a: float, sigma2_b: float, omega2: float = 0.0,
                     alpha: float = ALPHA, power: float = POWER) -> float:
    """式 9 反解 K（两边次数相同）：n 题上分辨 δ 每种配置每题要跑几次。

    ω² 太大时跑多少次都不够，返回无穷大（调研报告：推广到"这一类题"时 225 题分辨 2 个点做不到）。
    """
    room = n * delta ** 2 / _coefficient(alpha, power) - omega2
    if room <= 0:
        return math.inf
    return math.ceil((sigma2_a + sigma2_b) / room)


def min_detectable(n: int, sigma2_a: float, sigma2_b: float, omega2: float = 0.0, k_a: float = 1, k_b: float = 1,
                   alpha: float = ALPHA, power: float = POWER) -> float:
    """式 10：n 题、各跑 K 次时能分辨的最小差距。"""
    return math.sqrt(_coefficient(alpha, power) * (omega2 + sigma2_a / k_a + sigma2_b / k_b) / n)


def non_inferior(mean_diff: float, se: float, margin: float, higher_is_better: bool = True,
                 alpha: float = ALPHA) -> dict:
    """非劣效判断：B 比 A 差不超过 margin 吗？用单侧 1−α 置信界。

    越高越好（解决率）：下界 mean_diff − z·SE > −margin 才算非劣；
    越低越好（花费、token）：上界 mean_diff + z·SE < margin 才算非劣。
    判不出非劣不等于"更差"，只是这些数据不够说明。
    """
    zc = z(1 - alpha)
    if higher_is_better:
        bound = mean_diff - zc * se
        ok = bound > -margin
    else:
        bound = mean_diff + zc * se
        ok = bound < margin
    return {"margin": margin, "bound": bound, "non_inferior": ok}


def pass_hat_k(n: int, c: int, k: int) -> float | None:
    """pass^k：同一题跑 k 次全部成功的概率，n 次里成功 c 次时的无偏估计 C(c,k)/C(n,k)（照 τ-bench）。"""
    if k > n or k < 1:
        return None
    return math.comb(c, k) / math.comb(n, k)
