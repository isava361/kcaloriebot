from __future__ import annotations

import sqlite3
import math
import tempfile
import threading
import unittest
from contextlib import closing
from dataclasses import replace
from datetime import date
from pathlib import Path
from unittest import mock

from kcaloriebot import database as database_module
from kcaloriebot.database import Database, SCHEMA_VERSION
from kcaloriebot.domain import (
    Goals,
    NotFound,
    SessionState,
    StateConflict,
    ValidationError,
)
from kcaloriebot.goal_plan import BodyProfile


# The exact schema shipped as user_version 3, frozen for migration tests.
V3_SCHEMA = """
BEGIN;

CREATE TABLE users (
    user_id INTEGER PRIMARY KEY,
    timezone TEXT NULL CHECK (timezone IS NULL OR length(timezone) BETWEEN 1 AND 128),
    daily_calorie_goal REAL NULL CHECK (daily_calorie_goal IS NULL OR (daily_calorie_goal > 0 AND daily_calorie_goal <= 50000)),
    created_at_utc INTEGER NOT NULL,
    updated_at_utc INTEGER NOT NULL
);

CREATE TABLE favorite_foods (
    favorite_id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
    name TEXT NOT NULL CHECK (length(trim(name)) BETWEEN 1 AND 200),
    name_key TEXT NOT NULL,
    calories_per_100g REAL NOT NULL
        CHECK (calories_per_100g >= 0 AND calories_per_100g < 1e308),
    protein_per_100g REAL NULL
        CHECK (protein_per_100g IS NULL OR protein_per_100g BETWEEN 0 AND 100),
    fat_per_100g REAL NULL
        CHECK (fat_per_100g IS NULL OR fat_per_100g BETWEEN 0 AND 100),
    carbs_per_100g REAL NULL
        CHECK (carbs_per_100g IS NULL OR carbs_per_100g BETWEEN 0 AND 100),
    created_at_utc INTEGER NOT NULL,
    updated_at_utc INTEGER NOT NULL,
    CHECK (
        coalesce(protein_per_100g, 0) +
        coalesce(fat_per_100g, 0) +
        coalesce(carbs_per_100g, 0) <= 100.000001
    ),
    UNIQUE (user_id, favorite_id)
);

CREATE TABLE food_entries (
    entry_id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
    eaten_at_utc INTEGER NOT NULL CHECK (typeof(eaten_at_utc) = 'integer'),
    name TEXT NULL CHECK (name IS NULL OR length(trim(name)) BETWEEN 1 AND 200),
    grams REAL NOT NULL CHECK (grams > 0 AND grams < 1e308),
    calories REAL NOT NULL CHECK (calories >= 0 AND calories < 1e308),
    protein REAL NULL CHECK (protein IS NULL OR (protein >= 0 AND protein < 1e308)),
    fat REAL NULL CHECK (fat IS NULL OR (fat >= 0 AND fat < 1e308)),
    carbs REAL NULL CHECK (carbs IS NULL OR (carbs >= 0 AND carbs < 1e308))
);

CREATE TABLE sessions (
    user_id INTEGER NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
    chat_id INTEGER NOT NULL,
    state TEXT NOT NULL,
    draft_name TEXT NULL CHECK (draft_name IS NULL OR length(trim(draft_name)) BETWEEN 1 AND 200),
    calories_per_100g REAL NULL
        CHECK (calories_per_100g IS NULL OR (calories_per_100g >= 0 AND calories_per_100g < 1e308)),
    serving_grams REAL NULL
        CHECK (serving_grams IS NULL OR (serving_grams > 0 AND serving_grams < 1e308)),
    protein_per_100g REAL NULL
        CHECK (protein_per_100g IS NULL OR protein_per_100g BETWEEN 0 AND 100),
    fat_per_100g REAL NULL
        CHECK (fat_per_100g IS NULL OR fat_per_100g BETWEEN 0 AND 100),
    carbs_per_100g REAL NULL
        CHECK (carbs_per_100g IS NULL OR carbs_per_100g BETWEEN 0 AND 100),
    selected_favorite_id INTEGER NULL,
    selected_nutrient TEXT NULL
        CHECK (selected_nutrient IS NULL OR selected_nutrient IN ('calories', 'protein', 'fat', 'carbs')),
    selected_entry_id INTEGER NULL,
    prompt_pending INTEGER NOT NULL DEFAULT 0 CHECK (prompt_pending IN (0, 1)),
    last_message_id INTEGER NULL,
    revision INTEGER NOT NULL DEFAULT 0,
    updated_at_utc INTEGER NOT NULL,
    PRIMARY KEY (user_id, chat_id),
    FOREIGN KEY (user_id, selected_favorite_id)
        REFERENCES favorite_foods(user_id, favorite_id) ON DELETE CASCADE,
    CHECK (
        coalesce(protein_per_100g, 0) +
        coalesce(fat_per_100g, 0) +
        coalesce(carbs_per_100g, 0) <= 100.000001
    )
);

CREATE INDEX food_entries_user_time_idx
    ON food_entries(user_id, eaten_at_utc DESC, entry_id DESC);
CREATE INDEX favorites_user_id_idx
    ON favorite_foods(user_id, favorite_id DESC);
CREATE INDEX favorites_user_name_idx
    ON favorite_foods(user_id, name_key, favorite_id DESC);
CREATE INDEX sessions_updated_idx ON sessions(updated_at_utc);

PRAGMA user_version = 3;
COMMIT;
"""


class DatabaseTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.path = Path(self.temporary_directory.name) / "bot.db"
        self.database = Database(self.path)
        self.database.initialize()
        self.database.ensure_user(1, 1_700_000_000)
        self.database.ensure_user(2, 1_700_000_000)

    def tearDown(self) -> None:
        self.temporary_directory.cleanup()

    def ready_food_session(
        self, user_id: int = 1, chat_id: int = 10, name: str | None = "Rice"
    ):
        return self.database.start_session(
            user_id,
            chat_id,
            SessionState.WAIT_CARBS,
            now_utc=1_700_000_000,
            draft_name=name,
            calories_per_100g=250.0,
            serving_grams=40.0,
            protein_per_100g=10.0,
            fat_per_100g=20.0,
            carbs_per_100g=30.0,
        )


class OwnershipTests(DatabaseTestCase):
    def test_entry_operations_require_matching_owner(self) -> None:
        session = self.ready_food_session(name=None)
        entry = self.database.complete_food_draft(session, 1_700_000_100)

        self.assertIsNone(self.database.get_entry(2, entry.entry_id))
        with self.assertRaises(NotFound):
            self.database.delete_entry(2, entry.entry_id)
        self.assertIsNotNone(self.database.get_entry(1, entry.entry_id))

    def test_favorite_operations_require_matching_owner(self) -> None:
        favorite = self.database.add_favorite(
            1, "Rice", 250.0, 10.0, 20.0, 30.0, 1_700_000_100
        )

        self.assertIsNone(self.database.get_favorite(2, favorite.favorite_id))
        with self.assertRaises(NotFound):
            self.database.delete_favorite(2, favorite.favorite_id)
        self.assertIsNotNone(self.database.get_favorite(1, favorite.favorite_id))

    def test_session_cannot_select_another_users_favorite(self) -> None:
        favorite = self.database.add_favorite(
            1, "Rice", 250.0, 10.0, 20.0, 30.0, 1_700_000_100
        )
        with self.assertRaises(NotFound):
            self.database.start_session(
                2,
                20,
                SessionState.WAIT_FAVORITE_GRAMS,
                now_utc=1_700_000_101,
                selected_favorite_id=favorite.favorite_id,
            )


