"""Mini App endpoints for quick logging, settings, export and the goal plan."""

import asyncio
import importlib.util
import json
import logging
import tempfile
import time
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

if importlib.util.find_spec("aiohttp") is None:
    raise unittest.SkipTest("Install .[miniapp] to test the Mini App")

from aiohttp import ClientConnectionError, web
from aiohttp.test_utils import TestClient, TestServer

from kcaloriebot import web as web_module
from kcaloriebot.chat_files import (
    ChatFile,
    ChatUnavailable,
    ExportBusy,
    Exporter,
    SendFailed,
    TelegramFiles,
)
from kcaloriebot.config import Settings
from kcaloriebot.database import Database
from kcaloriebot.domain import SessionState, canonical_timezone, local_datetime
from kcaloriebot.web import COMMON_TIMEZONES, build_web_app
from kcaloriebot.web_store import copied_time, entry_data, favorite_data
from tests.test_web import TOKEN, signed

DAY = 86400


class ApiTestCase(unittest.IsolatedAsyncioTestCase):
    zone = "Europe/Moscow"

    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.store = Database(Path(self.directory.name) / "test.db")
        self.sent = []
        self.send_error = None

        async def send(chat_id, file):
            if self.send_error is not None:
                raise self.send_error
            self.sent.append((chat_id, file))

        self.settings = Settings(TOKEN, self.store.path, logging.INFO)
        self.client = TestClient(
            TestServer(build_web_app(self.settings, self.store, send_file=send))
        )
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)
        self.store.set_timezone(123, self.zone)
        self.store.set_timezone(999, "UTC")
        self.now = int(time.time())

    async def call(self, method, path, data=None, *, key=None, user=123, status=200):
        response = await self.client.request(
            method,
            path,
            json=data,
            headers={
                "Authorization": "tma " + signed(user),
                "Idempotency-Key": key or str(uuid4()),
            },
        )
        body = await response.json()
        self.assertEqual(response.status, status, body)
        if status >= 400:
            self.assertRegex(body["error"], "[а-я]")
        return body

    def local(self, epoch=None):
        moment = local_datetime(self.now if epoch is None else epoch, self.zone)
        return moment.strftime("%Y-%m-%dT%H:%M")

    def count(self, table, user=123):
        with self.store._connect() as connection:
            return connection.execute(
                f"SELECT count(*) FROM {table} WHERE user_id=?", (user,)
            ).fetchone()[0]


