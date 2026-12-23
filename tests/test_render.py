"""Russian wording helpers: plurals, dates and reply-keyboard labels."""

import unittest
from datetime import date

from kcaloriebot.domain import DayStats, NutritionTotals
from kcaloriebot.render import (
    BUTTON_LABELS,
    LEGACY_LABELS,
    amount_text,
    button_action,
    day_button,
    day_stats_block,
    day_text,
    kg_change,
    month_title,
    plural,
    relative_day,
    weekday_text,
)

# Every label of the English reply keyboards that did something when the bot
# switched to Russian. Telegram may still show any of them.
OLD_LABELS = (
    "Add food,Add Food,Diary,Food Today,Recent foods,Recent Foods,Favorites,"
    "My Favorites,Search favorites,Search Favorites,Progress,Statistics,Settings,"
    "Week Stats,Month Stats,Weight,Main menu,Back,Daily goal,Daily Goal,Timezone,"
    "Update Timezone,Reminders,Apple Health,Export data,Cancel,Skip,Yes,No,Remove,"
    "Off,Same as last time,Enter Manually,Per Serving"
).split(",")


class PluralTests(unittest.TestCase):
    def test_noun_forms(self) -> None:
        for count, expected in (
            (0, "порций"),
            (1, "порция"),
            (2, "порции"),
            (4, "порции"),
            (5, "порций"),
            (11, "порций"),
            (12, "порций"),
            (14, "порций"),
            (21, "порция"),
            (22, "порции"),
            (111, "порций"),
            (101, "порция"),
            (0.5, "порции"),
            (1.5, "порции"),
            (5.0, "порций"),
        ):
            with self.subTest(count=count):
                self.assertEqual(expected, plural(count, "порция", "порции", "порций"))

    def test_amounts(self) -> None:
        def amount(servings, grams=None):
            return amount_text(NutritionTotals(1, grams, None, None, None, servings))

        self.assertEqual("1 порция", amount(1.0))
        self.assertEqual("2 порции (110 г)", amount(2.0, 110.0))
        self.assertEqual("5 порций", amount(5.0))
        self.assertEqual("0,5 порции", amount(0.5))
        self.assertEqual("62,5 г", amount(None, 62.5))

    def test_partial_day_uses_the_genitive_after_of(self) -> None:
        for entries, expected in ((3, "2 из 3 записей"), (21, "2 из 21 записи")):
            stats = DayStats(date(2026, 11, 5), entries, 900, 10.5, None, None, 2)
            self.assertEqual(
                f"чт, 5 ноября — 900 ккал\nБ 10,5 (в {expected}) · Ж — · У —",
                day_stats_block(stats),
            )


class DateTests(unittest.TestCase):
    def test_names_do_not_depend_on_the_locale(self) -> None:
        self.assertEqual("5 мая 2026", day_text(date(2026, 5, 5)))
        self.assertEqual("5 мая", day_text(date(2026, 5, 5), date(2026, 12, 24)))
        self.assertEqual("5 мая 2025", day_text(date(2025, 5, 5), date(2026, 1, 1)))
        self.assertEqual("24 дек", day_button(date(2026, 12, 24)))
        self.assertEqual("пн, 1 июня", weekday_text(date(2026, 6, 1)))
        self.assertEqual("Август 2026", month_title(date(2026, 8, 1)))

    def test_relative_days(self) -> None:
        today = date(2027, 1, 1)
        self.assertEqual("сегодня", relative_day(today, today))
        self.assertEqual("вчера", relative_day(date(2026, 12, 31), today))
        self.assertEqual("30 декабря 2026", relative_day(date(2026, 12, 30), today))

    def test_weight_change_has_no_negative_zero(self) -> None:
        self.assertEqual("+0,0 кг", kg_change(-0.04))
        self.assertEqual("-1,2 кг", kg_change(-1.2))


class LabelTests(unittest.TestCase):
    def test_every_old_label_has_a_current_action(self) -> None:
        self.assertEqual(set(OLD_LABELS), set(LEGACY_LABELS))
        for label in OLD_LABELS:
            with self.subTest(label=label):
                action = button_action(label)
                self.assertIn(action, BUTTON_LABELS)
                self.assertEqual(action, button_action(action))
                if label != "Apple Health":
                    self.assertRegex(action, "[А-Яа-я]")

    def test_other_text_is_left_alone(self) -> None:
        for text in ("diary", "вес", "Off-white cake", "Дневник питания", "Да", "Рис"):
            with self.subTest(text=text):
                self.assertEqual(text, button_action(text))
        # These were accepted in any letter case before, and still are.
        self.assertEqual("Добавить еду", button_action("ADD FOOD"))
        self.assertEqual("Цель", button_action("цель"))


if __name__ == "__main__":
    unittest.main()