class SessionAndTransactionTests(DatabaseTestCase):
    def test_complete_session_survives_database_reopen(self) -> None:
        original = self.ready_food_session()
        reopened = Database(self.path)
        reopened.initialize()

        restored = reopened.get_session(original.user_id, original.chat_id)

        self.assertEqual(original, restored)

    def test_sessions_are_isolated_by_user_and_chat(self) -> None:
        first = self.ready_food_session(user_id=1, chat_id=10)
        second = self.ready_food_session(user_id=2, chat_id=10)
        third = self.ready_food_session(user_id=1, chat_id=11)
        self.database.update_session(first, replace(first, carbs_per_100g=15.0))
        self.database.update_session(second, replace(second, carbs_per_100g=25.0))
        self.database.update_session(third, replace(third, carbs_per_100g=35.0))

        self.assertEqual(15.0, self.database.get_session(1, 10).carbs_per_100g)
        self.assertEqual(25.0, self.database.get_session(2, 10).carbs_per_100g)
        self.assertEqual(35.0, self.database.get_session(1, 11).carbs_per_100g)

    def test_food_completion_scales_once_and_clears_session(self) -> None:
        session = self.ready_food_session()

        entry = self.database.complete_food_draft(session, 1_700_000_100)

        self.assertAlmostEqual(100.0, entry.nutrition.calories)
        self.assertAlmostEqual(4.0, entry.nutrition.protein)
        self.assertAlmostEqual(8.0, entry.nutrition.fat)
        self.assertAlmostEqual(12.0, entry.nutrition.carbs)
        self.assertIsNone(self.database.get_session(1, 10))

    def test_food_completion_reloads_persisted_draft_fields(self) -> None:
        session = self.ready_food_session(name="Rice")
        forged = replace(
            session,
            draft_name="Changed",
            calories_per_100g=999.0,
            serving_grams=500.0,
            protein_per_100g=0.0,
            carbs_per_100g=15.0,
        )

        entry = self.database.complete_food_draft(forged, 1_700_000_100)

        self.assertEqual("Rice", entry.name)
        self.assertAlmostEqual(100.0, entry.nutrition.calories)
        self.assertAlmostEqual(4.0, entry.nutrition.protein)
        self.assertAlmostEqual(6.0, entry.nutrition.carbs)

    def test_duplicate_food_completion_creates_only_one_entry(self) -> None:
        session = self.ready_food_session(name=None)
        self.database.complete_food_draft(session, 1_700_000_100)

        with self.assertRaises(StateConflict):
            self.database.complete_food_draft(session, 1_700_000_100)

        page = self.database.page_entries(1, 1_699_999_000, 1_700_001_000)
        self.assertEqual(1, len(page.items))
        self.assertIsNone(self.database.get_session(1, 10))

    def test_saving_favorite_and_clearing_session_is_atomic(self) -> None:
        # Legacy WAIT_SAVE_FAVORITE sessions (from before the inline receipt
        # button) still complete through save_session_as_favorite.
        self.database.start_session(
            1,
            10,
            SessionState.WAIT_SAVE_FAVORITE,
            now_utc=1_700_000_000,
            draft_name="Rice",
            calories_per_100g=250.0,
            serving_grams=40.0,
            protein_per_100g=10.0,
            fat_per_100g=20.0,
            carbs_per_100g=30.0,
        )

        favorite = self.database.save_session_as_favorite(1, 10, 1_700_000_101)

        self.assertEqual("Rice", favorite.name)
        self.assertEqual(30.0, favorite.carbs_per_100g)
        self.assertIsNone(self.database.get_session(1, 10))

    def test_favorite_from_entry_creates_and_updates(self) -> None:
        session = self.ready_food_session()
        entry = self.database.complete_food_draft(session, 1_700_000_100)

        favorite, created = self.database.add_favorite_from_entry(
            1, entry.entry_id, 1_700_000_101
        )
        self.assertTrue(created)
        self.assertEqual("Rice", favorite.name)
        self.assertAlmostEqual(250.0, favorite.calories_per_100g)
        self.assertEqual("100g", favorite.unit)

        again, created_again = self.database.add_favorite_from_entry(
            1, entry.entry_id, 1_700_000_102
        )
        self.assertFalse(created_again)
        self.assertEqual(favorite.favorite_id, again.favorite_id)

    def test_favorite_from_unnamed_entry_is_rejected(self) -> None:
        session = self.ready_food_session(name=None)
        entry = self.database.complete_food_draft(session, 1_700_000_100)
        with self.assertRaises(ValidationError):
            self.database.add_favorite_from_entry(1, entry.entry_id, 1_700_000_101)

    def test_use_favorite_inserts_owned_entry_and_clears_session(self) -> None:
        favorite = self.database.add_favorite(
            1, "Rice", 250.0, 10.0, 20.0, 30.0, 1_700_000_100
        )
        self.database.start_session(
            1,
            10,
            SessionState.WAIT_FAVORITE_GRAMS,
            now_utc=1_700_000_101,
            selected_favorite_id=favorite.favorite_id,
        )

        entry = self.database.use_selected_favorite(1, 10, 40.0, 1_700_000_102)

        self.assertEqual("Rice", entry.name)
        self.assertAlmostEqual(100.0, entry.nutrition.calories)
        self.assertIsNone(self.database.get_session(1, 10))

    def test_invalid_amendment_rolls_back_and_keeps_session(self) -> None:
        favorite = self.database.add_favorite(
            1, "Rice", 250.0, 40.0, 30.0, 20.0, 1_700_000_100
        )
        self.database.start_session(
            1,
            10,
            SessionState.WAIT_FAVORITE_AMENDMENT,
            now_utc=1_700_000_101,
            selected_favorite_id=favorite.favorite_id,
            selected_nutrient="carbs",
        )

        with self.assertRaises(ValidationError):
            self.database.complete_favorite_amendment(1, 10, 50.0, 1_700_000_102)

        self.assertEqual(
            20.0, self.database.get_favorite(1, favorite.favorite_id).carbs_per_100g
        )
        self.assertIsNotNone(self.database.get_session(1, 10))

    def test_nan_amendment_does_not_silently_clear_macro(self) -> None:
        favorite = self.database.add_favorite(
            1, "Rice", 250.0, 40.0, 30.0, 20.0, 1_700_000_100
        )
        self.database.start_session(
            1,
            10,
            SessionState.WAIT_FAVORITE_AMENDMENT,
            now_utc=1_700_000_101,
            selected_favorite_id=favorite.favorite_id,
            selected_nutrient="carbs",
        )

        with self.assertRaises(ValidationError):
            self.database.complete_favorite_amendment(1, 10, math.nan, 1_700_000_102)

        self.assertEqual(
            20.0, self.database.get_favorite(1, favorite.favorite_id).carbs_per_100g
        )
        self.assertIsNotNone(self.database.get_session(1, 10))

    def test_timezone_completion_updates_user_and_clears_session(self) -> None:
        session = self.database.start_session(
            1, 10, SessionState.WAIT_TIMEZONE, now_utc=1_700_000_100
        )

        self.database.complete_timezone_session(session, "Europe/Moscow", 1_700_000_101)

        self.assertEqual("Europe/Moscow", self.database.get_timezone(1))
        self.assertIsNone(self.database.get_session(1, 10))

    def test_invalid_timezone_is_rejected_before_storage(self) -> None:
        with self.assertRaises(ValidationError):
            self.database.set_timezone(1, "Not/AZone", 1_700_000_100)
        self.assertIsNone(self.database.get_timezone(1))