class BatchTests(ApiTestCase):
    path = "/api/entries/batch"

    def batch(self, **extra):
        return {
            "eaten_at": self.local(),
            "items": [
                {"name": "Каша", "calories": 100, "protein": 4, "grams": 250},
                {
                    "name": "Сырник",
                    "unit": "serving",
                    "calories": 150,
                    "protein": None,
                    "amount": 3,
                    "serving_grams": 60,
                },
            ],
            **extra,
        }

    async def test_saves_everything_once(self):
        data, key = self.batch(weight_kg=80.5), str(uuid4())
        first = await self.call("POST", self.path, data, key=key, status=201)
        again = await self.call("POST", self.path, data, key=key, status=201)
        self.assertEqual(first, again)
        self.assertEqual(
            [item["name"] for item in first["entries"]], ["Каша", "Сырник"]
        )
        porridge, pancakes = (item["nutrition"] for item in first["entries"])
        self.assertEqual((porridge["calories"], porridge["grams"]), (250, 250))
        self.assertEqual(
            (pancakes["calories"], pancakes["servings"], pancakes["grams"]),
            (450, 3, 180),
        )
        self.assertEqual(first["weight"]["weight_kg"], 80.5)
        self.assertEqual((self.count("food_entries"), self.count("weights")), (2, 1))
        await self.call("POST", self.path, self.batch(), key=key, status=409)
        # The entries are ordinary ones: they can be deleted by their version.
        entry = first["entries"][0]
        await self.call(
            "DELETE",
            f"/api/entries/{entry['entry_id']}",
            {"version": entry["version"]},
        )
        saved = await self.call(
            "POST", self.path, self.batch(weight_kg=None), status=201
        )
        self.assertIsNone(saved["weight"])

    async def test_all_or_nothing(self):
        good = self.batch()["items"]
        for change in (
            {"items": []},
            {"items": good * 16},
            {"items": {}},
            {"items": [*good, "еда"]},
            {"items": [*good, {"name": "Без веса", "calories": 5}]},
            {"items": [*good, {"name": "Х", "calories": 5, "grams": 0}]},
            {"items": [*good, {"name": "Х", "calories": 5, "grams": 5, "x": 1}]},
            {"items": [*good, {"name": "", "calories": 5, "grams": 5}]},
            {"weight_kg": 0},
            {"weight_kg": "80"},
            {"eaten_at": None},
            {"eaten_at": self.local(self.now + 2 * DAY)},
            {"user_id": 999},
        ):
            with self.subTest(change=change):
                await self.call("POST", self.path, self.batch(**change), status=400)
        bad = [*good, {"name": "Х", "calories": 5, "grams": -1}]
        body = await self.call("POST", self.path, self.batch(items=bad), status=400)
        self.assertIn("Продукт 3", body["error"])
        self.assertEqual((self.count("food_entries"), self.count("weights")), (0, 0))

    async def test_a_failure_halfway_rolls_back(self):
        insert, calls = Database._insert_entry, []

        def fail_second(*args):
            calls.append(args)
            if len(calls) == 2:
                raise RuntimeError("disk")
            return insert(*args)

        key = str(uuid4())
        with (
            patch(
                "kcaloriebot.web_store.WebStore._insert_entry",
                staticmethod(fail_second),
            ),
            self.assertLogs("kcaloriebot.web", logging.ERROR),
        ):
            await self.call("POST", self.path, self.batch(), key=key, status=500)
        self.assertEqual((len(calls), self.count("food_entries")), (2, 0))
        # The failed attempt did not use the key up.
        await self.call("POST", self.path, self.batch(), key=key, status=201)


class CopyTests(ApiTestCase):
    path = "/api/entries/copy"

    def test_time_of_day_across_clock_changes(self):
        def utc(*parts):
            return int(datetime(*parts, tzinfo=timezone.utc).timestamp())

        zone, later = "America/New_York", utc(2027, 1, 1)
        summer = utc(2026, 7, 1, 12, 15, 30)  # 08:15:30 in New York
        self.assertEqual(
            copied_time(summer, date(2026, 12, 1), zone, later),
            utc(2026, 12, 1, 13, 15, 30),
        )
        night = utc(2026, 7, 1, 6, 30)  # 02:30, skipped on March 8
        copied = copied_time(night, date(2026, 3, 8), zone, later)
        self.assertEqual(
            local_datetime(copied, zone).strftime("%Y-%m-%d %H:%M"), "2026-03-08 03:30"
        )
        repeated = utc(2026, 11, 1, 6, 30)  # the second 01:30 of that night
        self.assertEqual(
            copied_time(repeated, date(2026, 11, 2), zone, later),
            utc(2026, 11, 2, 6, 30),
        )
        self.assertEqual(
            copied_time(repeated, date(2026, 11, 1), zone, later), repeated
        )
        # Later today becomes now.
        now = utc(2026, 7, 2, 11)
        self.assertEqual(copied_time(summer, date(2026, 7, 2), zone, now), now)

    async def test_copies_a_meal_exactly_once(self):
        yesterday = local_datetime(self.now, self.zone) - timedelta(days=1)
        morning = int(yesterday.replace(hour=0, minute=0, second=1).timestamp())
        late = int(yesterday.replace(hour=23, minute=59).timestamp())
        first = self.store.add_entry(123, morning, "Каша", 100, 250, 4)
        second = self.store.add_serving_entry(123, late, "Чай", 30, 2)
        today = self.local()[:10]
        data = {"entry_ids": [second.entry_id, first.entry_id], "day": today}
        key = str(uuid4())
        result = await self.call("POST", self.path, data, key=key, status=201)
        again = await self.call("POST", self.path, data, key=key, status=201)
        self.assertEqual(result, again)
        self.assertEqual(self.count("food_entries"), 4)
        copies = result["entries"]
        self.assertEqual([item["name"] for item in copies], ["Каша", "Чай"])
        self.assertEqual(copies[0]["nutrition"], entry_data(first)["nutrition"])
        self.assertEqual(copies[1]["nutrition"], entry_data(second)["nutrition"])
        self.assertEqual(self.local(copies[0]["eaten_at_utc"]), today + "T00:00")
        # 23:59 is still ahead today (or is just now).
        self.assertLessEqual(copies[1]["eaten_at_utc"], int(time.time()))
        self.assertEqual(self.local(copies[1]["eaten_at_utc"])[:10], today)

    async def test_refuses_foreign_missing_and_invalid(self):
        mine = self.store.add_entry(123, self.now, "Моё", 100, 100)
        foreign = self.store.add_entry(999, self.now, "Чужое", 100, 100)
        today = self.local()[:10]
        for ids in ([mine.entry_id, foreign.entry_id], [mine.entry_id, 10**6]):
            await self.call(
                "POST", self.path, {"entry_ids": ids, "day": today}, status=404
            )
        tomorrow = self.local(self.now + DAY)[:10]
        for data in (
            {"entry_ids": [], "day": today},
            {"entry_ids": [mine.entry_id] * 2, "day": today},
            {"entry_ids": list(range(1, 102)), "day": today},
            {"entry_ids": [str(mine.entry_id)], "day": today},
            {"entry_ids": [True], "day": today},
            {"entry_ids": mine.entry_id, "day": today},
            {"entry_ids": [mine.entry_id], "day": tomorrow},
            {"entry_ids": [mine.entry_id], "day": "2021-01-01"},
            {"entry_ids": [mine.entry_id], "day": "вчера"},
            {"entry_ids": [mine.entry_id], "day": 5},
            {"entry_ids": [mine.entry_id]},
        ):
            with self.subTest(data=data):
                await self.call("POST", self.path, data, status=400)
        self.assertEqual(self.count("food_entries"), 1)
        self.assertEqual(self.count("food_entries", 999), 1)


