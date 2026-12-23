"""Owner-scoped web operations, independent of the bot's conversation sessions."""

from __future__ import annotations

import hashlib
import json
import math
import re
from dataclasses import asdict
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from .database import Database, name_filter
from .domain import (
    MAX_CALORIES_PER_100G,
    MAX_ENTRY_AGE_SECONDS,
    MAX_SERVING_GRAMS,
    FavoriteFood,
    FoodEntry,
    Ingredient,
    NotFound,
    NutritionTotals,
    StateConflict,
    ValidationError,
    check_calories_per_100g,
    check_serving_grams,
    check_weight_kg,
    day_bounds,
    local_date,
    EARLIEST_DIARY_DATE,
    month_bounds,
    local_datetime,
    normalize_food_name,
    parse_entry_time,
    parse_quick_add,
    per_unit_from_totals,
    recipe_nutrition,
    scale_per_100,
    scale_per_serving,
)
from .goal_plan import (
    ADAPTIVE_DAYS,
    TREND_WARMUP_DAYS,
    goal_plan,
    weight_trend,
)

MAX_RECIPE_INGREDIENTS = 40
MAX_BATCH_ITEMS = 30
MAX_COPIED_ENTRIES = 100
MAX_FOUND_FOODS = 30
WEIGHT_PERIODS = (30, 90, 365)
# How fast a food stops being "recent" in the food search: a use counts half as
# much after this many days.
FOOD_HALF_LIFE_DAYS = 14.0
# Malformed requests are the client's error (HTTP 400); any other exception is
# ours, so the web boundary logs it and answers 500.
INVALID_INPUT = "Проверьте введённые данные и допустимые значения."


def json_text(value) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def number(data: dict, key: str, optional: bool = False) -> float | None:
    value = data.get(key)
    if optional and value is None:
        return None
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ValidationError(f"Некорректное число: {key}.")
    return float(value)


def int_param(params, key: str, default: int = 0) -> int:
    """A non-negative integer from the query string or the path."""
    raw = params.get(key)
    if raw is None:
        return default
    try:
        value = int(raw)
    except ValueError:
        raise ValidationError(INVALID_INPUT) from None
    # SQLite integers are 64-bit; a larger id or offset cannot name anything.
    if not 0 <= value < 2**63:
        raise ValidationError(INVALID_INPUT)
    return value


def entry_data(entry: FoodEntry) -> dict:
    result = asdict(entry)
    result["version"] = hashlib.sha256(json_text(result).encode()).hexdigest()
    unit, calories, protein, fat, carbs = per_unit_from_totals(entry.nutrition)
    result["unit"] = unit
    result["values"] = dict(calories=calories, protein=protein, fat=fat, carbs=carbs)
    return result


def weight_data(record) -> dict:
    result = asdict(record)
    result["version"] = hashlib.sha256(json_text(result).encode()).hexdigest()
    return result


def favorite_data(favorite: FavoriteFood, recipe_id: int | None = None) -> dict:
    """``recipe_id`` names the recipe that publishes this favorite, if any."""
    result = asdict(favorite)
    result["version"] = hashlib.sha256(json_text(result).encode()).hexdigest()
    result["recipe_id"] = recipe_id
    return result


def has_russian(text: str) -> bool:
    return any("А" <= char <= "я" for char in text)


def copied_time(eaten_at_utc: int, day: date, zone: str, now: int) -> int:
    """The same local time of day on another day, but never in the future."""
    source = local_datetime(eaten_at_utc, zone)
    if source.date() == day:
        return min(eaten_at_utc, now)
    # A time skipped by a clock change that day becomes the one just after it.
    moment = datetime.combine(day, source.time().replace(fold=0), ZoneInfo(zone))
    return min(int(moment.timestamp()), now)


def food_key(name: str) -> str:
    """Names compared as a person would: ignoring case and ё versus е."""
    return name.casefold().replace("ё", "е")


def recipe_data(recipe, ingredients) -> dict:
    """A recipe with the nutrition of the whole dish and of 100 g of it."""
    items = [
        {
            "name": row["name"],
            "grams": row["grams"],
            "calories": row["calories_per_100g"],
            "protein": row["protein_per_100g"],
            "fat": row["fat_per_100g"],
            "carbs": row["carbs_per_100g"],
        }
        for row in ingredients
    ]
    result = {
        "recipe_id": recipe["recipe_id"],
        "name": recipe["name"],
        "cooked_grams": recipe["cooked_grams"],
        "updated_at_utc": recipe["updated_at_utc"],
        "ingredients": items,
    }
    result["version"] = hashlib.sha256(json_text(result).encode()).hexdigest()
    nutrition = recipe_nutrition(
        tuple(ingredient(item) for item in items), recipe["cooked_grams"]
    )
    result["totals"] = {
        "raw_grams": nutrition.raw_grams,
        "grams": nutrition.grams,
        "calories": nutrition.calories,
        "protein": nutrition.protein,
        "fat": nutrition.fat,
        "carbs": nutrition.carbs,
    }
    result["per_100g"] = dict(
        zip(("calories", "protein", "fat", "carbs"), nutrition.per_100g())
    )
    result["incomplete"] = list(nutrition.incomplete)
    return result


def ingredient(item: dict) -> Ingredient:
    return Ingredient(
        item["name"],
        item["grams"],
        item["calories"],
        item["protein"],
        item["fat"],
        item["carbs"],
    )