class PaginationAndStatsTests(DatabaseTestCase):
    def test_entry_pages_have_stable_order_and_lookahead(self) -> None:
        ids = []
        for index in range(6):
            session = self.ready_food_session(chat_id=100 + index, name=None)
            entry = self.database.complete_food_draft(session, 1_700_000_100)
            ids.append(entry.entry_id)

        first = self.database.page_entries(1, 1_699_999_000, 1_700_001_000, 0, 5)
        second = self.database.page_entries(1, 1_699_999_000, 1_700_001_000, 5, 5)

        self.assertEqual(
            tuple(reversed(ids[1:])), tuple(item.entry_id for item in first.items)
        )
        self.assertTrue(first.has_next)
        self.assertEqual((ids[0],), tuple(item.entry_id for item in second.items))
        self.assertTrue(second.has_previous)
        self.assertFalse(second.has_next)

    def test_favorite_search_treats_wildcards_literally_and_casefolds_unicode(
        self,
    ) -> None:
        percent = self.database.add_favorite(1, "100% Yogurt", 70, 5, 2, 8, 1)
        underscore = self.database.add_favorite(1, "A_B", 70, 5, 2, 8, 2)
        unicode_name = self.database.add_favorite(1, "ЙОГУРТ", 70, 5, 2, 8, 3)

        self.assertEqual(
            (percent.favorite_id,),
            tuple(x.favorite_id for x in self.database.search_favorites(1, "%")),
        )
        self.assertEqual(
            (underscore.favorite_id,),
            tuple(x.favorite_id for x in self.database.search_favorites(1, "_")),
        )
        self.assertEqual(
            (unicode_name.favorite_id,),
            tuple(x.favorite_id for x in self.database.search_favorites(1, "йогурт")),
        )

    def test_favorite_search_matches_all_fragments_in_any_order(self) -> None:
        first = self.database.add_favorite(1, "Бедро куриное", 170, 20, 10, 0)
        second = self.database.add_favorite(
            1, "Куриное бедро запечённое", 190, 20, 12, 0
        )
        self.database.add_favorite(1, "Куриное филе", 110, 20, 3, 0)
        self.database.add_favorite(2, "Бедро куриное", 170, 20, 10, 0)
        expected = [first.favorite_id, second.favorite_id]
        for query in (
            "куриное бедро",
            "БЕД КУР",
            "  кур\tбед  ",
            "дро рин",
            "кур кур бед",
        ):
            with self.subTest(query=query):
                self.assertEqual(
                    [
                        item.favorite_id
                        for item in self.database.search_favorites(1, query)
                    ],
                    expected,
                )
        self.assertEqual(self.database.search_favorites(1, "кур рыба"), ())
        self.assertEqual(
            [
                item.favorite_id
                for item in self.database.search_favorites(
                    1, "кур бед", limit=1, offset=1
                )
            ],
            expected[1:],
        )

    def test_stats_preserve_unknown_macros(self) -> None:
        session = self.database.start_session(
            1,
            30,
            SessionState.WAIT_CARBS,
            now_utc=1,
            draft_name=None,
            calories_per_100g=100.0,
            serving_grams=100.0,
        )
        self.database.complete_food_draft(session, 1_704_067_200)

        stats = self.database.stats(1, 1_704_067_200, 1_704_153_600)

        self.assertIsNone(stats.protein)
        self.assertIsNone(stats.fat)
        self.assertIsNone(stats.carbs)

    def test_daily_breakdown_groups_by_local_day_newest_first(self) -> None:
        first = self.ready_food_session(chat_id=20, name=None)
        second = self.ready_food_session(chat_id=21, name=None)
        self.database.complete_food_draft(first, 1_704_067_200)  # 2024-01-01 UTC
        self.database.complete_food_draft(second, 1_704_240_000)  # 2024-01-03 UTC

        page = self.database.daily_breakdown(1, 1_704_067_200, 1_704_326_400, "UTC")

        self.assertEqual(
            (date(2024, 1, 3), date(2024, 1, 1)),
            tuple(item.day for item in page.items),
        )
        self.assertAlmostEqual(100.0, page.items[0].calories)
        self.assertAlmostEqual(4.0, page.items[0].protein)
        self.assertAlmostEqual(8.0, page.items[0].fat)
        self.assertAlmostEqual(12.0, page.items[0].carbs)
        self.assertFalse(page.has_previous)
        self.assertFalse(page.has_next)

    def test_daily_breakdown_paginates_logged_days(self) -> None:
        for day in range(8):  # 2024-01-01 .. 2024-01-08 UTC
            self.database.add_entry(
                1, 1_704_067_200 + day * 86_400, "Rice", 250.0, 40.0
            )

        first = self.database.daily_breakdown(
            1, 1_704_067_200, 1_704_758_400, "UTC", 0, 7
        )
        second = self.database.daily_breakdown(
            1, 1_704_067_200, 1_704_758_400, "UTC", 7, 7
        )

        self.assertEqual(7, len(first.items))
        self.assertEqual(date(2024, 1, 8), first.items[0].day)
        self.assertFalse(first.has_previous)
        self.assertTrue(first.has_next)
        self.assertEqual(
            (date(2024, 1, 1),),
            tuple(item.day for item in second.items),
        )
        self.assertTrue(second.has_previous)
        self.assertFalse(second.has_next)

    def test_daily_breakdown_marks_partial_macro_coverage(self) -> None:
        first = self.database.start_session(
            1,
            31,
            SessionState.WAIT_CARBS,
            now_utc=1,
            calories_per_100g=100.0,
            serving_grams=100.0,
            protein_per_100g=10.0,
        )
        second = self.database.start_session(
            1,
            32,
            SessionState.WAIT_CARBS,
            now_utc=1,
            calories_per_100g=100.0,
            serving_grams=100.0,
        )
        self.database.complete_food_draft(first, 1_704_067_200)
        self.database.complete_food_draft(second, 1_704_067_201)

        page = self.database.daily_breakdown(1, 1_704_067_200, 1_704_153_600, "UTC")

        day = page.items[0]
        self.assertEqual(2, day.entry_count)
        self.assertAlmostEqual(200.0, day.calories)
        self.assertAlmostEqual(10.0, day.protein)
        self.assertEqual(1, day.protein_coverage)
        self.assertIsNone(day.fat)
        self.assertEqual(0, day.fat_coverage)