class FavoriteTests(ApiTestCase):
    def edited(self, favorite, **changes):
        return {
            "version": favorite_data(favorite)["version"],
            "name": favorite.name,
            "unit": "100g",
            "calories": 350,
            "protein": 12,
            "fat": None,
            "carbs": 60,
            "serving_grams": None,
            **changes,
        }

    async def test_edit_and_delete(self):
        favorite = self.store.add_favorite(123, "Гречка", 300, 10, 3, 60)
        path = f"/api/favorites/{favorite.favorite_id}"
        data, key = self.edited(favorite, name="Гречка сухая"), str(uuid4())
        saved = await self.call("PATCH", path, data, key=key)
        self.assertEqual(await self.call("PATCH", path, data, key=key), saved)
        self.assertEqual(
            (saved["name"], saved["calories_per_100g"], saved["fat_per_100g"]),
            ("Гречка сухая", 350, None),
        )
        self.assertIsNone(saved["recipe_id"])
        self.assertIsNotNone(self.store.find_favorite_by_name(123, "ГРЕЧКА СУХАЯ"))
        self.assertIsNone(self.store.find_favorite_by_name(123, "Гречка"))
        # The version that was just replaced is stale for everyone else.
        await self.call("PATCH", path, data, status=409)
        await self.call("DELETE", path, {"version": data["version"]}, status=409)
        self.assertEqual(
            await self.call("DELETE", path, {"version": saved["version"]}),
            {"ok": True},
        )
        await self.call("DELETE", path, {"version": saved["version"]}, status=404)

    async def test_validation_names_and_owner(self):
        favorite = self.store.add_favorite(123, "Гречка", 300, 10, 3, 60)
        other = self.store.add_favorite(123, "Рис", 340, 7, 1, 75)
        foreign = self.store.add_favorite(999, "Секрет", 340, 7, 1, 75)
        path = f"/api/favorites/{favorite.favorite_id}"
        for change in (
            {"name": "РИС"},
            {"name": " "},
            {"name": None},
            {"unit": "kg"},
            {"calories": None},
            {"calories": 10001},
            {"protein": 60, "carbs": 50},
            {"extra": 1},
            {"unit": "serving", "serving_grams": -1},
        ):
            with self.subTest(change=change):
                await self.call(
                    "PATCH", path, self.edited(favorite, **change), status=400
                )
        incomplete = self.edited(favorite)
        del incomplete["fat"]
        await self.call("PATCH", path, incomplete, status=400)
        self.assertEqual(self.store.get_favorite(123, favorite.favorite_id), favorite)
        # Another user's name is free, and only the letter case may change.
        await self.call("PATCH", path, self.edited(favorite, name="секрет"))
        await self.call(
            "PATCH",
            f"/api/favorites/{other.favorite_id}",
            self.edited(other, name="РИС"),
        )
        path = f"/api/favorites/{foreign.favorite_id}"
        await self.call("PATCH", path, self.edited(foreign), status=404)
        version = favorite_data(foreign)["version"]
        await self.call("DELETE", path, {"version": version}, status=404)
        self.assertEqual(self.store.get_favorite(999, foreign.favorite_id), foreign)

    async def test_a_unit_change_ends_the_bot_dialog_that_asks_for_grams(self):
        favorite = self.store.add_favorite(123, "Сырник", 200, 10, 3, 20)
        path = f"/api/favorites/{favorite.favorite_id}"

        def ask():
            return self.store.start_session(
                123,
                123,
                SessionState.WAIT_FAVORITE_GRAMS,
                selected_favorite_id=favorite.favorite_id,
            )

        session = ask()
        saved = await self.call("PATCH", path, self.edited(favorite))
        self.assertEqual(self.store.get_session(123, 123), session)
        data = self.edited(
            favorite,
            version=saved["version"],
            unit="serving",
            protein=150,
            serving_grams=60,
        )
        saved = await self.call("PATCH", path, data)
        self.assertEqual((saved["unit"], saved["serving_grams"]), ("serving", 60))
        self.assertIsNone(self.store.get_session(123, 123))
        ask()
        await self.call("DELETE", path, {"version": saved["version"]})
        self.assertIsNone(self.store.get_session(123, 123))

    async def test_recipe_owned_favorites_are_edited_through_the_recipe(self):
        result = await self.call(
            "POST",
            "/api/recipes",
            {
                "name": "Борщ",
                "ingredients": [{"name": "Свёкла", "grams": 100, "calories": 40}],
            },
            status=201,
        )
        self.store.add_favorite(123, "Рис", 340, 7, 1, 75)
        for path in ("/api/favorites", "/api/favorites?q=р"):
            items = (await self.call("GET", path))["items"]
            self.assertEqual(
                {item["name"]: item["recipe_id"] for item in items},
                {"Борщ": result["recipe"]["recipe_id"], "Рис": None},
            )
        favorite = self.store.find_favorite_by_name(123, "Борщ")
        path = f"/api/favorites/{favorite.favorite_id}"
        body = await self.call("PATCH", path, self.edited(favorite), status=409)
        self.assertIn("блюд", body["error"])
        version = favorite_data(favorite)["version"]
        await self.call("DELETE", path, {"version": version}, status=409)
        self.assertEqual(self.store.get_favorite(123, favorite.favorite_id), favorite)


