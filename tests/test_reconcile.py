"""核对器纯逻辑测试：分法穷举、漏敲定位、归属不明、标注约束与参数校验。"""

import unittest

from app.reconcile import (
    SOURCE_A,
    SOURCE_B,
    TRANSCRIBE_TOLERANCE,
    ReconcileError,
    normalize_labels,
    normalize_sounds,
    reconcile,
    validate_spec,
)


def specs(count_a=3, count_b=2, first_a=1000, interval_a=1000,
          first_b=1500, interval_b=800, jitter=30):
    a = validate_spec(SOURCE_A, count_a, first_a, interval_a, jitter)
    b = validate_spec(SOURCE_B, count_b, first_b, interval_b, jitter)
    return a, b


class MatcherHappyPathTest(unittest.TestCase):
    def test_all_strikes_present_unique_assignment(self):
        a, b = specs()
        # A:1005,2003,2998  B:1510,2295
        sounds = [1005, 1510, 2003, 2295, 2998]
        result = reconcile(a, b, sounds)
        self.assertTrue(result.feasible)
        self.assertEqual(result.verdict, "complete")
        self.assertEqual(len(result.solutions), 1)
        self.assertEqual(result.solutions[0].assign,
                         {0: "A", 1: "B", 2: "A", 3: "B", 4: "A"})
        self.assertEqual(result.solutions[0].misses, {})

    def test_transcription_tolerance_is_20ms_on_top_of_jitter(self):
        a, b = specs(jitter=0)
        # 恰好偏离 20ms：只靠抄录误差就能对上
        sounds = [1020, 1520, 2020, 2320, 3020]
        result = reconcile(a, b, sounds)
        self.assertEqual(result.verdict, "complete")
        # 超出 20ms 且没有整轮浮动 -> 对不上
        sounds_bad = [1021, 1520, 2020, 2320, 3020]
        self.assertEqual(reconcile(a, b, sounds_bad).verdict, "no_match")

    def test_common_offset_uses_jitter_budget(self):
        a, b = specs(jitter=30)
        # A 整轮晚响 28ms，B 整轮早响 25ms，都在各自浮动内
        sounds = [1028, 1475, 2028, 2275, 3028]
        result = reconcile(a, b, sounds)
        self.assertEqual(result.verdict, "complete")

    def test_sound_count_must_match_expected_or_one_less(self):
        a, b = specs()
        self.assertEqual(reconcile(a, b, [1005, 1510]).verdict, "no_match")
        six = [1005, 1510, 2003, 2295, 2998, 3100]
        self.assertEqual(reconcile(a, b, six).verdict, "no_match")


class MissTest(unittest.TestCase):
    def test_miss_second_strike_of_a_rhythm_continues(self):
        a, b = specs()
        # A 的第 2 击（2000 附近）缺失，后续 A3 仍在 3000 附近
        sounds = [1005, 1510, 2295, 3002]
        result = reconcile(a, b, sounds)
        self.assertEqual(result.verdict, "miss_a")
        self.assertEqual(len(result.solutions), 1)
        sol = result.solutions[0]
        self.assertEqual(sol.misses, {"A": 2})
        self.assertEqual(sol.assign, {0: "A", 1: "B", 2: "B", 3: "A"})

    def test_miss_second_strike_of_b(self):
        a, b = specs()
        # B 的第 2 击（2300 附近）缺失
        sounds = [1005, 1510, 1998, 3002]
        result = reconcile(a, b, sounds)
        self.assertEqual(result.verdict, "miss_b")
        self.assertEqual(result.solutions[0].misses, {"B": 2})

    def test_miss_last_strike_recorded_at_tail(self):
        a, b = specs()
        # 缺 A 的最后一击（3000 附近），其余四声齐
        sounds = [1005, 1510, 2003, 2295]
        result = reconcile(a, b, sounds)
        self.assertEqual(result.verdict, "miss_a")
        self.assertEqual(result.solutions[0].misses, {"A": 3})

    def test_two_misses_are_impossible(self):
        a, b = specs()
        # 只剩 3 声，但应敲 5 下 -> 漏 2 击，超出“合计至多漏一击”
        sounds = [1005, 1510, 3002]
        self.assertEqual(reconcile(a, b, sounds).verdict, "no_match")