class DailyGoalTests(DatabaseTestCase):
    def test_daily_goal_roundtrip_and_removal(self) -> None:
        self.assertIsNone(self.database.get_daily_goal(1))
        self.database.set_daily_goal(1, 2000.0, 2)
        self.assertEqual(2000.0, self.database.get_daily_goal(1))
        self.database.set_daily_goal(1, None, 3)
        self.assertIsNone(self.database.get_daily_goal(1))

    def test_goal_session_completion_is_atomic(self) -> None:
        session = self.database.start_session(
            1, 10, SessionState.WAIT_GOAL, now_utc=1_700_000_100
        )

        self.database.complete_goal_session(session, 1800.0, 1_700_000_101)

        self.assertEqual(1800.0, self.database.get_daily_goal(1))
        self.assertIsNone(self.database.get_session(1, 10))

    def test_invalid_goals_are_rejected_before_storage(self) -> None:
        for goal in (0.0, -1.0, 50_001.0, math.nan):
            with self.subTest(goal=goal):
                with self.assertRaises(ValidationError):
                    self.database.set_daily_goal(1, goal, 2)
        self.assertIsNone(self.database.get_daily_goal(1))

    def test_goal_for_unknown_user_raises(self) -> None:
        with self.assertRaises(NotFound):
            self.database.set_daily_goal(999, 2000.0, 2)


class GoalsTests(DatabaseTestCase):
    def test_goals_roundtrip_and_calorie_goal_compatibility(self) -> None:
        self.assertEqual(Goals(), self.database.get_goals(1))
        self.database.set_goals(1, Goals(2000.0, 150.0, None, 200.0), 2)
        self.assertEqual(Goals(2000.0, 150.0, None, 200.0), self.database.get_goals(1))
        self.assertEqual(2000.0, self.database.get_daily_goal(1))
        # The calorie-only setter leaves macro goals alone.
        self.database.set_daily_goal(1, 1800.0, 3)
        self.assertEqual(Goals(1800.0, 150.0, None, 200.0), self.database.get_goals(1))

    def test_goal_session_merges_changes_and_remove_clears_all(self) -> None:
        self.database.set_goals(1, Goals(2000.0, 150.0, 70.0, None), 2)
        session = self.database.start_session(
            1, 10, SessionState.WAIT_GOAL, now_utc=1_700_000_100
        )
        goals = self.database.complete_goals_session(
            session, {"calories": 1800.0, "fat": None}, 1_700_000_101
        )
        self.assertEqual(Goals(1800.0, 150.0, None, None), goals)
        self.assertEqual(goals, self.database.get_goals(1))
        self.assertIsNone(self.database.get_session(1, 10))

        session = self.database.start_session(
            1, 10, SessionState.WAIT_GOAL, now_utc=1_700_000_102
        )
        self.assertEqual(
            Goals(), self.database.complete_goals_session(session, None, 1_700_000_103)
        )
        self.assertEqual(Goals(), self.database.get_goals(1))

    def test_goal_session_requires_the_current_session(self) -> None:
        session = self.database.start_session(
            1, 10, SessionState.WAIT_GOAL, now_utc=1_700_000_100
        )
        self.database.clear_session(1, 10)
        with self.assertRaises(StateConflict):
            self.database.complete_goals_session(session, {"protein": 120.0})
        self.assertEqual(Goals(), self.database.get_goals(1))

    def test_invalid_macro_goals_are_rejected_before_storage(self) -> None:
        for goals in (Goals(protein=0.0), Goals(fat=2001.0), Goals(carbs=math.nan)):
            with self.subTest(goals=goals):
                with self.assertRaises(ValidationError):
                    self.database.set_goals(1, goals, 2)
        self.assertEqual(Goals(), self.database.get_goals(1))
        with self.assertRaises(sqlite3.IntegrityError):
            with self.database._connect() as connection:
                connection.execute(
                    "UPDATE users SET protein_goal = -1 WHERE user_id = 1"
                )