class FoodsTests(ApiTestCase):
    async def test_one_item_per_name_with_the_best_source(self):
        await self.call(
            "POST",
            "/api/recipes",
            {
                "name": "Борщ",
                "ingredients": [{"name": "Свёкла", "grams": 100, "calories": 40}],
            },
            status=201,
        )
        self.store.add_favorite(123, "Гречка", 330, 12, 3, 62)
        self.store.save_favorite(123, "Сырник", "serving", 150, 9, None, None, 60)
        self.store.add_entry(123, self.now - 60, "борщ", 90, 350)
        self.store.add_entry(123, self.now - 50, "ГРЕЧКА", 100, 200)
        self.store.add_entry(123, self.now - 40, "Гречка", 110, 180, 4)
        self.store.add_entry(123, self.now - 30, "Сырник", 250, 170)
        self.store.add_serving_entry(123, self.now - 20, "Чай", 30, 2)
        self.store.add_entry(999, self.now, "Чужая еда", 100, 100)
        self.store.add_favorite(999, "Чужое избранное", 100, None, None, None)
        items = (await self.call("GET", "/api/foods"))["items"]
        self.assertEqual(len(items), 4)
        found = {item["name"]: item for item in items}
        self.assertEqual(
            {name: item["source"] for name, item in found.items()},
            {
                "Борщ": "recipe",
                "Гречка": "favorite",
                "Сырник": "favorite",
                "Чай": "recent",
            },
        )
        soup, grain = found["Борщ"], found["Гречка"]
        # The recipe's values, the amount from the diary.
        self.assertEqual(
            (soup["values"]["calories"], soup["amount"], soup["calories"]),
            (40, 350, 140),
        )
        self.assertEqual((grain["amount"], grain["calories"]), (180, 594))
        # Logged by weight last time, but the favorite counts servings.
        self.assertEqual(
            (found["Сырник"]["unit"], found["Сырник"]["amount"]), ("serving", 1)
        )
        self.assertEqual(found["Сырник"]["serving_grams"], 60)
        self.assertEqual(found["Чай"]["amount"], 2)
        self.assertEqual(
            found["Чай"]["values"],
            {"calories": 30, "protein": None, "fat": None, "carbs": None},
        )
        # What the list says can be logged with the favorite's version.
        await self.call(
            "POST",
            "/api/entries",
            {
                "favorite_id": grain["id"],
                "favorite_version": grain["version"],
                "amount": 100,
                "eaten_at": self.local(),
            },
            status=201,
        )

    async def test_order_search_and_limit(self):
        for day in range(3):
            self.store.add_entry(123, self.now - day * DAY, "Кофе", 50, 200)
        self.store.add_entry(123, self.now - 200 * DAY, "Окрошка", 60, 300)
        for _ in range(4):
            self.store.add_entry(123, self.now - 100 * DAY, "Арбуз", 30, 300)
        self.store.add_entry(123, self.now, "Чёрный хлеб", 230, 40)
        self.store.add_entry(123, self.now, "Хлеб белый", 260, 40)

        async def search(query, user=123):
            response = await self.client.get(
                "/api/foods",
                params={"q": query},
                headers={"Authorization": "tma " + signed(user)},
            )
            self.assertEqual(response.status, 200)
            return [item["name"] for item in (await response.json())["items"]]

        names = await search("")
        self.assertEqual(names[0], "Кофе")
        self.assertEqual(names[-2:], ["Арбуз", "Окрошка"])
        self.assertEqual(await search("ХЛЕБ"), ["Хлеб белый", "Чёрный хлеб"])
        self.assertEqual(await search("  хле чер "), ["Чёрный хлеб"])
        self.assertEqual(await search("%"), [])
        self.assertEqual(await search("", 555), [])
        await self.call("GET", "/api/foods?q=" + "a" * 201, status=400)
        for number in range(40):
            self.store.add_entry(123, self.now, f"Еда {number}", 100, 100)
        # A favorite just saved and used is not lost among them.
        self.store.add_favorite(123, "Новое избранное", 100, None, None, None)
        self.store.add_entry(123, self.now, "Новое избранное", 100, 70)
        names = await search("")
        self.assertEqual(len(names), 30)
        self.assertIn("Новое избранное", names[:2])