def entry_time(raw, zone: str, now: int, existing: FoodEntry | None = None) -> int:
    if not isinstance(raw, str):
        raise ValidationError("Укажите дату и время записи.")
    try:
        parsed = datetime.strptime(raw, "%Y-%m-%dT%H:%M")
    except ValueError:
        raise ValidationError("Укажите дату и время записи.") from None
    if (
        existing
        and local_datetime(existing.eaten_at_utc, zone).strftime("%Y-%m-%dT%H:%M")
        == raw
    ):
        return existing.eaten_at_utc
    epoch = parse_entry_time(parsed.strftime("%Y-%m-%d %H:%M"), zone, now)
    if local_datetime(epoch, zone).replace(tzinfo=None) != parsed:
        raise ValidationError("Такого местного времени нет из-за перевода часов.")
    return epoch


class WebStore(Database):
    def selected_day(self, user_id, query):
        zone = self.get_timezone(user_id)
        if zone is None:
            raise ValidationError("Сначала укажите часовой пояс.")
        today = local_date(self.now_epoch(), zone)
        try:
            day = date.fromisoformat(query.get("day", today.isoformat()))
        except ValueError:
            day = None
        if day is None or not EARLIEST_DIARY_DATE <= day <= today:
            raise ValidationError("Выберите доступную дату дневника.")
        return day, zone

    def statistics(self, user_id, query):
        day, zone = self.selected_day(user_id, query)
        period = query.get("period", "week")
        if period == "week":
            start_day = max(EARLIEST_DIARY_DATE, day - timedelta(days=6))
            end = day_bounds(day, zone).end_utc
        elif period == "month":
            start_day = day.replace(day=1)
            end = min(
                month_bounds(day.year, day.month, zone).end_utc,
                day_bounds(local_date(self.now_epoch(), zone), zone).end_utc,
            )
        else:
            raise ValidationError("Выберите неделю или месяц.")
        start = day_bounds(start_day, zone).start_utc
        end_day = local_date(end - 1, zone)
        rows = self.daily_breakdown(user_id, start, end, zone, limit=31)
        known = {item.day: item for item in rows.items}
        days = []
        cursor = start_day
        while cursor <= end_day:
            values = (
                asdict(known[cursor])
                if cursor in known
                else {
                    "entry_count": 0,
                    **dict.fromkeys(("calories", "protein", "fat", "carbs")),
                }
            )
            days.append({**values, "day": cursor.isoformat()})
            cursor += timedelta(days=1)
        totals = asdict(self.stats(user_id, start, end))
        # A macro that some entries lack is a lower bound, here as in totals,
        # whose *_coverage fields say so.
        averages = {
            key: totals[key] / len(known) if known and totals[key] is not None else None
            for key in ("calories", "protein", "fat", "carbs")
        }
        return {
            "period": period,
            "start": start_day.isoformat(),
            "end": end_day.isoformat(),
            "days": days,
            "totals": totals,
            "logged_days": len(known),
            "average_logged_day": averages["calories"],
            "averages": averages,
            "goals": asdict(self.get_goals(user_id)),
        }

    def weight_snapshot(self, user_id, query):
        day, zone = self.selected_day(user_id, query)
        offset = int_param(query, "offset")
        self._validate_page(offset, 30)
        period = int_param(query, "period", WEIGHT_PERIODS[0])
        if period not in WEIGHT_PERIODS:
            raise ValidationError("Выберите период: 30, 90 или 365 дней.")
        end = day_bounds(day, zone).end_utc
        week = day_bounds(day - timedelta(days=6), zone).start_utc
        previous = day_bounds(day - timedelta(days=13), zone).start_utc
        chart_day = day - timedelta(days=period - 1)
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM weights WHERE user_id=? AND measured_at_utc < ? ORDER BY measured_at_utc DESC, weight_id DESC LIMIT 31 OFFSET ?",
                (user_id, end, offset),
            ).fetchall()
            latest = connection.execute(
                "SELECT * FROM weights WHERE user_id=? AND measured_at_utc < ? ORDER BY measured_at_utc DESC, weight_id DESC LIMIT 1",
                (user_id, end),
            ).fetchone()
        # The trend starts before the chart, so its first days are smoothed too.
        points = self.daily_weights(
            user_id, chart_day - timedelta(days=TREND_WARMUP_DAYS), day, zone
        )
        return {
            "day": day.isoformat(),
            "period": period,
            "items": [weight_data(self._row_to_weight(row)) for row in rows[:30]],
            "offset": offset,
            "has_next": len(rows) > 30,
            "latest": weight_data(self._row_to_weight(latest)) if latest else None,
            "average": self.average_weight(user_id, week, end),
            "previous_average": self.average_weight(user_id, previous, week),
            "days": [
                {"day": point.isoformat(), "weight_kg": weight, "trend": trend}
                for (point, weight), trend in zip(points, weight_trend(points))
                if point >= chart_day
            ],
        }

    def daily_weights(
        self, user_id: int, first: date, last: date, zone: str
    ) -> list[tuple[date, float]]:
        """The mean weight of each local day with a measurement, oldest first."""
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT measured_at_utc, weight_kg FROM weights WHERE user_id=? AND measured_at_utc>=? AND measured_at_utc<? ORDER BY measured_at_utc",
                (
                    user_id,
                    day_bounds(first, zone).start_utc,
                    day_bounds(last, zone).end_utc,
                ),
            ).fetchall()
        daily = {}
        for row in rows:
            key = local_date(row["measured_at_utc"], zone)
            daily.setdefault(key, []).append(row["weight_kg"])
        return [(key, sum(values) / len(values)) for key, values in daily.items()]

    def goal_plan(self, user_id: int) -> dict:
        """The suggested daily goals; see kcaloriebot.goal_plan."""
        today, zone = self.selected_day(user_id, {})
        body = self.get_body_profile(user_id)
        latest = self.latest_weight(user_id)
        weight, age = None, 0
        if latest is not None:
            age = max(0, (today - local_date(latest.measured_at_utc, zone)).days)
            week = day_bounds(today - timedelta(days=6), zone).start_utc
            weight = (
                self.average_weight(user_id, week, day_bounds(today, zone).end_utc)
                or latest.weight_kg
            )
        first = today - timedelta(days=ADAPTIVE_DAYS)
        days = self.daily_breakdown(
            user_id,
            day_bounds(first, zone).start_utc,
            day_bounds(today, zone).start_utc,
            zone,
            limit=ADAPTIVE_DAYS,
        )
        return {
            "body": None if body is None else asdict(body),
            **goal_plan(
                body,
                weight,
                [(item.day, item.calories) for item in days.items],
                self.daily_weights(user_id, first, today, zone),
                today,
                age,
            ),
        }

    def find_foods(self, user_id: int, query: str) -> dict:
        """The user's own foods matching every word of ``query``, one per name.

        A recipe wins over a favorite and that over a logged entry, since the
        former are kept up to date on purpose; the amount is the one logged
        last. Foods used often and lately come first.
        """
        now = self.now_epoch()
        terms = food_key(query).split()

        def matches(name: str) -> bool:
            return all(term in food_key(name) for term in terms)

        def use(epoch: int) -> float:
            return 0.5 ** (max(0, now - epoch) / 86400 / FOOD_HALF_LIFE_DAYS)

        scores: dict[str, float] = {}
        latest: dict[str, int] = {}
        with self._connect() as connection:
            for row in connection.execute(
                "SELECT entry_id, name, eaten_at_utc FROM food_entries WHERE user_id=? AND name IS NOT NULL",
                (user_id,),
            ):
                key = row["name"].casefold()
                scores[key] = scores.get(key, 0.0) + use(row["eaten_at_utc"])
                latest[key] = max(latest.get(key, 0), row["entry_id"])
            favorites = [
                (self._row_to_favorite(row), row["updated_at_utc"])
                for row in connection.execute(
                    "SELECT * FROM favorite_foods WHERE user_id=? ORDER BY favorite_id DESC",
                    (user_id,),
                )
            ]
        found: dict[str, dict] = {}
        for recipe in self.recipes(user_id)["items"]:
            if matches(recipe["name"]):
                values = recipe["per_100g"]
                key = recipe["name"].casefold()
                scores[key] = scores.get(key, 0.0) + use(recipe["updated_at_utc"])
                found[key] = {
                    "source": "recipe",
                    "id": recipe["recipe_id"],
                    "version": recipe["version"],
                    "name": recipe["name"],
                    "unit": "100g",
                    # Rounding can push pure protein or sugar past 100 by a hair.
                    "values": {
                        name: value
                        if name == "calories" or value is None
                        else min(value, 100.0)
                        for name, value in values.items()
                    },
                    "serving_grams": None,
                }
        owned = self.favorite_recipes(user_id)
        for favorite, updated in favorites:
            key = favorite.name.casefold()
            # A recipe's own favorite only repeats the recipe.
            if (
                key in found
                or favorite.favorite_id in owned
                or not matches(favorite.name)
            ):
                continue
            # Saving a favorite counts as a use: a new one must not be last.
            scores[key] = scores.get(key, 0.0) + use(updated)
            found[key] = {
                "source": "favorite",
                "id": favorite.favorite_id,
                "version": favorite_data(favorite)["version"],
                "name": favorite.name,
                "unit": favorite.unit,
                "values": {
                    name: getattr(favorite, name + "_per_100g")
                    for name in ("calories", "protein", "fat", "carbs")
                },
                "serving_grams": favorite.serving_grams
                if favorite.unit == "serving"
                else None,
            }
        logged = {key for key in latest if matches(key)}
        start = " ".join(terms)
        keys = sorted(
            found.keys() | logged,
            key=lambda key: (
                not (start and food_key(key).startswith(start)),
                -scores[key],
                -latest.get(key, 0),
                key,
            ),
        )[:MAX_FOUND_FOODS]
        entries = self._entries_by_id(
            user_id, [latest[key] for key in keys if key in latest]
        )
        items = []
        for key in keys:
            entry = entries.get(latest.get(key, 0))
            item = found.get(key) or self._logged_food(entry)
            if item is None:
                # Deleted in the bot between the two queries.
                continue
            serving = item["unit"] == "serving"
            amount = None
            if entry is not None:
                nutrition = entry.nutrition
                amount = nutrition.servings
                if not serving:
                    amount = None if nutrition.servings else nutrition.grams
            item["amount"] = amount or (1.0 if serving else 100.0)
            item["calories"] = (
                item["values"]["calories"] * item["amount"] / (1 if serving else 100)
            )
            items.append(item)
        return {"items": items}

    @staticmethod
    def _logged_food(entry: FoodEntry | None) -> dict | None:
        if entry is None:
            return None
        data = entry_data(entry)
        nutrition = entry.nutrition
        return {
            "source": "recent",
            "id": entry.entry_id,
            "version": data["version"],
            "name": entry.name,
            "unit": data["unit"],
            "values": data["values"],
            "serving_grams": nutrition.grams / nutrition.servings
            if nutrition.servings and nutrition.grams
            else None,
        }

    def _entries_by_id(self, user_id: int, ids: list[int]) -> dict[int, FoodEntry]:
        with self._connect() as connection:
            return self._select_entries(connection, user_id, ids)

    def _select_entries(self, connection, user_id, ids) -> dict[int, FoodEntry]:
        """The user's entries among ``ids``; other users' are simply absent."""
        marks = ",".join("?" * len(ids))
        rows = connection.execute(
            f"SELECT * FROM food_entries WHERE user_id=? AND entry_id IN ({marks})",
            (user_id, *ids),
        ).fetchall()
        return {row["entry_id"]: self._row_to_entry(row) for row in rows}

    def mutate(self, user_id: int, key: str, action: str, data: dict) -> dict:
        """Commit the result and its replay receipt in the SAME SQLite transaction.

        Receipts are retained: even a retry after a restart or a later edit/delete
        cannot repeat the original operation. Invalid requests consume no key.
        """
        if not re.fullmatch(r"[A-Za-z0-9_-]{16,128}", key):
            raise ValidationError("Нужен корректный Idempotency-Key.")
        digest = hashlib.sha256(json_text([action, data]).encode()).hexdigest()
        now = self.now_epoch()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            receipt = connection.execute(
                "SELECT request_hash, response_json FROM web_operations WHERE user_id=? AND operation_key=?",
                (user_id, key),
            ).fetchone()
            if receipt:
                if receipt["request_hash"] != digest:
                    raise StateConflict(
                        "Этот ключ уже использован для другого запроса."
                    )
                return json.loads(receipt["response_json"])
            user = connection.execute(
                "SELECT timezone FROM users WHERE user_id=?", (user_id,)
            ).fetchone()
            if not user or not user["timezone"]:
                raise ValidationError("Сначала укажите часовой пояс.")
            result = self._apply(
                connection, user_id, action, data, user["timezone"], now
            )
            connection.execute(
                "INSERT INTO web_operations VALUES (?, ?, ?, ?, ?)",
                (user_id, key, digest, json_text(result), now),
            )
            connection.execute(
                "DELETE FROM web_deleted_entries WHERE deleted_at_utc < ?", (now - 900,)
            )
            return result

    def _owned_entry(self, connection, user_id, entry_id):
        row = connection.execute(
            "SELECT * FROM food_entries WHERE user_id=? AND entry_id=?",
            (user_id, entry_id),
        ).fetchone()
        if row is None:
            raise NotFound("Запись не найдена.")
        return self._row_to_entry(row)

    def _apply(self, connection, user_id, action, data, zone, now):
        if action.startswith("weight."):
            return self._weight(connection, user_id, action, data, zone, now)
        if action.startswith("recipe."):
            return self._recipe(connection, user_id, action, data, zone, now)
        if action == "entry.create":
            return self._create(connection, user_id, data, zone, now)
        if action == "entry.batch":
            return self._batch(connection, user_id, data, zone, now)
        if action == "entry.copy":
            return self._copy(connection, user_id, data, zone, now)
        if action.startswith("favorite."):
            return self._favorite(connection, user_id, action, data, now)
        entry_id = data.get("entry_id")
        if type(entry_id) is not int or entry_id <= 0:
            raise ValidationError("Некорректная запись.")
        if action == "entry.restore":
            row = connection.execute(
                "SELECT * FROM web_deleted_entries WHERE user_id=? AND entry_id=?",
                (user_id, entry_id),
            ).fetchone()
            if not row or now - row["deleted_at_utc"] > 900:
                raise NotFound("Время отмены удаления истекло.")
            saved = json.loads(row["entry_json"])
            totals = saved["nutrition"]
            connection.execute(
                "INSERT INTO food_entries(entry_id,user_id,eaten_at_utc,name,grams,servings,calories,protein,fat,carbs) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (
                    entry_id,
                    user_id,
                    saved["eaten_at_utc"],
                    saved["name"],
                    totals["grams"],
                    totals["servings"],
                    totals["calories"],
                    totals["protein"],
                    totals["fat"],
                    totals["carbs"],
                ),
            )
            connection.execute(
                "DELETE FROM web_deleted_entries WHERE user_id=? AND entry_id=?",
                (user_id, entry_id),
            )
            return entry_data(self._owned_entry(connection, user_id, entry_id))
        entry = self._owned_entry(connection, user_id, entry_id)
        if (
            action in ("entry.update", "entry.delete")
            and data.get("version") != entry_data(entry)["version"]
        ):
            raise StateConflict(
                "Запись изменилась. Обновите дневник и откройте её заново."
            )
        if action == "entry.update":
            timestamp = entry_time(data.get("eaten_at"), zone, now, entry)
            unit = "serving" if entry.nutrition.servings is not None else "100g"
            serving_grams = None
            if unit == "serving" and entry.nutrition.grams is not None:
                serving_grams = entry.nutrition.grams / entry.nutrition.servings
            totals = self._totals(data, unit, serving_grams)
            name = (
                None
                if entry.name is None and data.get("name") in (None, "")
                else self._name(data)
            )
            connection.execute(
                "UPDATE food_entries SET name=?,eaten_at_utc=?,grams=?,servings=?,calories=?,protein=?,fat=?,carbs=? WHERE user_id=? AND entry_id=?",
                (
                    name,
                    timestamp,
                    totals.grams,
                    totals.servings,
                    totals.calories,
                    totals.protein,
                    totals.fat,
                    totals.carbs,
                    user_id,
                    entry_id,
                ),
            )
            return entry_data(self._owned_entry(connection, user_id, entry_id))
        if action == "entry.delete":
            connection.execute(
                "INSERT INTO web_deleted_entries VALUES (?,?,?,?)",
                (user_id, entry_id, json_text(asdict(entry)), now),
            )
            connection.execute(
                "DELETE FROM food_entries WHERE user_id=? AND entry_id=?",
                (user_id, entry_id),
            )
            return {"ok": True, "entry_id": entry_id, "undo_until": now + 900}
        raise ValidationError("Неизвестная операция.")

    @staticmethod
    def _name(data):
        if not isinstance(data.get("name"), str):
            raise ValidationError("Укажите название еды.")
        return normalize_food_name(data["name"])

    def _weight(self, connection, user_id, action, data, zone, now):
        if action == "weight.create":
            timestamp = entry_time(data.get("measured_at"), zone, now)
            value = check_weight_kg(number(data, "weight_kg"))
            cursor = connection.execute(
                "INSERT INTO weights(user_id, measured_at_utc, weight_kg) VALUES (?,?,?)",
                (user_id, timestamp, value),
            )
            weight_id = cursor.lastrowid
        else:
            weight_id = data.get("weight_id")
            row = connection.execute(
                "SELECT * FROM weights WHERE user_id=? AND weight_id=?",
                (user_id, weight_id),
            ).fetchone()
            if row is None:
                raise NotFound("Измерение не найдено.")
            if data.get("version") != weight_data(self._row_to_weight(row))["version"]:
                raise StateConflict("Измерение изменилось. Откройте журнал заново.")
            if action == "weight.delete":
                connection.execute(
                    "DELETE FROM weights WHERE user_id=? AND weight_id=?",
                    (user_id, weight_id),
                )
                return {"ok": True}
            value = check_weight_kg(number(data, "weight_kg"))
            connection.execute(
                "UPDATE weights SET weight_kg=? WHERE user_id=? AND weight_id=?",
                (value, user_id, weight_id),
            )
        row = connection.execute(
            "SELECT * FROM weights WHERE user_id=? AND weight_id=?",
            (user_id, weight_id),
        ).fetchone()
        return weight_data(self._row_to_weight(row))

    @staticmethod
    def _totals(data, unit="100g", serving_grams=None) -> NutritionTotals:
        calories = number(data, "calories")
        amount = number(data, "amount" if unit == "serving" else "grams")
        macros = [number(data, key, True) for key in ("protein", "fat", "carbs")]
        if unit == "serving":
            return scale_per_serving(
                calories, amount, *macros, serving_grams=serving_grams
            )
        return scale_per_100(
            check_calories_per_100g(calories), check_serving_grams(amount), *macros
        )

    def _create(self, connection, user_id, data, zone, now):
        timestamp = entry_time(data.get("eaten_at"), zone, now)
        if "quick_add" in data:
            if not isinstance(data["quick_add"], str) or len(data["quick_add"]) > 500:
                raise ValidationError("Введите название, ккал на 100 г и вес.")
            quick = parse_quick_add(data["quick_add"])
            if quick is None:
                raise ValidationError("Пример: овсянка 370 60 б12 ж6 у62")
            name = quick.name
            totals = self._totals(
                {
                    "calories": quick.calories_per_100g,
                    "grams": quick.serving_grams,
                    "protein": quick.protein_per_100g,
                    "fat": quick.fat_per_100g,
                    "carbs": quick.carbs_per_100g,
                }
            )
        elif "favorite_id" in data:
            if type(data["favorite_id"]) is not int:
                raise ValidationError("Некорректное избранное.")
            row = connection.execute(
                "SELECT * FROM favorite_foods WHERE user_id=? AND favorite_id=?",
                (user_id, data["favorite_id"]),
            ).fetchone()
            if row is None:
                raise NotFound("Избранное не найдено.")
            favorite = self._row_to_favorite(row)
            if data.get("favorite_version") != favorite_data(favorite)["version"]:
                raise StateConflict(
                    "Избранное изменилось. Найдите и выберите продукт заново."
                )
            values = {
                key: getattr(favorite, key + "_per_100g")
                for key in ("calories", "protein", "fat", "carbs")
            }
            values["amount" if favorite.unit == "serving" else "grams"] = number(
                data, "amount"
            )
            totals = self._totals(values, favorite.unit, favorite.serving_grams)
            name = favorite.name
        else:
            name, totals = self._food(data)
        entry_id = self._insert_entry(connection, user_id, timestamp, name, totals)
        return entry_data(self._owned_entry(connection, user_id, entry_id))

    def _food(self, data) -> tuple[str, NutritionTotals]:
        """The name and totals of a food given by its values and amount."""
        unit = data.get("unit", "100g")
        if unit not in ("100g", "serving"):
            raise ValidationError("Некорректная единица измерения.")
        name = self._name(data)
        return name, self._totals(data, unit, number(data, "serving_grams", True))

    def _batch(self, connection, user_id, data, zone, now):
        """Several foods, and possibly a weight, eaten at one time."""
        items = data.get("items")
        if set(data) - {"eaten_at", "items", "weight_kg"} or not isinstance(
            items, list
        ):
            raise ValidationError(INVALID_INPUT)
        if not 1 <= len(items) <= MAX_BATCH_ITEMS:
            raise ValidationError(
                f"За один раз можно записать от 1 до {MAX_BATCH_ITEMS} продуктов."
            )
        timestamp = entry_time(data.get("eaten_at"), zone, now)
        weight = number(data, "weight_kg", True)
        if weight is not None:
            check_weight_kg(weight)
        foods = []
        for position, item in enumerate(items, 1):
            if not isinstance(item, dict) or set(item) - {
                "name",
                "unit",
                "calories",
                "protein",
                "fat",
                "carbs",
                "grams",
                "amount",
                "serving_grams",
            }:
                raise ValidationError(INVALID_INPUT)
            try:
                foods.append(self._food(item))
            except ValidationError as exc:
                # Say which of the many foods to look at.
                detail = str(exc)
                if not has_russian(detail):
                    detail = "проверьте название, количество и пищевую ценность."
                raise ValidationError(f"Продукт {position}: {detail}") from None
        ids = [
            self._insert_entry(connection, user_id, timestamp, name, totals)
            for name, totals in foods
        ]
        saved_weight = None
        if weight is not None:
            weight_id = connection.execute(
                "INSERT INTO weights(user_id, measured_at_utc, weight_kg) VALUES (?,?,?)",
                (user_id, timestamp, weight),
            ).lastrowid
            saved_weight = weight_data(
                self._row_to_weight(
                    connection.execute(
                        "SELECT * FROM weights WHERE weight_id=?", (weight_id,)
                    ).fetchone()
                )
            )
        return {
            "entries": self._saved_entries(connection, user_id, ids),
            "weight": saved_weight,
        }

    def _saved_entries(self, connection, user_id, ids) -> list[dict]:
        saved = self._select_entries(connection, user_id, ids)
        return [entry_data(saved[entry_id]) for entry_id in ids]

    def _copy(self, connection, user_id, data, zone, now):
        """Repeat entries, a whole meal or day, on another day."""
        ids = data.get("entry_ids")
        if (
            set(data) != {"entry_ids", "day"}
            or not isinstance(ids, list)
            or not isinstance(data["day"], str)
            or not all(type(item) is int and item > 0 for item in ids)
            or len(set(ids)) != len(ids)
        ):
            raise ValidationError(INVALID_INPUT)
        if not 1 <= len(ids) <= MAX_COPIED_ENTRIES:
            raise ValidationError(
                f"За один раз можно скопировать от 1 до {MAX_COPIED_ENTRIES} записей."
            )
        try:
            day = date.fromisoformat(data["day"])
        except ValueError:
            raise ValidationError("Выберите доступную дату дневника.") from None
        if day > local_date(now, zone):
            raise ValidationError("Дата и время не могут быть в будущем.")
        if day < local_date(now - MAX_ENTRY_AGE_SECONDS, zone):
            raise ValidationError("Можно скопировать не более чем на год назад.")
        found = self._select_entries(connection, user_id, ids)
        if len(found) != len(ids):
            raise NotFound("Одна из записей уже удалена. Обновите дневник.")
        sources = sorted(
            found.values(), key=lambda entry: (entry.eaten_at_utc, entry.entry_id)
        )
        copies = [
            self._insert_entry(
                connection,
                user_id,
                copied_time(entry.eaten_at_utc, day, zone, now),
                entry.name,
                entry.nutrition,
            )
            for entry in sources
        ]
        return {"entries": self._saved_entries(connection, user_id, copies)}

    def _favorite(self, connection, user_id, action, data, now):
        favorite_id = data.get("favorite_id")
        row = connection.execute(
            "SELECT * FROM favorite_foods WHERE user_id=? AND favorite_id=?",
            (user_id, favorite_id),
        ).fetchone()
        if row is None:
            raise NotFound("Избранное не найдено.")
        if connection.execute(
            "SELECT 1 FROM recipes WHERE favorite_id=?", (favorite_id,)
        ).fetchone():
            raise StateConflict(
                "Это избранное создано из блюда. Откройте блюдо и измените или удалите его там."
            )
        current = self._row_to_favorite(row)
        if data.get("version") != favorite_data(current)["version"]:
            raise StateConflict("Избранное изменилось. Обновите список и повторите.")
        if action == "favorite.delete":
            # Bot dialogs that had selected it end with it (ON DELETE CASCADE).
            connection.execute(
                "DELETE FROM favorite_foods WHERE user_id=? AND favorite_id=?",
                (user_id, favorite_id),
            )
            return {"ok": True}
        if action != "favorite.update":
            raise ValidationError("Неизвестная операция.")
        values = ("calories", "protein", "fat", "carbs")
        if set(data) != {
            "favorite_id",
            "version",
            "name",
            "unit",
            "serving_grams",
            *values,
        } or data["unit"] not in ("100g", "serving"):
            raise ValidationError(INVALID_INPUT)
        name, unit = self._name(data), data["unit"]
        nutrition = [number(data, key, key != "calories") for key in values]
        serving_grams = number(data, "serving_grams", True)
        if unit == "100g":
            check_calories_per_100g(nutrition[0])
            serving_grams = None
        self._validate_favorite_values(unit, *nutrition, serving_grams)
        if connection.execute(
            "SELECT 1 FROM favorite_foods WHERE user_id=? AND name_key=? AND favorite_id<>?",
            (user_id, name.casefold(), favorite_id),
        ).fetchone():
            raise ValidationError("Избранное с таким названием уже есть.")
        if unit != current.unit:
            # A bot dialog may be waiting for an amount in the old unit, and
            # would log a reply of "150" grams as 150 servings.
            connection.execute(
                "DELETE FROM sessions WHERE user_id=? AND selected_favorite_id=?",
                (user_id, favorite_id),
            )
        connection.execute(
            "UPDATE favorite_foods SET name=?,name_key=?,unit=?,serving_grams=?,calories_per_100g=?,protein_per_100g=?,fat_per_100g=?,carbs_per_100g=?,updated_at_utc=? WHERE user_id=? AND favorite_id=?",
            (
                name,
                name.casefold(),
                unit,
                serving_grams,
                *nutrition,
                now,
                user_id,
                favorite_id,
            ),
        )
        row = connection.execute(
            "SELECT * FROM favorite_foods WHERE user_id=? AND favorite_id=?",
            (user_id, favorite_id),
        ).fetchone()
        return favorite_data(self._row_to_favorite(row))

    def recipes(self, user_id: int) -> dict:
        with self._connect() as connection:
            recipes = connection.execute(
                "SELECT * FROM recipes WHERE user_id=? ORDER BY updated_at_utc DESC, recipe_id DESC",
                (user_id,),
            ).fetchall()
            rows = connection.execute(
                "SELECT i.* FROM recipe_ingredients i JOIN recipes r USING (recipe_id) WHERE r.user_id=? ORDER BY i.recipe_id, i.position",
                (user_id,),
            ).fetchall()
        ingredients = {}
        for row in rows:
            ingredients.setdefault(row["recipe_id"], []).append(row)
        return {
            "items": [
                recipe_data(row, ingredients.get(row["recipe_id"], []))
                for row in recipes
            ]
        }

    def ingredient_suggestions(self, user_id: int, query: str) -> dict:
        """Per-100 g values to fill an ingredient from: favorites first, then
        ingredients of the user's recipes, newest recipe first."""
        items, seen = [], set()

        def add(name, calories, protein, fat, carbs, source):
            macros = (protein, fat, carbs)
            if (
                name.casefold() in seen
                or not 0 <= calories <= MAX_CALORIES_PER_100G
                or any(value is not None and value > 100 for value in macros)
                or sum(value or 0.0 for value in macros) > 100.000001
            ):
                return
            seen.add(name.casefold())
            items.append(
                {
                    "name": name,
                    "calories": calories,
                    "protein": protein,
                    "fat": fat,
                    "carbs": carbs,
                    "source": source,
                }
            )

        for favorite in self.search_favorites(user_id, query, 20):
            values = [
                getattr(favorite, key + "_per_100g")
                for key in ("calories", "protein", "fat", "carbs")
            ]
            if favorite.unit == "serving":
                # A serving of unknown weight cannot be weighed into a recipe.
                if not favorite.serving_grams:
                    continue
                factor = 100.0 / favorite.serving_grams
                values = [None if value is None else value * factor for value in values]
            add(favorite.name, *values, "favorite")
        conditions, patterns = name_filter(query, "i.name_key")
        with self._connect() as connection:
            rows = connection.execute(
                f"SELECT i.* FROM recipe_ingredients i JOIN recipes r USING (recipe_id) WHERE r.user_id=? AND {conditions} ORDER BY r.updated_at_utc DESC, r.recipe_id DESC, i.position LIMIT 60",
                (user_id, *patterns),
            ).fetchall()
        for row in rows:
            add(
                row["name"],
                row["calories_per_100g"],
                row["protein_per_100g"],
                row["fat_per_100g"],
                row["carbs_per_100g"],
                "recipe",
            )
        return {"items": items[:8]}

    def _owned_recipe(self, connection, user_id, recipe_id):
        row = connection.execute(
            "SELECT * FROM recipes WHERE user_id=? AND recipe_id=?",
            (user_id, recipe_id),
        ).fetchone()
        if row is None:
            raise NotFound("Блюдо не найдено.")
        ingredients = connection.execute(
            "SELECT * FROM recipe_ingredients WHERE recipe_id=? ORDER BY position",
            (recipe_id,),
        ).fetchall()
        return recipe_data(row, ingredients)

    def _recipe(self, connection, user_id, action, data, zone, now):
        recipe_id = None
        if action != "recipe.create":
            recipe_id = data.get("recipe_id")
            if type(recipe_id) is not int or recipe_id <= 0:
                raise ValidationError("Некорректное блюдо.")
            current = self._owned_recipe(connection, user_id, recipe_id)
            if data.get("version") != current["version"]:
                raise StateConflict("Блюдо изменилось. Откройте его заново.")
            if action == "recipe.delete":
                favorite_id = connection.execute(
                    "SELECT favorite_id FROM recipes WHERE recipe_id=?", (recipe_id,)
                ).fetchone()["favorite_id"]
                connection.execute(
                    "DELETE FROM recipes WHERE user_id=? AND recipe_id=?",
                    (user_id, recipe_id),
                )
                if favorite_id is not None:
                    connection.execute(
                        "DELETE FROM favorite_foods WHERE user_id=? AND favorite_id=?",
                        (user_id, favorite_id),
                    )
                return {"ok": True, "recipe_id": recipe_id}
            if action != "recipe.update":
                raise ValidationError("Неизвестная операция.")
        if set(data) - {
            "recipe_id",
            "version",
            "name",
            "cooked_grams",
            "ingredients",
            "portion",
        }:
            raise ValidationError(INVALID_INPUT)
        name = self._name(data)
        items = self._ingredients(data.get("ingredients"))
        cooked = number(data, "cooked_grams", True)
        if cooked is not None and not 0 < cooked <= MAX_SERVING_GRAMS:
            raise ValidationError("Вес готового блюда — больше 0 и не больше 100 кг.")
        per_100 = self._dish_per_100(
            recipe_nutrition(tuple(ingredient(item) for item in items), cooked)
        )
        portion = self._portion(data.get("portion"), zone, now)
        if connection.execute(
            "SELECT 1 FROM recipes WHERE user_id=? AND name_key=? AND recipe_id IS NOT ?",
            (user_id, name.casefold(), recipe_id),
        ).fetchone():
            raise ValidationError(
                "Блюдо с таким названием уже есть — откройте его из списка или назовите иначе."
            )
        if recipe_id is None:
            recipe_id = connection.execute(
                "INSERT INTO recipes(user_id,name,name_key,cooked_grams,created_at_utc,updated_at_utc) VALUES (?,?,?,?,?,?)",
                (user_id, name, name.casefold(), cooked, now, now),
            ).lastrowid
        else:
            connection.execute(
                "UPDATE recipes SET name=?,name_key=?,cooked_grams=?,updated_at_utc=? WHERE user_id=? AND recipe_id=?",
                (name, name.casefold(), cooked, now, user_id, recipe_id),
            )
            connection.execute(
                "DELETE FROM recipe_ingredients WHERE recipe_id=?", (recipe_id,)
            )
        connection.executemany(
            "INSERT INTO recipe_ingredients VALUES (?,?,?,?,?,?,?,?,?)",
            [
                (
                    recipe_id,
                    position,
                    item["name"],
                    item["name"].casefold(),
                    item["grams"],
                    item["calories"],
                    item["protein"],
                    item["fat"],
                    item["carbs"],
                )
                for position, item in enumerate(items)
            ],
        )
        self._publish_recipe(connection, user_id, recipe_id, name, per_100, now)
        entry = None
        if portion is not None:
            grams, timestamp = portion
            entry_id = self._insert_entry(
                connection,
                user_id,
                timestamp,
                name,
                scale_per_100(per_100[0], grams, *per_100[1:]),
            )
            entry = entry_data(self._owned_entry(connection, user_id, entry_id))
        return {
            "recipe": self._owned_recipe(connection, user_id, recipe_id),
            "entry": entry,
        }

    @staticmethod
    def _ingredients(raw) -> list[dict]:
        if not isinstance(raw, list) or not raw:
            raise ValidationError("Добавьте хотя бы один ингредиент.")
        if len(raw) > MAX_RECIPE_INGREDIENTS:
            raise ValidationError(
                f"В блюде может быть не больше {MAX_RECIPE_INGREDIENTS} ингредиентов."
            )
        items = []
        for position, item in enumerate(raw, 1):
            if not isinstance(item, dict) or set(item) - {
                "name",
                "grams",
                "calories",
                "protein",
                "fat",
                "carbs",
            }:
                raise ValidationError(INVALID_INPUT)
            if not isinstance(item.get("name"), str) or not item["name"].strip():
                raise ValidationError(f"Ингредиент {position}: укажите название.")
            if len(" ".join(item["name"].split())) > 200:
                raise ValidationError(
                    f"Ингредиент {position}: название длиннее 200 символов."
                )
            name = normalize_food_name(item["name"])
            grams = number(item, "grams")
            if not 0 < grams <= MAX_SERVING_GRAMS:
                raise ValidationError(f"«{name}»: вес — больше 0 и не больше 100 кг.")
            calories = number(item, "calories")
            if not 0 <= calories <= MAX_CALORIES_PER_100G:
                raise ValidationError(f"«{name}»: ккал на 100 г — от 0 до 10 000.")
            macros = [number(item, key, True) for key in ("protein", "fat", "carbs")]
            if (
                any(value is not None and not 0 <= value <= 100 for value in macros)
                or sum(value or 0.0 for value in macros) > 100.000001
            ):
                raise ValidationError(
                    f"«{name}»: белки, жиры и углеводы — от 0 до 100 г на 100 г, в сумме не больше 100."
                )
            protein, fat, carbs = macros
            items.append(
                dict(
                    name=name,
                    grams=grams,
                    calories=calories,
                    protein=protein,
                    fat=fat,
                    carbs=carbs,
                )
            )
        return items

    @staticmethod
    def _dish_per_100(nutrition):
        """Per-100 g values of the cooked dish, checked like any food's."""
        calories, *macros = nutrition.per_100g()
        if calories > MAX_CALORIES_PER_100G:
            raise ValidationError(
                "Больше 10 000 ккал на 100 г готового блюда — проверьте вес готового блюда."
            )
        # Rounding can push a pure 100 g of macros past 100 by a hair.
        if sum(value or 0.0 for value in macros) > 100.000001:
            raise ValidationError(
                "Белков, жиров и углеводов больше, чем весит готовое блюдо — проверьте его вес."
            )
        return (
            calories,
            *(None if value is None else min(value, 100.0) for value in macros),
        )

    @staticmethod
    def _portion(raw, zone, now):
        if raw is None:
            return None
        if not isinstance(raw, dict) or set(raw) != {"grams", "eaten_at"}:
            raise ValidationError(INVALID_INPUT)
        grams = number(raw, "grams")
        if not 0 < grams <= MAX_SERVING_GRAMS:
            raise ValidationError("Порция — больше 0 и не больше 100 кг.")
        return grams, entry_time(raw["eaten_at"], zone, now)

    def _publish_recipe(self, connection, user_id, recipe_id, name, per_100, now):
        """Keep the recipe's favorite in step, so the bot can log it by weight.

        A recipe adopts a plain favorite of its name, as saving a favorite
        under an existing name does, but never another recipe's. Renamed onto
        such a favorite, it merges its old favorite into the adopted one, since
        a name holds one favorite and a rename leaves the old name unused.
        """
        linked = connection.execute(
            "SELECT f.favorite_id FROM recipes r JOIN favorite_foods f ON f.favorite_id=r.favorite_id AND f.user_id=r.user_id WHERE r.recipe_id=?",
            (recipe_id,),
        ).fetchone()
        favorite_id = None if linked is None else linked["favorite_id"]
        namesake = connection.execute(
            "SELECT favorite_id, EXISTS (SELECT 1 FROM recipes WHERE favorite_id=f.favorite_id AND recipe_id<>?) AS taken FROM favorite_foods f WHERE user_id=? AND name_key=?",
            (recipe_id, user_id, name.casefold()),
        ).fetchone()
        if namesake is not None and namesake["favorite_id"] != favorite_id:
            if namesake["taken"]:
                raise ValidationError(
                    "Это название уже занято избранным другого блюда — назовите блюдо иначе."
                )
            if favorite_id is not None:
                self._merge_favorite(
                    connection, user_id, favorite_id, namesake["favorite_id"]
                )
            favorite_id = namesake["favorite_id"]
        if favorite_id is None:
            favorite_id = self._insert_favorite(
                connection, user_id, name, *per_100, now
            )
        else:
            connection.execute(
                "UPDATE favorite_foods SET name=?,name_key=?,unit='100g',serving_grams=NULL,calories_per_100g=?,protein_per_100g=?,fat_per_100g=?,carbs_per_100g=?,updated_at_utc=? WHERE user_id=? AND favorite_id=?",
                (name, name.casefold(), *per_100, now, user_id, favorite_id),
            )
        connection.execute(
            "UPDATE recipes SET favorite_id=? WHERE recipe_id=?",
            (favorite_id, recipe_id),
        )