class AmbiguityTest(unittest.TestCase):
    def _identical_rhythm_specs(self):
        # 两座钟节奏完全相同：A 敲 3 下、B 敲 2 下
        return validate_spec(SOURCE_A, 3, 1000, 1000, 30), \
            validate_spec(SOURCE_B, 2, 1000, 1000, 30)

    def test_either_clock_could_have_missed(self):
        a, b = self._identical_rhythm_specs()
        # 2000 那一对里少了一声：A 漏或 B 漏都讲得通
        sounds = [1002, 1008, 2003, 3001]
        result = reconcile(a, b, sounds)
        self.assertEqual(result.verdict, "ambiguous")
        self.assertEqual(result.possible_miss_sources, ["A", "B"])
        miss_a = [s for s in result.solutions if s.miss_source == "A"]
        miss_b = [s for s in result.solutions if s.miss_source == "B"]
        self.assertTrue(miss_a and miss_b)

    def test_label_resolves_ambiguity_to_a_miss(self):
        a, b = self._identical_rhythm_specs()
        sounds = [1002, 1008, 2003, 3001]
        # 2003 这声硬标给 B -> A 的第 2 击无人可对，必是 A 漏
        result = reconcile(a, b, sounds, {2: SOURCE_B})
        self.assertEqual(result.verdict, "miss_a")
        self.assertTrue(all(s.assign[2] == "B" for s in result.solutions))

    def test_label_resolves_ambiguity_to_b_miss(self):
        a, b = self._identical_rhythm_specs()
        sounds = [1002, 1008, 2003, 3001]
        result = reconcile(a, b, sounds, {2: SOURCE_A})
        self.assertEqual(result.verdict, "miss_b")


class LabelConstraintTest(unittest.TestCase):
    def test_conflicting_label_kills_all_solutions(self):
        a, b = specs()
        sounds = [1005, 1510, 2003, 2295, 2998]
        # 第 2 声（1510）只可能是 B，硬标成 A 后没有相容分法
        result = reconcile(a, b, sounds, {1: SOURCE_A})
        self.assertFalse(result.feasible)
        self.assertEqual(result.verdict, "no_match")
        self.assertEqual(result.solutions, [])

    def test_label_out_of_range_rejected(self):
        with self.assertRaises(ReconcileError):
            normalize_labels({5: SOURCE_A}, 3)
        with self.assertRaises(ReconcileError):
            normalize_labels({0: "C"}, 3)

    def test_label_kept_when_still_feasible(self):
        a, b = specs()
        sounds = [1005, 1510, 2003, 2295, 2998]
        result = reconcile(a, b, sounds, {0: SOURCE_A, 4: SOURCE_A})
        self.assertTrue(result.feasible)
        self.assertTrue(all(s.assign[0] == "A" for s in result.solutions))


class SimultaneousSoundTest(unittest.TestCase):
    def test_duplicate_timestamps_two_clocks_striking_together(self):
        a = validate_spec(SOURCE_A, 2, 1000, 1000, 30)
        b = validate_spec(SOURCE_B, 2, 1000, 1000, 30)
        # 两钟同刻敲，实录两个相同时刻，各取一声
        sounds = [1002, 1002, 2001, 2001]
        result = reconcile(a, b, sounds)
        self.assertEqual(result.verdict, "complete")
        self.assertEqual(len(result.solutions), 4)  # 两对同刻声的 A/B 排列
        for sol in result.solutions:
            self.assertEqual(len(sol.assign), 4)

    def test_labels_disambiguate_duplicate_timestamps(self):
        a = validate_spec(SOURCE_A, 2, 1000, 1000, 30)
        b = validate_spec(SOURCE_B, 2, 1000, 1000, 30)
        sounds = [1002, 1002, 2001, 2001]
        result = reconcile(a, b, sounds, {0: "A", 1: "B"})
        self.assertEqual(len(result.solutions), 2)
        self.assertTrue(all(s.assign[0] == "A" and s.assign[1] == "B"
                            for s in result.solutions))


class ValidationTest(unittest.TestCase):
    def test_spec_validation(self):
        with self.assertRaises(ReconcileError):
            validate_spec(SOURCE_A, 0, 1000, 1000, 30)
        with self.assertRaises(ReconcileError):
            validate_spec(SOURCE_A, 3, 1000, 0, 30)  # 间隔须为正
        with self.assertRaises(ReconcileError):
            validate_spec(SOURCE_A, 3, -1, 1000, 30)
        with self.assertRaises(ReconcileError):
            validate_spec(SOURCE_A, 3, 1000, 1000, -5)
        with self.assertRaises(ReconcileError):
            validate_spec("C", 3, 1000, 1000, 30)

    def test_sound_normalization_sorts_and_copies(self):
        self.assertEqual(normalize_sounds([300, 100, 200, 100]),
                         [100, 100, 200, 300])
        with self.assertRaises(ReconcileError):
            normalize_sounds([100, -5])
        with self.assertRaises(ReconcileError):
            normalize_sounds([100, "x"])

    def test_tolerance_constant(self):
        self.assertEqual(TRANSCRIBE_TOLERANCE, 20)


if __name__ == "__main__":
    unittest.main()