class StatisticsTests(ApiTestCase):
    async def test_averages_per_logged_day_and_goals(self):
        self.store.add_entry(123, self.now - DAY, "А", 100, 100, 10, None, 20)
        self.store.add_entry(123, self.now - DAY, "Б", 100, 100, None, None, 20)
        self.store.add_entry(123, self.now - 3 * DAY, "В", 400, 100, 20, None, 20)
        await self.call(
            "PUT",
            "/api/profile",
            {"goals": {"calories": 2000, "protein": 120, "fat": None, "carbs": None}},
        )
        data = await self.call("GET", "/api/statistics?period=week")
        self.assertEqual(
            data["averages"],
            {"calories": 300, "protein": 15, "fat": None, "carbs": 30},
        )
        # Protein is a lower bound; the coverage says so.
        self.assertEqual(
            (data["totals"]["protein_coverage"], data["totals"]["coverage_total"]),
            (2, 3),
        )
        self.assertEqual(data["goals"]["protein"], 120)
        self.assertEqual(data["days"][5]["protein"], 10)
        self.assertEqual(data["days"][5]["protein_coverage"], 1)
        self.assertIsNone(data["days"][6]["carbs"])
        empty = await self.call("GET", "/api/statistics?period=week", user=999)
        self.assertEqual(set(empty["averages"].values()), {None})

    async def test_weight_periods_and_trend(self):
        for back, value in ((400, 100), (60, 90), (20, 80), (20, 82), (0, 80)):
            self.store.add_weight(123, self.now - back * DAY, value)
        self.store.add_weight(999, self.now, 150)
        month = await self.call("GET", "/api/weights")
        self.assertEqual(month["period"], 30)
        self.assertEqual([item["weight_kg"] for item in month["days"]], [81, 80])
        # The 90 kg before the window still pull the first shown day up.
        self.assertAlmostEqual(month["days"][0]["trend"], 81.165, places=2)
        self.assertLess(month["days"][1]["trend"], month["days"][0]["trend"])
        quarter = await self.call("GET", "/api/weights?period=90")
        self.assertEqual(len(quarter["days"]), 3)
        self.assertEqual(quarter["days"][0]["trend"], 90)
        year = await self.call("GET", "/api/weights?period=365")
        self.assertEqual((len(year["days"]), len(year["items"])), (3, 5))
        for period in ("7", "abc", "-30", "31"):
            await self.call("GET", f"/api/weights?period={period}", status=400)


