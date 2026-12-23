import itertools
import unittest
from dataclasses import replace
from datetime import date, timedelta

from kcaloriebot.goal_plan import (
    DISCLAIMER,
    BodyProfile,
    adaptive_tdee,
    bmr,
    goal_plan,
    weight_trend,
)

TODAY = date(2026, 6, 29)
MAN = BodyProfile("male", 1986, 180.0, "moderate", "keep", 0.0)
WOMAN = BodyProfile("female", 1986, 165.0, "light", "keep", 0.0)


def days(count=28, kcal=2000.0, first=28):
    return [(TODAY - timedelta(days=first - n), kcal) for n in range(count)]


def weights(start=80.0, per_day=0.0, every=1):
    return [
        (TODAY - timedelta(days=28 - n), start + per_day * n)
        for n in range(0, 29, every)
    ]


def plan(body, weight, intake=(), measured=(), **kwargs):
    return goal_plan(body, weight, intake, measured, TODAY, **kwargs)


class WeightTrendTests(unittest.TestCase):
    def test_constant_weight_and_noise_reduction(self):
        points = [(TODAY + timedelta(days=n), 80.0) for n in range(5)]
        self.assertEqual(weight_trend(points), [80.0] * 5)
        noisy = [(day, 80.0 + (-1) ** n) for n, (day, _) in enumerate(points)]
        self.assertLess(max(weight_trend(noisy)[1:]) - 80.0, 1.0)
        self.assertEqual(weight_trend([]), [])

    def test_a_longer_gap_gives_the_new_measurement_more_weight(self):
        def after(gap):
            return weight_trend([(TODAY, 80.0), (TODAY + timedelta(days=gap), 90.0)])[1]

        self.assertAlmostEqual(after(1), 80.95, places=2)
        self.assertLess(after(1), after(7))
        self.assertGreater(after(300), 89.99)
        # Measuring twice as often does not make the trend twice as fast.
        dense = weight_trend(
            [(TODAY, 80.0)] + [(TODAY + timedelta(days=n), 90.0) for n in range(1, 8)]
        )
        self.assertAlmostEqual(dense[-1], after(7), places=9)


