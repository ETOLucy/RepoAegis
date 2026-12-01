import math
import unittest

from repoaegis.evaluation import stats

# 手算的小例子：3 题，每种配置每题跑 2 次
A = {"q1": [1, 0], "q2": [1, 1], "q3": [0, 0]}  # 每题平均 0.5、1、0
B = {"q1": [1, 1], "q2": [1, 0], "q3": [1, 0]}  # 每题平均 1、0.5、0.5


class PairedTest(unittest.TestCase):
    def test_hand_computed_example(self):
        result = stats.paired(A, B)
        # d = 0.5、−0.5、0.5；均值 1/6；样本方差 ((1/3)²+(2/3)²+(1/3)²)/2 = 1/3
        self.assertEqual(result["n"], 3)
        self.assertAlmostEqual(result["mean_diff"], 1 / 6)
        self.assertAlmostEqual(result["var_diff"], 1 / 3)
        # 式 7：SE = √(Var(d)/n) = √(1/9) = 1/3
        self.assertAlmostEqual(result["population"]["se"], 1 / 3)
        z = 1.959963984540054
        self.assertAlmostEqual(result["population"]["ci"][0], 1 / 6 - z / 3)
        # fixed：每题样本方差 A 是 0.5、0、0，B 是 0、0.5、0.5；Σ(s²/2) = 0.75；SE = √0.75 / 3
        self.assertAlmostEqual(result["fixed"]["se"], math.sqrt(0.75) / 3)
        self.assertAlmostEqual(result["sigma2_a"], 0.5 / 3)
        self.assertAlmostEqual(result["sigma2_b"], 1 / 3)
        # ω² = Var(d) − 平均每题的波动 = 1/3 − 0.25
        self.assertAlmostEqual(result["omega2"], 1 / 3 - 0.25)

    def test_only_shared_questions(self):
        result = stats.paired({"q1": [1], "q2": [0]}, {"q1": [0], "q3": [1]})
        self.assertEqual(result["n"], 1)
        self.assertNotIn("fixed", result)  # 只跑 1 次估不了每题的波动

    def test_no_overlap(self):
        self.assertEqual(stats.paired({"q1": [1]}, {"q2": [1]}), {"n": 0})


class SampleSizeTest(unittest.TestCase):
    # 调研报告第三节的数：σ² 取 0.1125，α=0.05、功效 80%（系数约 7.84）
    def test_repeats_for_225_questions(self):
        self.assertEqual(stats.required_repeats(225, 0.02, 0.1125, 0.1125), 20)  # 报告：K ≈ 20
        self.assertEqual(stats.required_repeats(225, 0.05, 0.1125, 0.1125), 4)  # 报告：K ≈ 4
        self.assertEqual(stats.required_repeats(500, 0.02, 0.1125, 0.1125), 9)  # 报告：K ≈ 9

    def test_min_detectable(self):
        self.assertAlmostEqual(stats.min_detectable(225, 0.1125, 0.1125, 0, 5, 5), 0.0396, places=3)  # 约 4 个点
        self.assertAlmostEqual(stats.min_detectable(225, 0.1125, 0.1125, 0, 10, 10), 0.028, places=3)  # 约 2.8 个点

    def test_population_needs_infinite_repeats_when_omega_large(self):
        # 推广到这一类题时，至少要 19,600·ω² 道题；225 题、ω²=0.05 分辨 2 个点做不到
        self.assertEqual(stats.required_repeats(225, 0.02, 0.1125, 0.1125, omega2=0.05), math.inf)

    def test_required_questions_matches_formula(self):
        c = (stats.z(0.975) + stats.z(0.8)) ** 2
        expected = math.ceil(c * (0.01 + 0.1 / 3 + 0.1 / 3) / 0.05 ** 2)
        self.assertEqual(stats.required_questions(0.05, 0.1, 0.1, 0.01, 3, 3), expected)


class NonInferiorTest(unittest.TestCase):
    def test_higher_is_better(self):
        # 差 −0.01，SE 0.01：单侧下界 −0.01 − 1.645×0.01 ≈ −0.0264
        verdict = stats.non_inferior(-0.01, 0.01, 0.03)
        self.assertAlmostEqual(verdict["bound"], -0.01 - 1.6448536269514722 * 0.01)
        self.assertTrue(verdict["non_inferior"])
        self.assertFalse(stats.non_inferior(-0.01, 0.02, 0.03)["non_inferior"])  # 下界约 −0.043

    def test_lower_is_better(self):
        self.assertTrue(stats.non_inferior(0.001, 0.001, 0.005, higher_is_better=False)["non_inferior"])
        self.assertFalse(stats.non_inferior(0.004, 0.001, 0.005, higher_is_better=False)["non_inferior"])


class OtherTest(unittest.TestCase):
    def test_pass_hat_k(self):
        self.assertEqual(stats.pass_hat_k(4, 4, 3), 1.0)
        self.assertAlmostEqual(stats.pass_hat_k(4, 3, 2), 3 / 6)  # C(3,2)/C(4,2)
        self.assertEqual(stats.pass_hat_k(4, 1, 2), 0.0)
        self.assertIsNone(stats.pass_hat_k(2, 1, 3))

    def test_mean_ci(self):
        result = stats.mean_ci(A)  # 每题平均 0.5、1、0：均值 0.5，样本方差 0.25，SE = √(0.25/3)
        self.assertAlmostEqual(result["mean"], 0.5)
        self.assertAlmostEqual(result["se"], math.sqrt(0.25 / 3))


if __name__ == "__main__":
    unittest.main()