class SettingsTests(ApiTestCase):
    async def test_reminder_and_weekly_summary(self):
        data = await self.call("GET", "/api/settings")
        self.assertIn("Europe/Moscow", data.pop("timezones"))
        self.assertEqual(
            data,
            {
                "timezone": self.zone,
                "reminder": None,
                "weekly_summary": False,
                "ai": False,
                "food_search": True,
            },
        )
        self.assertFalse((await self.call("GET", "/api/diary"))["ai"])
        await self.call("PUT", "/api/profile", {"reminder": "00:00"})
        await self.call("PUT", "/api/profile", {"weekly_summary": True})
        data = await self.call("GET", "/api/settings")
        self.assertEqual((data["reminder"], data["weekly_summary"]), ("00:00", True))
        # A time that has passed today, and the last week, are not sent at once.
        saved = self.store.get_notification_settings(123)
        self.assertEqual(saved.reminder_sent_day.isoformat(), self.local()[:10])
        self.assertIsNotNone(saved.summary_sent_week)
        await self.call("PUT", "/api/profile", {"reminder": None})
        await self.call("PUT", "/api/profile", {"weekly_summary": False})
        data = await self.call("GET", "/api/settings")
        self.assertEqual((data["reminder"], data["weekly_summary"]), (None, False))
        for bad in (
            {"reminder": "24:00"},
            {"reminder": "9:00"},
            {"reminder": 540},
            {"weekly_summary": 1},
            {"weekly_summary": None},
            {"reminder": "21:00", "weekly_summary": True},
        ):
            await self.call("PUT", "/api/profile", bad, status=400)
        self.assertIsNone(self.store.get_notification_settings(123).reminder_minute)

    async def test_timezones(self):
        for name in COMMON_TIMEZONES:
            self.assertEqual(canonical_timezone(name), name)
        self.assertEqual(len(set(COMMON_TIMEZONES)), len(COMMON_TIMEZONES))
        await self.call("PUT", "/api/profile", {"timezone": "Pacific/Apia"})
        data = await self.call("GET", "/api/settings")
        self.assertEqual(data["timezones"][0], data["timezone"])
        # A user the bot has never seen.
        data = await self.call("GET", "/api/settings", user=555)
        self.assertIsNone(data["timezone"])
        await self.call(
            "PUT", "/api/profile", {"reminder": "21:00"}, user=555, status=400
        )

    async def test_body_profile_and_goal_plan(self):
        body = {
            "sex": "male",
            "birth_year": 1986,
            "height_cm": 180,
            "activity": "moderate",
            "target": "lose",
            "rate_kg_week": 0.3,
        }
        data = await self.call("GET", "/api/goal-plan")
        self.assertEqual((data["body"], data["plan"]), (None, None))
        self.assertTrue(data["reason"])
        for change in (
            {"sex": "x"},
            {"sex": []},
            {"birth_year": 1800},
            {"birth_year": 2100},
            {"birth_year": 1986.5},
            {"birth_year": True},
            {"height_cm": 90},
            {"height_cm": "180"},
            {"activity": "none"},
            {"target": None},
            {"rate_kg_week": 1.1},
            {"rate_kg_week": -0.1},
            {"extra": 1},
        ):
            await self.call(
                "PUT", "/api/profile", {"body": {**body, **change}}, status=400
            )
        await self.call("PUT", "/api/profile", {"body": body})
        data = await self.call("GET", "/api/goal-plan")
        self.assertEqual(data["body"], body)
        self.assertIn("вес", data["reason"])
        for back in range(29):
            self.store.add_weight(123, self.now - back * DAY, 80)
            if back:
                self.store.add_entry(123, self.now - back * DAY, "Еда", 250, 1000)
        # Today is not over yet and must not count.
        self.store.add_entry(123, self.now, "Еда", 9000, 1000)
        self.store.add_weight(999, self.now, 150)
        data = await self.call("GET", "/api/goal-plan")
        self.assertEqual(data["weight_kg"], 80)
        self.assertEqual(data["adaptive"]["days_logged"], 28)
        plan = data["plan"]
        self.assertEqual((plan["method"], plan["tdee"]), ("adaptive", 2500))
        self.assertEqual(plan["calories"], 2170)
        # Applying the plan is the ordinary goal request.
        goals = {key: plan[key] for key in ("calories", "protein", "fat", "carbs")}
        await self.call("PUT", "/api/profile", {"goals": goals})
        self.assertIsNone((await self.call("GET", "/api/goal-plan", user=999))["plan"])
        await self.call("PUT", "/api/profile", {"body": None})
        self.assertIsNone((await self.call("GET", "/api/goal-plan"))["body"])
        await self.call("GET", "/api/goal-plan", user=555, status=400)