class FormulaTests(unittest.TestCase):
    def test_mifflin_st_jeor(self):
        self.assertEqual(bmr(MAN, 80.0, TODAY), 800 + 1125 - 200 + 5)
        self.assertEqual(bmr(WOMAN, 60.0, TODAY), 600 + 1031.25 - 200 - 161)

    def test_keep_uses_formula_and_carries_the_disclaimer(self):
        result = plan(MAN, 80.0)
        goals = result["plan"]
        self.assertIsNone(result["reason"])
        self.assertEqual(goals["method"], "formula")
        self.assertEqual((goals["bmr"], goals["tdee"]), (1730, 2682))
        self.assertEqual(goals["calories"], 2680)
        self.assertEqual(goals["notes"][-1], DISCLAIMER)
        self.assertFalse(result["adaptive"]["available"])
        self.assertIn("14", result["adaptive"]["reason"])

    def test_target_and_rate_move_the_calories(self):
        lose = plan(replace(MAN, target="lose", rate_kg_week=0.5), 80.0)["plan"]
        self.assertEqual(lose["calories"], 2130)
        gain = plan(replace(MAN, target="gain", rate_kg_week=0.25), 80.0)["plan"]
        self.assertEqual(gain["calories"], 2960)
        still = plan(replace(MAN, target="lose", rate_kg_week=0), 80.0)["plan"]
        self.assertEqual(still["calories"], 2680)
        self.assertTrue(any("Темп не задан" in note for note in still["notes"]))

    def test_every_cap_is_applied_and_explained(self):
        # 1% of 80 kg is 0.8 kg a week, and 25% of 2682 kcal is less than that.
        fast = plan(replace(MAN, target="lose", rate_kg_week=1), 80.0)["plan"]
        self.assertEqual(fast["calories"], 2010)
        text = " ".join(fast["notes"])
        for part in ("0,8 кг", "25%", "Ожидаемый темп — около 0,61 кг"):
            self.assertIn(part, text)
        surplus = plan(
            replace(MAN, target="gain", activity="sedentary", rate_kg_week=0.8), 85.0
        )["plan"]
        self.assertLessEqual(surplus["calories"], surplus["tdee"] * 1.2 + 5)
        self.assertIn("Профицит ограничен 20%", " ".join(surplus["notes"]))

    def test_never_below_the_minimum(self):
        small = BodyProfile("female", 1960, 152.0, "sedentary", "lose", 0.5)
        goals = plan(small, 60.0)["plan"]
        self.assertEqual(goals["calories"], 1200)
        self.assertIn("1200", " ".join(goals["notes"]))
        self.assertIn("дефицита не остаётся", " ".join(goals["notes"]))
        man = BodyProfile("male", 1950, 165.0, "sedentary", "lose", 0.7)
        self.assertEqual(plan(man, 75.0)["plan"]["calories"], 1500)
        keep = plan(replace(small, target="keep", birth_year=1935), 48.0)["plan"]
        self.assertEqual(keep["calories"], 1200)

    def test_no_plan_for_minors_missing_data_and_nonsense(self):
        for body, weight, part in (
            (None, 80.0, "Укажите"),
            (replace(MAN, birth_year=2009), 80.0, "взрослым"),
            (MAN, None, "вес"),
            (MAN, 5.0, "вес"),
        ):
            result = plan(body, weight)
            self.assertIsNone(result["plan"])
            self.assertIn(part, result["reason"])
        self.assertIsNotNone(plan(replace(MAN, birth_year=2008), 80.0)["plan"])

    def test_no_weight_loss_into_underweight(self):
        lose = replace(MAN, target="lose", rate_kg_week=0.5)
        # BMI 18.5 at 180 cm is 59.94 kg.
        result = plan(lose, 59.0)
        self.assertIsNone(result["plan"])
        self.assertIn("ниже нормы", result["reason"])
        # Still normal, but not after a month at this pace.
        result = plan(lose, 61.0)
        self.assertIsNone(result["plan"])
        self.assertIn("Выберите меньший темп", result["reason"])
        self.assertIsNotNone(
            plan(replace(lose, rate_kg_week=0.2), 61.0)["plan"],
        )
        gain = plan(replace(MAN, target="gain", rate_kg_week=0.3), 59.0)["plan"]
        self.assertIn("обсудите питание", " ".join(gain["notes"]))

    def test_plans_are_safe_and_consistent_everywhere(self):
        for sex, year, height, activity, target, rate, weight in itertools.product(
            ("male", "female"),
            (1930, 1990, 2008),
            (140.0, 175.0, 220.0),
            ("sedentary", "very_high"),
            ("lose", "keep", "gain"),
            (0.0, 0.4, 1.0),
            (31.0, 55.0, 90.0, 200.0, 349.0),
        ):
            body = BodyProfile(sex, year, height, activity, target, rate)
            goals = plan(body, weight)["plan"]
            if goals is None:
                continue
            with self.subTest(body=body, weight=weight):
                energy = 4 * goals["protein"] + 9 * goals["fat"] + 4 * goals["carbs"]
                self.assertLessEqual(abs(energy - goals["calories"]), 2)
                self.assertGreater(min(goals["protein"], goals["fat"]), 30)
                self.assertGreaterEqual(4 * goals["carbs"], 0.29 * goals["calories"])
                floor = 1500 if sex == "male" else 1200
                self.assertGreaterEqual(goals["calories"], floor)
                if target == "lose":
                    self.assertGreaterEqual(goals["calories"], 0.75 * goals["tdee"] - 6)

    def test_protein_is_not_counted_for_excess_weight(self):
        goals = plan(replace(MAN, target="lose", rate_kg_week=0.5), 130.0)["plan"]
        self.assertEqual(goals["protein"], round(1.8 * 81))

    def test_old_weight_is_pointed_out(self):
        notes = " ".join(plan(MAN, 80.0, weight_age_days=45)["plan"]["notes"])
        self.assertIn("45 дн.", notes)