class NotificationSettingsTests(DatabaseTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.database.set_timezone(1, "Europe/Moscow", 1)

    def test_defaults_are_off(self) -> None:
        settings = self.database.get_notification_settings(1)
        self.assertIsNone(settings.reminder_minute)
        self.assertFalse(settings.weekly_summary)
        self.assertEqual([], self.database.notification_candidates())

    def test_reminder_session_sets_time_and_is_atomic(self) -> None:
        session = self.database.start_session(
            1, 10, SessionState.WAIT_REMINDER_TIME, now_utc=1_700_000_100
        )
        settings = self.database.complete_reminder_session(session, 21 * 60, 1)
        self.assertEqual(21 * 60, settings.reminder_minute)
        self.assertEqual(
            21 * 60, self.database.get_notification_settings(1).reminder_minute
        )
        self.assertIsNone(self.database.get_session(1, 10))
        self.assertEqual(
            [1], [c.user_id for c in self.database.notification_candidates()]
        )
        with self.assertRaises(ValidationError):
            self.database.set_reminder(1, 24 * 60, 2)

    def test_users_without_timezone_are_not_candidates(self) -> None:
        self.database.set_reminder(2, 21 * 60, 2)
        self.assertEqual(
            [], [c.user_id for c in self.database.notification_candidates()]
        )

    def test_unreadable_stored_day_counts_as_never_sent(self) -> None:
        with self.database._connect() as connection:
            connection.execute("UPDATE users SET reminder_sent_day = 'garbage'")
        self.assertIsNone(self.database.get_notification_settings(1).reminder_sent_day)

    def test_weight_range_returns_first_and_last(self) -> None:
        self.assertEqual((None, None), self.database.weight_range(1, 0, 10_000))
        first = self.database.add_weight(1, 100, 80.0)
        self.database.add_weight(1, 200, 79.5)
        last = self.database.add_weight(1, 300, 79.0)
        self.database.add_weight(1, 20_000, 70.0)
        self.assertEqual((first, last), self.database.weight_range(1, 0, 10_000))


class QuickEntryTests(DatabaseTestCase):
    def test_add_entry_scales_and_stores(self) -> None:
        entry = self.database.add_entry(
            1, 1_700_000_100, "Rice", 250.0, 40.0, 10.0, 20.0, 30.0
        )

        stored = self.database.get_entry(1, entry.entry_id)

        self.assertEqual("Rice", stored.name)
        self.assertAlmostEqual(100.0, stored.nutrition.calories)
        self.assertAlmostEqual(4.0, stored.nutrition.protein)
        self.assertEqual(1_700_000_100, stored.eaten_at_utc)

    def test_add_entry_rejects_invalid_nutrition(self) -> None:
        with self.assertRaises(ValidationError):
            self.database.add_entry(1, 1_700_000_100, "Rice", -1.0, 40.0)

    def test_find_favorite_by_name_casefolds_and_scopes_to_owner(self) -> None:
        self.database.add_favorite(1, "Гречка", 313.0, 12.0, 3.0, 62.0, 1)

        self.assertIsNotNone(self.database.find_favorite_by_name(1, "  гречка "))
        self.assertIsNone(self.database.find_favorite_by_name(2, "гречка"))
        self.assertIsNone(self.database.find_favorite_by_name(1, "рис"))

    def test_find_favorite_by_name_prefers_the_newest_duplicate(self) -> None:
        self.database.add_favorite(1, "Rice", 200.0, None, None, None, 1)
        newest = self.database.add_favorite(1, "rice", 250.0, None, None, None, 2)

        found = self.database.find_favorite_by_name(1, "RICE")

        self.assertEqual(newest.favorite_id, found.favorite_id)

    def test_recent_templates_deduplicate_names_case_insensitively(self) -> None:
        self.database.add_entry(1, 100, "Rice", 250.0, 40.0)
        self.database.add_entry(1, 200, "Buckwheat", 313.0, 50.0)
        self.database.add_entry(1, 300, None, 100.0, 100.0)
        latest_rice = self.database.add_entry(1, 400, "rice", 250.0, 80.0)

        templates = self.database.recent_entry_templates(1, 10)

        self.assertEqual(
            (latest_rice.entry_id,),
            tuple(t.entry_id for t in templates if (t.name or "").casefold() == "rice"),
        )
        self.assertEqual(["rice", "Buckwheat"], [t.name for t in templates])


class RecentAndEditTests(DatabaseTestCase):
    def make_entry(self, **overrides: object):
        values = {
            "user_id": 1,
            "eaten_at_utc": 1_700_000_100,
            "name": "Rice",
            "calories_per_100g": 250.0,
            "grams": 40.0,
            "protein_per_100g": 10.0,
            "fat_per_100g": 20.0,
            "carbs_per_100g": 30.0,
        }
        values.update(overrides)
        return self.database.add_entry(**values)

    def test_use_selected_entry_repeats_with_new_grams(self) -> None:
        source = self.make_entry()
        self.database.start_session(
            1,
            10,
            SessionState.WAIT_RECENT_GRAMS,
            now_utc=1_700_000_101,
            selected_entry_id=source.entry_id,
        )

        entry = self.database.use_selected_entry(1, 10, 80.0, 1_700_000_102)

        self.assertEqual("Rice", entry.name)
        self.assertAlmostEqual(200.0, entry.nutrition.calories)
        self.assertAlmostEqual(8.0, entry.nutrition.protein)
        self.assertIsNone(self.database.get_session(1, 10))

    def test_use_selected_entry_defaults_to_the_source_serving(self) -> None:
        source = self.make_entry()
        self.database.start_session(
            1,
            10,
            SessionState.WAIT_RECENT_GRAMS,
            now_utc=1_700_000_101,
            selected_entry_id=source.entry_id,
        )

        entry = self.database.use_selected_entry(1, 10, None, 1_700_000_102)

        self.assertAlmostEqual(40.0, entry.nutrition.grams)
        self.assertAlmostEqual(100.0, entry.nutrition.calories)

    def test_update_entry_amount_recomputes_totals(self) -> None:
        source = self.make_entry()
        self.database.start_session(
            1,
            10,
            SessionState.WAIT_ENTRY_GRAMS,
            now_utc=1_700_000_101,
            selected_entry_id=source.entry_id,
        )

        self.database.update_entry_amount(1, 10, 80.0, 1_700_000_102)

        stored = self.database.get_entry(1, source.entry_id)
        self.assertAlmostEqual(80.0, stored.nutrition.grams)
        self.assertAlmostEqual(200.0, stored.nutrition.calories)
        self.assertAlmostEqual(8.0, stored.nutrition.protein)
        self.assertIsNone(self.database.get_session(1, 10))

    def test_update_entry_time_moves_the_entry(self) -> None:
        source = self.make_entry()
        self.database.start_session(
            1,
            10,
            SessionState.WAIT_ENTRY_TIME,
            now_utc=1_700_000_101,
            selected_entry_id=source.entry_id,
        )

        self.database.update_entry_time(1, 10, 1_600_000_000, 1_700_000_102)

        stored = self.database.get_entry(1, source.entry_id)
        self.assertEqual(1_600_000_000, stored.eaten_at_utc)
        self.assertAlmostEqual(100.0, stored.nutrition.calories)
        self.assertIsNone(self.database.get_session(1, 10))

    def test_entry_amendments_require_the_matching_owner(self) -> None:
        source = self.make_entry()
        self.database.start_session(
            2,
            20,
            SessionState.WAIT_ENTRY_GRAMS,
            now_utc=1_700_000_101,
            selected_entry_id=source.entry_id,
        )

        with self.assertRaises(NotFound):
            self.database.update_entry_amount(2, 20, 80.0, 1_700_000_102)

        stored = self.database.get_entry(1, source.entry_id)
        self.assertAlmostEqual(40.0, stored.nutrition.grams)

    def test_wrong_session_state_blocks_entry_amendments(self) -> None:
        source = self.make_entry()
        self.database.start_session(
            1,
            10,
            SessionState.WAIT_ENTRY_TIME,
            now_utc=1_700_000_101,
            selected_entry_id=source.entry_id,
        )

        with self.assertRaises(StateConflict):
            self.database.update_entry_amount(1, 10, 80.0, 1_700_000_102)


class SchemaTests(DatabaseTestCase):
    def test_foreign_keys_are_enabled_for_every_connection(self) -> None:
        self.assertTrue(self.database.foreign_keys_enabled())
        with self.assertRaises(sqlite3.IntegrityError):
            self.database.add_favorite(999, "Rice", 100, 1, 1, 1, 1)

    def test_schema_initialization_is_idempotent(self) -> None:
        self.database.initialize()
        self.assertTrue(self.database.foreign_keys_enabled())

    GOAL_COLUMN_LINE = (
        "    daily_calorie_goal REAL NULL CHECK (daily_calorie_goal IS NULL "
        "OR (daily_calorie_goal > 0 AND daily_calorie_goal <= 50000)),\n"
    )
    ENTRY_COLUMN_LINE = "    selected_entry_id INTEGER NULL,\n"
    PROMPT_COLUMN_LINE = (
        "    prompt_pending INTEGER NOT NULL DEFAULT 0 "
        "CHECK (prompt_pending IN (0, 1)),\n"
    )
    MESSAGE_COLUMN_LINE = "    last_message_id INTEGER NULL,\n"

    def _historic_schema(self, version: int, *removed_lines: str) -> str:
        schema = V3_SCHEMA.replace(
            "PRAGMA user_version = 3;", f"PRAGMA user_version = {version};"
        )
        for line in removed_lines:
            self.assertIn(line, schema)
            schema = schema.replace(line, "")
        return schema

    def test_version_one_sessions_are_migrated_with_delivery_fields(self) -> None:
        version_one_path = Path(self.temporary_directory.name) / "version-one.db"
        version_one_schema = self._historic_schema(
            1,
            self.PROMPT_COLUMN_LINE,
            self.MESSAGE_COLUMN_LINE,
            self.ENTRY_COLUMN_LINE,
            self.GOAL_COLUMN_LINE,
        )
        with sqlite3.connect(version_one_path) as connection:
            connection.executescript(version_one_schema)
            connection.execute(
                """
                INSERT INTO users(user_id, created_at_utc, updated_at_utc)
                VALUES (1, 1, 1)
                """
            )
            connection.execute(
                """
                INSERT INTO sessions(user_id, chat_id, state, updated_at_utc)
                VALUES (1, 10, 'wait_calories', 1)
                """
            )

        migrated = Database(version_one_path)
        migrated.initialize()
        session = migrated.get_session(1, 10)

        self.assertFalse(session.prompt_pending)
        self.assertIsNone(session.last_message_id)
        self.assertIsNone(session.selected_entry_id)
        self.assertIsNone(migrated.get_daily_goal(1))

    def test_version_two_schema_gains_goal_and_entry_columns(self) -> None:
        version_two_path = Path(self.temporary_directory.name) / "version-two.db"
        version_two_schema = self._historic_schema(
            2, self.ENTRY_COLUMN_LINE, self.GOAL_COLUMN_LINE
        )
        with sqlite3.connect(version_two_path) as connection:
            connection.executescript(version_two_schema)
            connection.execute(
                """
                INSERT INTO users(user_id, created_at_utc, updated_at_utc)
                VALUES (1, 1, 1)
                """
            )
            connection.execute(
                """
                INSERT INTO sessions(user_id, chat_id, state, updated_at_utc)
                VALUES (1, 10, 'wait_grams', 1)
                """
            )

        migrated = Database(version_two_path)
        migrated.initialize()
        with sqlite3.connect(version_two_path) as connection:
            version = connection.execute("PRAGMA user_version").fetchone()[0]

        self.assertEqual(SCHEMA_VERSION, version)
        self.assertEqual("wait_grams", migrated.get_session(1, 10).state.value)
        migrated.set_daily_goal(1, 2000.0, 2)
        self.assertEqual(2000.0, migrated.get_daily_goal(1))

    def test_partially_applied_version_one_migration_is_recovered(self) -> None:
        version_one_path = (
            Path(self.temporary_directory.name) / "partial-version-one.db"
        )
        partial_schema = self._historic_schema(
            1,
            self.MESSAGE_COLUMN_LINE,
            self.ENTRY_COLUMN_LINE,
            self.GOAL_COLUMN_LINE,
        )
        with sqlite3.connect(version_one_path) as connection:
            connection.executescript(partial_schema)

        migrated = Database(version_one_path)
        migrated.initialize()
        with sqlite3.connect(version_one_path) as connection:
            version = connection.execute("PRAGMA user_version").fetchone()[0]
            session_columns = {
                row[1] for row in connection.execute("PRAGMA table_info(sessions)")
            }
            user_columns = {
                row[1] for row in connection.execute("PRAGMA table_info(users)")
            }

        self.assertEqual(SCHEMA_VERSION, version)
        self.assertIn("prompt_pending", session_columns)
        self.assertIn("last_message_id", session_columns)
        self.assertIn("selected_entry_id", session_columns)
        self.assertIn("draft_unit", session_columns)
        self.assertIn("daily_calorie_goal", user_columns)

    def test_version_three_database_is_rebuilt_to_v4_preserving_data(self) -> None:
        version_three_path = Path(self.temporary_directory.name) / "version-three.db"
        with sqlite3.connect(version_three_path) as connection:
            connection.executescript(V3_SCHEMA)
            connection.execute(
                "INSERT INTO users(user_id, timezone, created_at_utc, updated_at_utc) "
                "VALUES (1, 'Europe/Moscow', 1, 1)"
            )
            connection.execute(
                """
                INSERT INTO food_entries(
                    entry_id, user_id, eaten_at_utc, name, grams, calories,
                    protein, fat, carbs
                ) VALUES (7, 1, 1700000100, 'Rice', 40.0, 100.0, 4.0, 8.0, 12.0)
                """
            )
            connection.execute(
                """
                INSERT INTO favorite_foods(
                    favorite_id, user_id, name, name_key, calories_per_100g,
                    protein_per_100g, fat_per_100g, carbs_per_100g,
                    created_at_utc, updated_at_utc
                ) VALUES (3, 1, 'Rice', 'rice', 250.0, 10.0, 20.0, 30.0, 1, 1)
                """
            )
            connection.execute(
                """
                INSERT INTO sessions(user_id, chat_id, state, selected_favorite_id,
                    updated_at_utc)
                VALUES (1, 10, 'wait_favorite_grams', 3, 1700000000)
                """
            )

        migrated = Database(version_three_path)
        migrated.initialize()
        with sqlite3.connect(version_three_path) as connection:
            version = connection.execute("PRAGMA user_version").fetchone()[0]
            table_names = {
                row[0]
                for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                )
            }

        self.assertEqual(SCHEMA_VERSION, version)
        self.assertIn("weights", table_names)
        entry = migrated.get_entry(1, 7)
        self.assertEqual("Rice", entry.name)
        self.assertEqual(40.0, entry.nutrition.grams)
        self.assertIsNone(entry.nutrition.servings)
        favorite = migrated.get_favorite(1, 3)
        self.assertEqual("100g", favorite.unit)
        self.assertIsNone(favorite.serving_grams)
        session = migrated.get_session(1, 10)
        self.assertEqual(SessionState.WAIT_FAVORITE_GRAMS, session.state)
        self.assertEqual(3, session.selected_favorite_id)
        self.assertTrue(migrated.foreign_keys_enabled())
        migrated.add_weight(1, 1_700_000_200, 82.5)
        self.assertEqual(82.5, migrated.latest_weight(1).weight_kg)

    def test_nan_favorite_macro_is_rejected(self) -> None:
        with self.assertRaises(ValidationError):
            self.database.add_favorite(1, "Rice", 100, math.nan, None, None, 1)

    def test_v5_upgrade_preserves_entries_weights_and_chat_session(self):
        self.database.set_timezone(1, "Europe/Moscow")
        entry = self.database.add_entry(1, 1700000100, "Rice", 100, 40)
        weight = self.database.add_weight(1, 1700000100, 80)
        session = self.database.start_session(1, 1, SessionState.WAIT_FOOD_NAME)
        with sqlite3.connect(self.database.path) as connection:
            connection.executescript(
                "DROP TABLE web_operations; DROP TABLE web_deleted_entries; PRAGMA user_version=5;"
            )
        self.database.initialize()
        self.database.initialize()
        self.assertEqual(self.database.get_entry(1, entry.entry_id), entry)
        self.assertEqual(self.database.latest_weight(1), weight)
        self.assertEqual(self.database.get_session(1, 1), session)
        with sqlite3.connect(self.database.path) as connection:
            self.assertEqual(
                connection.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION
            )
            self.assertEqual(
                connection.execute("PRAGMA integrity_check").fetchone()[0], "ok"
            )
            self.assertEqual(
                connection.execute("SELECT count(*) FROM web_operations").fetchone()[0],
                0,
            )

    def test_v10_database_gains_goal_and_notification_columns(self) -> None:
        v10_path = Path(self.temporary_directory.name) / "version-ten.db"

        class StopAtV10(Exception):
            pass

        def stop(connection: sqlite3.Connection) -> None:
            raise StopAtV10

        # Build an exact v10 database by running the real chain up to v10.
        with mock.patch.object(database_module, "_upgrade_v10_to_v11", stop):
            with self.assertRaises(StopAtV10):
                Database(v10_path).initialize()
        with sqlite3.connect(v10_path) as connection:
            self.assertEqual(
                10, connection.execute("PRAGMA user_version").fetchone()[0]
            )
            connection.execute(
                "INSERT INTO users(user_id, timezone, daily_calorie_goal, "
                "created_at_utc, updated_at_utc) VALUES (1, 'Europe/Moscow', 2000, 1, 1)"
            )
            connection.execute(
                "INSERT INTO food_entries(user_id, eaten_at_utc, name, grams, calories) "
                "VALUES (1, 1700000100, 'Rice', 40, 100)"
            )
        connection.close()

        migrated = Database(v10_path)
        migrated.initialize()
        with sqlite3.connect(v10_path) as connection:
            version = connection.execute("PRAGMA user_version").fetchone()[0]
            integrity = connection.execute("PRAGMA integrity_check").fetchone()[0]
            columns = {row[1] for row in connection.execute("PRAGMA table_info(users)")}
        connection.close()
        self.assertEqual(SCHEMA_VERSION, version)
        self.assertEqual("ok", integrity)
        self.assertLessEqual(
            {
                "protein_goal",
                "fat_goal",
                "carbs_goal",
                "reminder_minute",
                "reminder_sent_day",
                "weekly_summary",
                "summary_sent_week",
            },
            columns,
        )
        self.assertEqual(Goals(calories=2000.0), migrated.get_goals(1))
        settings = migrated.get_notification_settings(1)
        self.assertIsNone(settings.reminder_minute)
        self.assertFalse(settings.weekly_summary)
        self.assertEqual("Rice", migrated.page_entries(1, 0, 2**40).items[0].name)
        migrated.set_goals(1, Goals(2000.0, 150.0, 70.0, 250.0), 2)
        migrated.set_reminder(1, 21 * 60, 2)
        with self.assertRaises(sqlite3.IntegrityError):
            with migrated._connect() as connection:
                connection.execute("UPDATE users SET reminder_minute = 1440")
        with self.assertRaises(sqlite3.IntegrityError):
            with migrated._connect() as connection:
                connection.execute("UPDATE users SET weekly_summary = 2")

        # Re-running the step over an already migrated table is a no-op.
        with sqlite3.connect(v10_path) as connection:
            connection.execute("PRAGMA user_version = 10")
        connection.close()
        migrated.initialize()
        self.assertEqual(Goals(2000.0, 150.0, 70.0, 250.0), migrated.get_goals(1))
        self.assertEqual(21 * 60, migrated.get_notification_settings(1).reminder_minute)

    def test_v11_database_gains_the_body_profile(self) -> None:
        v11_path = Path(self.temporary_directory.name) / "version-eleven.db"

        class StopAtV11(Exception):
            pass

        with mock.patch.object(
            database_module, "_upgrade_v11_to_v12", side_effect=StopAtV11
        ):
            with self.assertRaises(StopAtV11):
                Database(v11_path).initialize()
        with sqlite3.connect(v11_path) as connection:
            self.assertEqual(
                11, connection.execute("PRAGMA user_version").fetchone()[0]
            )
            connection.execute(
                "INSERT INTO users(user_id, timezone, reminder_minute, protein_goal, "
                "created_at_utc, updated_at_utc) VALUES (1, 'UTC', 1260, 150, 1, 1)"
            )
        connection.close()

        migrated = Database(v11_path)
        migrated.initialize()
        with sqlite3.connect(v11_path) as connection:
            version = connection.execute("PRAGMA user_version").fetchone()[0]
            integrity = connection.execute("PRAGMA integrity_check").fetchone()[0]
        connection.close()
        self.assertEqual((SCHEMA_VERSION, "ok"), (version, integrity))
        self.assertEqual(Goals(protein=150.0), migrated.get_goals(1))
        self.assertEqual(1260, migrated.get_notification_settings(1).reminder_minute)
        self.assertIsNone(migrated.get_body_profile(1))
        body = BodyProfile("female", 1990, 165.5, "light", "lose", 0.5)
        migrated.set_body_profile(1, body, 2)
        for assignment in (
            "body_sex = 'other'",
            "body_birth_year = 1800",
            "body_height_cm = 10",
            "body_activity = 'none'",
            "body_target = 'win'",
            "body_rate_kg_week = 1.5",
        ):
            with self.subTest(assignment), self.assertRaises(sqlite3.IntegrityError):
                with migrated._connect() as connection:
                    connection.execute(f"UPDATE users SET {assignment}")

        # Re-running the step over an already migrated table is a no-op.
        with sqlite3.connect(v11_path) as connection:
            connection.execute("PRAGMA user_version = 11")
        connection.close()
        migrated.initialize()
        self.assertEqual(body, migrated.get_body_profile(1))
        migrated.set_body_profile(1, None)
        self.assertIsNone(migrated.get_body_profile(1))
        self.assertIsNone(migrated.get_body_profile(404))
        with self.assertRaises(NotFound):
            migrated.set_body_profile(404, body)

    def test_fresh_database_has_the_goal_columns(self) -> None:
        self.database.set_goals(1, Goals(protein=100.0), 2)
        self.assertEqual(Goals(protein=100.0), self.database.get_goals(1))
        with sqlite3.connect(self.path) as connection:
            version = connection.execute("PRAGMA user_version").fetchone()[0]
        connection.close()
        self.assertEqual(SCHEMA_VERSION, version)

    def test_unversioned_legacy_schema_is_rejected(self) -> None:
        legacy_path = Path(self.temporary_directory.name) / "legacy.db"
        with sqlite3.connect(legacy_path) as connection:
            connection.execute(
                "CREATE TABLE users(user_id INTEGER PRIMARY KEY, state INTEGER)"
            )

        with self.assertRaisesRegex(RuntimeError, "legacy schema"):
            Database(legacy_path).initialize()

    def _initialize_concurrently(self, path: Path, workers: int = 6) -> list[str]:
        """Start like the bot and the Mini App server do: all at once."""
        barrier = threading.Barrier(workers)
        errors: list[str] = []

        def start() -> None:
            barrier.wait()
            try:
                Database(path).initialize()
            except Exception as exc:  # collected for the assertion message
                errors.append(repr(exc))

        threads = [threading.Thread(target=start) for _ in range(workers)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        return errors

    def test_concurrent_initialize_of_a_fresh_database(self) -> None:
        for attempt in range(10):
            path = Path(self.temporary_directory.name) / f"fresh-{attempt}.db"
            self.assertEqual(self._initialize_concurrently(path), [])
            with closing(sqlite3.connect(path)) as connection, connection:
                self.assertEqual(
                    connection.execute("PRAGMA user_version").fetchone()[0],
                    SCHEMA_VERSION,
                )
                self.assertEqual(
                    connection.execute("PRAGMA journal_mode").fetchone()[0], "wal"
                )

    def test_concurrent_initialize_migrates_an_old_database_once(self) -> None:
        for attempt in range(5):
            path = Path(self.temporary_directory.name) / f"old-{attempt}.db"
            with closing(sqlite3.connect(path)) as connection, connection:
                connection.executescript(V3_SCHEMA)
                connection.execute(
                    "INSERT INTO users(user_id, created_at_utc, updated_at_utc) VALUES (1, 1, 1)"
                )
                connection.execute(
                    """
                    INSERT INTO favorite_foods(
                        favorite_id, user_id, name, name_key, calories_per_100g,
                        created_at_utc, updated_at_utc
                    ) VALUES (3, 1, 'Rice', 'rice', 250.0, 1, 1)
                    """
                )
            self.assertEqual(self._initialize_concurrently(path), [])
            migrated = Database(path)
            self.assertEqual("Rice", migrated.get_favorite(1, 3).name)
            with closing(sqlite3.connect(path)) as connection, connection:
                self.assertEqual(
                    connection.execute("PRAGMA user_version").fetchone()[0],
                    SCHEMA_VERSION,
                )
                self.assertEqual(
                    connection.execute("PRAGMA foreign_key_check").fetchall(), []
                )

    def test_failed_v4_foreign_key_check_leaves_version_three(self) -> None:
        path = Path(self.temporary_directory.name) / "dangling.db"
        with closing(sqlite3.connect(path)) as connection, connection:
            connection.executescript(V3_SCHEMA)
            connection.execute(
                "INSERT INTO users(user_id, created_at_utc, updated_at_utc) VALUES (1, 1, 1)"
            )
            # Foreign keys are off in this raw connection: a dangling reference.
            connection.execute(
                """
                INSERT INTO sessions(user_id, chat_id, state, selected_favorite_id,
                    updated_at_utc)
                VALUES (1, 10, 'wait_favorite_grams', 404, 1)
                """
            )

        for _ in range(2):  # the failure is not accepted on the next start
            with self.assertRaisesRegex(RuntimeError, "foreign key violations"):
                Database(path).initialize()
            with closing(sqlite3.connect(path)) as connection, connection:
                self.assertEqual(
                    connection.execute("PRAGMA user_version").fetchone()[0], 3
                )
                tables = {
                    row[0]
                    for row in connection.execute(
                        "SELECT name FROM sqlite_master WHERE type = 'table'"
                    )
                }
                self.assertNotIn("weights", tables)
                self.assertFalse(any(name.endswith("_v4") for name in tables))

    def _downgrade_to_v9(self) -> sqlite3.Connection:
        """The live database as v9 had it: no unique favorite names."""
        connection = sqlite3.connect(self.path)
        connection.executescript(
            "DROP INDEX favorites_user_name_key_idx; PRAGMA user_version = 9;"
        )
        return connection

    def test_v10_upgrade_resolves_duplicate_favorites_without_losing_data(
        self,
    ) -> None:
        insert = """
            INSERT INTO favorite_foods(
                favorite_id, user_id, name, name_key, unit, serving_grams,
                calories_per_100g, protein_per_100g, fat_per_100g, carbs_per_100g,
                created_at_utc, updated_at_utc
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, 1)
        """
        connection = self._downgrade_to_v9()
        try:
            connection.executemany(
                insert,
                [
                    # A double tap: the same values twice.
                    (1, 1, "Rice", "rice", "100g", None, 250, 10, 20, 30),
                    (2, 1, "rice", "rice", "100g", None, 250, 10, 20, 30),
                    # The same name with different values, and a taken suffix.
                    (3, 1, "Oats", "oats", "100g", None, 370, None, None, None),
                    (4, 1, "OATS", "oats", "100g", None, 380, None, None, None),
                    (5, 1, "Oats (2)", "oats (2)", "100g", None, 1, None, None, None),
                    # The recipe's favorite wins over a newer plain namesake.
                    (6, 1, "Plov", "plov", "100g", None, 140, None, None, None),
                    (7, 1, "plov", "plov", "100g", None, 140, None, None, None),
                    (8, 1, "Bar", "bar", "serving", 50, 200, None, None, None),
                    # Another owner's namesake is not a duplicate.
                    (9, 2, "Rice", "rice", "100g", None, 1, None, None, None),
                ],
            )
            connection.execute(
                """
                INSERT INTO recipes(recipe_id, user_id, name, name_key, favorite_id,
                    created_at_utc, updated_at_utc)
                VALUES (1, 1, 'Plov', 'plov', 6, 1, 1)
                """
            )
            connection.execute(
                """
                INSERT INTO sessions(user_id, chat_id, state, selected_favorite_id,
                    revision, updated_at_utc)
                VALUES (1, 10, 'wait_favorite_grams', 1, 4, 1),
                       (1, 11, 'wait_favorite_grams', 7, 0, 1)
                """
            )
            connection.commit()
        finally:
            connection.close()

        self.database.initialize()

        def names(user_id: int) -> dict[int, str]:
            return {
                item.favorite_id: item.name
                for item in self.database.page_favorites(user_id, 0, 50).items
            }

        self.assertEqual(
            names(1),
            {
                2: "rice",
                3: "Oats (3)",
                4: "OATS",
                5: "Oats (2)",
                6: "Plov",
                8: "Bar",
            },
        )
        self.assertEqual(names(2), {9: "Rice"})
        self.assertEqual(370, self.database.get_favorite(1, 3).calories_per_100g)
        # Workflows that had picked a merged duplicate now hold the survivor,
        # under a new revision so a stale handler cannot write the old id back.
        rice_session = self.database.get_session(1, 10)
        self.assertEqual(2, rice_session.selected_favorite_id)
        self.assertEqual(5, rice_session.revision)
        self.assertEqual(6, self.database.get_session(1, 11).selected_favorite_id)
        with closing(sqlite3.connect(self.path)) as connection, connection:
            self.assertEqual(
                connection.execute(
                    "SELECT favorite_id FROM recipes WHERE recipe_id = 1"
                ).fetchone()[0],
                6,
            )
            self.assertEqual(
                connection.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION
            )
            self.assertEqual(
                connection.execute("PRAGMA foreign_key_check").fetchall(), []
            )
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute(
                    insert, (10, 1, "RICE", "rice", "100g", None, 1) + (None,) * 3
                )

    def test_concurrent_saves_of_a_new_name_create_one_favorite(self) -> None:
        workers = 8
        barrier = threading.Barrier(workers)
        results: list[tuple[int, bool]] = []
        errors: list[str] = []

        def save(index: int) -> None:
            barrier.wait()
            try:
                favorite, created = self.database.save_favorite(
                    1,
                    "Rice" if index % 2 else "rice",
                    "100g",
                    250.0 + index,
                    10,
                    20,
                    30,
                )
                results.append((favorite.favorite_id, created))
            except Exception as exc:  # collected for the assertion message
                errors.append(repr(exc))

        threads = [threading.Thread(target=save, args=(i,)) for i in range(workers)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        self.assertEqual(errors, [])
        self.assertEqual(len({favorite_id for favorite_id, _ in results}), 1)
        self.assertEqual([created for _, created in results].count(True), 1)
        self.assertEqual(len(self.database.page_favorites(1, 0, 50).items), 1)

    def test_every_favorite_save_path_updates_an_existing_name(self) -> None:
        first = self.database.add_favorite(1, "Rice", 250.0, 10.0, 20.0, 30.0, 1)
        again = self.database.add_favorite(1, "RICE", 200.0, None, None, None, 2)
        self.assertEqual(first.favorite_id, again.favorite_id)
        self.assertEqual(200.0, again.calories_per_100g)
        self.database.start_session(
            1,
            10,
            SessionState.WAIT_SAVE_FAVORITE,
            now_utc=3,
            draft_name="rice",
            calories_per_100g=180.0,
        )
        saved = self.database.save_session_as_favorite(1, 10, 4)
        self.assertEqual(first.favorite_id, saved.favorite_id)
        self.assertEqual(180.0, saved.calories_per_100g)
        self.assertEqual(1, len(self.database.page_favorites(1, 0, 50).items))


if __name__ == "__main__":
    unittest.main()