class ExportTests(ApiTestCase):
    async def test_sends_own_history_once_per_request(self):
        self.assertEqual(await self.call("POST", "/api/export", {}), {"sent": []})
        self.store.add_entry(123, self.now, "Каша", 100, 250)
        self.store.add_weight(123, self.now, 80)
        self.store.add_entry(999, self.now, "Чужая", 100, 250)
        key = str(uuid4())
        results = await asyncio.gather(
            *[self.call("POST", "/api/export", {}, key=key) for _ in range(3)]
        )
        self.assertEqual(results, [{"sent": ["food", "weight"]}] * 3)
        self.assertEqual([chat for chat, _ in self.sent], [123, 123])
        food, weight = (file for _, file in self.sent)
        self.assertIn("Каша", food.data.decode("utf-8-sig"))
        self.assertNotIn("Чужая", food.data.decode("utf-8-sig"))
        self.assertIn("80", weight.data.decode("utf-8-sig"))
        self.assertTrue(food.filename.endswith(".csv"))
        await self.call("POST", "/api/export", {"chat_id": 999}, status=400)
        await self.call("POST", "/api/export", {})
        await self.call("POST", "/api/export", {}, status=429)
        await self.call("POST", "/api/export", {}, user=555, status=400)

    async def test_failures_are_explained(self):
        self.store.add_weight(123, self.now, 80)
        self.send_error = ChatUnavailable()
        body = await self.call("POST", "/api/export", {}, status=409)
        self.assertIn("Запустить", body["error"])
        self.send_error = SendFailed("HTTP 500")
        with self.assertLogs("kcaloriebot.web", logging.WARNING):
            await self.call("POST", "/api/export", {}, status=503)

    async def test_one_export_at_a_time(self):
        release = asyncio.Event()

        async def slow(_chat, _file):
            await release.wait()

        self.store.add_weight(123, self.now, 80)
        exporter = Exporter(self.store, slow)
        first = asyncio.create_task(exporter.run(123, "a"))
        await asyncio.sleep(0)
        with self.assertRaises(ExportBusy):
            await exporter.run(123, "b")
        release.set()
        self.assertEqual(await first, ["weight"])
        await exporter.close()