class AdaptiveTests(unittest.TestCase):
    def estimate(self, intake, measured, basal=1730.0, formula=2682.0):
        return adaptive_tdee(intake, measured, TODAY, basal, formula)

    def test_intake_minus_weight_change(self):
        stable = self.estimate(days(kcal=2500.0), weights())
        self.assertTrue(stable.available)
        self.assertAlmostEqual(stable.tdee, 2500.0)
        self.assertEqual((stable.days_logged, stable.weight_change_kg), (28, 0.0))
        losing = self.estimate(days(kcal=2000.0), weights(per_day=-0.05))
        self.assertAlmostEqual(losing.tdee, 2385.0)
        self.assertEqual(losing.weight_change_kg, -1.4)

    def test_one_odd_measurement_does_not_decide(self):
        measured = weights()
        measured[-1] = (measured[-1][0], 82.0)
        # Two single points would claim +2 kg, 550 kcal a day less.
        self.assertGreater(self.estimate(days(kcal=2500.0), measured).tdee, 2300)

    def test_today_and_unfinished_days_are_excluded(self):
        intake = [*days(kcal=2500.0), (TODAY, 9000.0)]
        intake[3] = (intake[3][0], 300.0)
        intake[20] = (intake[20][0], 0.0)
        result = self.estimate(intake, weights())
        self.assertEqual(result.days_logged, 26)
        self.assertAlmostEqual(result.tdee, 2500.0)

    def test_result_stays_near_the_formula(self):
        high = self.estimate(days(kcal=6000.0), weights())
        self.assertTrue(high.bounded)
        self.assertAlmostEqual(high.tdee, 1.25 * 2682)

    def test_incomplete_diary_never_lowers_the_goal(self):
        # Food that was not logged looks like a low expenditure.
        for result in (
            self.estimate(days(kcal=1200.0), weights()),
            # Even a sedentary person burns more than at rest.
            self.estimate(days(kcal=1000.0), weights(), 1730, 2076),
        ):
            self.assertFalse(result.available)
            self.assertIsNone(result.tdee)
            self.assertIn("не вся еда", result.reason)

    def test_not_enough_data(self):
        few = self.estimate(days(count=13), weights())
        self.assertFalse(few.available)
        self.assertIn("13", few.reason)
        # The weight trend is known even so.
        self.assertEqual(few.weight_change_kg, 0.0)
        bunched = self.estimate(days(count=16), weights())
        self.assertFalse(bunched.available)
        self.assertIn("подряд", bunched.reason)
        for measured in ([], weights()[:12], weights()[-12:], weights(every=14)):
            result = self.estimate(days(), measured)
            self.assertFalse(result.available)
            self.assertIn("взвешиванием", result.reason)
            self.assertIsNone(result.weight_change_kg)
        self.assertTrue(self.estimate(days(kcal=2400.0), weights(every=3)).available)

    def test_plan_prefers_the_measured_expenditure(self):
        body = replace(MAN, target="lose", rate_kg_week=0.4)
        result = plan(body, 79.0, days(kcal=2400.0), weights())
        goals = result["plan"]
        self.assertEqual((goals["method"], goals["tdee"]), ("adaptive", 2400))
        self.assertEqual(goals["calories"], 1960)
        self.assertEqual(
            result["adaptive"],
            {
                "available": True,
                "reason": None,
                "days_logged": 28,
                "weight_change_kg": 0.0,
                "tdee": 2400,
            },
        )
        without = plan(None, 79.0, days(), weights())
        self.assertFalse(without["adaptive"]["available"])
        self.assertEqual(without["adaptive"]["reason"], without["reason"])


if __name__ == "__main__":
    unittest.main()