class TelegramFilesTests(unittest.IsolatedAsyncioTestCase):
    async def send(self, status, body, error=None):
        class Response:
            async def __aenter__(self):
                if error is not None:
                    raise error
                return self

            async def __aexit__(self, *_exc):
                return None

            async def json(self, content_type):
                return json.loads(body)

        Response.status = status

        class Session:
            def post(self, url, data):
                self.url, self.data = url, data
                return Response()

        sender = TelegramFiles("123:secret")
        sender.session = Session()
        await sender(42, ChatFile("food", "food.csv", b"x", "Подпись"))
        return sender.session

    async def test_upload_reaches_a_server(self):
        received = {}

        async def handler(request):
            form = await request.post()
            document = form["document"]
            received.update(
                chat=form["chat_id"],
                caption=form["caption"],
                name=document.filename,
                data=document.file.read(),
            )
            return web.json_response({"ok": True})

        app = web.Application()
        app.router.add_post("/bot{token}/sendDocument", handler)
        server = TestServer(app)
        await server.start_server()
        self.addAsyncCleanup(server.close)
        sender = TelegramFiles("1:x", str(server.make_url("/")) + "bot{}/sendDocument")
        await sender(42, ChatFile("food", "food.csv", "Каша".encode(), "Дневник"))
        self.assertEqual(
            received,
            {
                "chat": "42",
                "caption": "Дневник",
                "name": "food.csv",
                "data": "Каша".encode(),
            },
        )
        await server.close()
        with self.assertRaises(SendFailed) as caught:
            await sender(42, ChatFile("food", "food.csv", b"x", ""))
        self.assertNotIn("1:x", str(caught.exception))
        await sender.close()

    async def test_outcomes_never_reveal_the_token(self):
        session = await self.send(200, '{"ok": true}')
        self.assertTrue(session.url.endswith("/bot123:secret/sendDocument"))
        for status, body in (
            (403, '{"ok": false, "description": "Forbidden: bot was blocked"}'),
            (400, '{"ok": false, "description": "Bad Request: chat not found"}'),
        ):
            with self.assertRaises(ChatUnavailable):
                await self.send(status, body)
        url = "https://api.telegram.org/bot123:secret/sendDocument"
        for status, body, error in (
            (500, "null", None),
            (200, "[]", None),
            (429, '{"ok": false, "description": "Too Many Requests"}', None),
            (200, "<html>", None),
            (200, "", ClientConnectionError(url)),
            (200, "", asyncio.TimeoutError(url)),
        ):
            with self.subTest(status=status, body=body):
                with self.assertRaises(SendFailed) as caught:
                    await self.send(status, body, error)
                self.assertNotIn("secret", str(caught.exception))
                self.assertIsNone(caught.exception.__context__)


class StaticTests(ApiTestCase):
    async def test_flat_files_by_type_and_policy(self):
        response = await self.client.get("/")
        policy = response.headers["Content-Security-Policy"]
        self.assertIn("img-src 'self' data: blob:;", policy)
        self.assertIn("media-src 'self' blob:;", policy)
        static = Path(self.directory.name) / "static"
        static.mkdir()
        for name in ("index.html", "scan.js", "zxing.wasm", "i.svg", "L.txt", "x.py"):
            (static / name).write_bytes(b"data")
        (static / "sub.js").mkdir()
        with patch.object(web_module, "STATIC", static):
            app = build_web_app(self.settings, self.store)
        client = TestClient(TestServer(app))
        await client.start_server()
        self.addAsyncCleanup(client.close)
        for name, kind in (
            ("scan.js", "text/javascript"),
            ("zxing.wasm", "application/wasm"),
            ("i.svg", "image/svg+xml"),
            ("L.txt", "text/plain"),
        ):
            response = await client.get("/static/" + name)
            self.assertEqual((response.status, response.content_type), (200, kind))
            self.assertEqual(response.headers["X-Content-Type-Options"], "nosniff")
        self.assertIn(
            "script-src 'self' https://telegram.org 'wasm-unsafe-eval';",
            response.headers["Content-Security-Policy"],
        )
        for name in ("x.py", "sub.js", "..%2Ftest.db", "missing.js"):
            self.assertEqual((await client.get("/static/" + name)).status, 404)


if __name__ == "__main__":
    unittest.main()
