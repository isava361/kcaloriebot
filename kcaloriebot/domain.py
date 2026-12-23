from __future__ import annotations

import math
import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from enum import Enum
from functools import lru_cache
from typing import Generic, Optional, TypeVar
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError, available_timezones


UTC = timezone.utc
SQLITE_REAL_LIMIT = 1e308
MAX_CALORIES_PER_100G = 10_000.0
MAX_SERVING_GRAMS = 100_000.0
MAX_DAILY_GOAL_KCAL = 50_000.0
MAX_ENTRY_AGE_SECONDS = 366 * 24 * 60 * 60
ENTRY_TIME_GRACE_SECONDS = 120
MAX_SERVINGS = 1_000.0
MAX_CALORIES_PER_SERVING = 50_000.0
MAX_MACRO_PER_SERVING = 10_000.0
MIN_WEIGHT_KG = 1.0
MAX_WEIGHT_KG = 500.0
MAX_MACRO_GOAL_G = 2_000.0
# The weekly summary of the previous Monday-Sunday is released on Monday at
# this local time (minutes after midnight).
WEEKLY_SUMMARY_MINUTE = 9 * 60
# Oldest day the diary and statistics can be browsed back to. Entries imported
# from the Go database can be older than MAX_ENTRY_AGE_SECONDS, which limits
# only how far back a new entry may be backdated, so browsing uses its own
# floor.
EARLIEST_DIARY_DATE = date(2020, 1, 1)

UNIT_100G = "100g"
UNIT_SERVING = "serving"
NUTRIENT_LABELS = {
    "calories": "Калории",
    "protein": "Белки",
    "fat": "Жиры",
    "carbs": "Углеводы",
}


class ValidationError(ValueError):
    """Raised when user-provided domain data is invalid.

    The text is shown to the user as is, by the bot and by the Mini App.
    """


class AmbiguousQuickAdd(ValidationError):
    """A quick add whose calorie number is probably something else.

    The text explains how to write it unambiguously; a caller that can ask
    Claude about the message may do that instead of showing it.
    """


class StateConflict(RuntimeError):
    """Raised when a persisted workflow changed before an operation completed."""


class NotFound(LookupError):
    """Raised for records that are absent or not owned by the acting user."""


class SessionState(str, Enum):
    WAIT_TIMEZONE = "wait_timezone"
    WAIT_FOOD_NAME = "wait_food_name"
    WAIT_CALORIES = "wait_calories"
    WAIT_GRAMS = "wait_grams"
    WAIT_PROTEIN = "wait_protein"
    WAIT_FAT = "wait_fat"
    WAIT_CARBS = "wait_carbs"
    WAIT_SAVE_FAVORITE = "wait_save_favorite"
    WAIT_FAVORITE_SEARCH = "wait_favorite_search"
    WAIT_FAVORITE_GRAMS = "wait_favorite_grams"
    WAIT_FAVORITE_AMENDMENT = "wait_favorite_amendment"
    WAIT_GOAL = "wait_goal"
    WAIT_RECENT_GRAMS = "wait_recent_grams"
    WAIT_ENTRY_GRAMS = "wait_entry_grams"
    WAIT_ENTRY_TIME = "wait_entry_time"
    WAIT_FAVORITE_SERVINGS = "wait_favorite_servings"
    WAIT_FAVORITE_TO_SERVING = "wait_favorite_to_serving"
    WAIT_ENTRY_NAME = "wait_entry_name"
    WAIT_ENTRY_AMENDMENT = "wait_entry_amendment"
    WAIT_WEIGHT = "wait_weight"
    WAIT_WEIGHT_EDIT = "wait_weight_edit"
    WAIT_REMINDER_TIME = "wait_reminder_time"


class Period(str, Enum):
    TODAY = "today"
    YESTERDAY = "yesterday"
    WEEK = "week"
    MONTH = "month"


@dataclass(frozen=True)
class Session:
    user_id: int
    chat_id: int
    state: SessionState
    draft_name: Optional[str] = None
    calories_per_100g: Optional[float] = None
    serving_grams: Optional[float] = None
    protein_per_100g: Optional[float] = None
    fat_per_100g: Optional[float] = None
    carbs_per_100g: Optional[float] = None
    selected_favorite_id: Optional[int] = None
    selected_nutrient: Optional[str] = None
    selected_entry_id: Optional[int] = None
    prompt_pending: bool = False
    last_message_id: Optional[int] = None
    draft_unit: str = UNIT_100G
    draft_servings: Optional[float] = None
    revision: int = 0
    updated_at_utc: int = 0
    return_day: Optional[str] = None
    return_offset: int = 0
    selected_weight_id: Optional[int] = None
    prompt_text: Optional[str] = None


@dataclass(frozen=True)
class NutritionTotals:
    calories: float
    grams: Optional[float]
    protein: Optional[float]
    fat: Optional[float]
    carbs: Optional[float]
    servings: Optional[float] = None


@dataclass(frozen=True)
class FoodEntry:
    entry_id: int
    user_id: int
    eaten_at_utc: int
    name: Optional[str]
    nutrition: NutritionTotals


@dataclass(frozen=True)
class FavoriteFood:
    """A saved food.

    For ``unit == UNIT_100G`` the nutrition fields are per 100g. For
    ``unit == UNIT_SERVING`` they are per one serving and ``serving_grams``
    optionally records how much one serving weighs.
    """

    favorite_id: int
    user_id: int
    name: str
    calories_per_100g: float
    protein_per_100g: Optional[float]
    fat_per_100g: Optional[float]
    carbs_per_100g: Optional[float]
    unit: str = UNIT_100G
    serving_grams: Optional[float] = None


@dataclass(frozen=True)
class WeightRecord:
    weight_id: int
    user_id: int
    measured_at_utc: int
    weight_kg: float


@dataclass(frozen=True)
class Stats:
    entry_count: int
    calories: float
    protein: Optional[float]
    fat: Optional[float]
    carbs: Optional[float]
    coverage_total: int = 0
    protein_coverage: int = 0
    fat_coverage: int = 0
    carbs_coverage: int = 0


@dataclass(frozen=True)
class DayStats:
    """Nutrition totals for one local calendar day that has entries."""

    day: date
    entry_count: int
    calories: float
    protein: Optional[float]
    fat: Optional[float]
    carbs: Optional[float]
    protein_coverage: int = 0
    fat_coverage: int = 0
    carbs_coverage: int = 0


T = TypeVar("T")


@dataclass(frozen=True)
class Page(Generic[T]):
    items: tuple[T, ...]
    offset: int
    has_previous: bool
    has_next: bool


@dataclass(frozen=True)
class PeriodBounds:
    start_utc: int
    end_utc: int
    start_local_date: date
    end_local_date: date


def _label(name: str) -> str:
    """The Russian name of a nutrient given by its key, in any letter case."""
    return NUTRIENT_LABELS.get(name.lower(), name)


def _limit(value: float) -> str:
    """A round limit for messages: 10 000."""
    return f"{value:,.0f}".replace(",", " ")


def _parse_finite(text: str, label: str) -> float:
    normalized = text.strip()
    if "," in normalized and "." not in normalized:
        normalized = normalized.replace(",", ".")
    try:
        value = float(normalized)
    except ValueError as exc:
        raise ValidationError(f"{_label(label)}: введите число.") from exc
    if not math.isfinite(value):
        raise ValidationError(f"{_label(label)}: такое число не подходит.")
    return value


def check_calories_per_100g(value: float) -> float:
    if not math.isfinite(value):
        raise ValidationError("Калории: такое число не подходит.")
    if value < 0:
        raise ValidationError("Калории не могут быть отрицательными.")
    if value >= SQLITE_REAL_LIMIT:
        raise ValidationError("Калории: слишком большое число.")
    if value > MAX_CALORIES_PER_100G:
        raise ValidationError(
            f"Калории: не больше {_limit(MAX_CALORIES_PER_100G)} на 100 г."
        )
    return value


def check_serving_grams(value: float) -> float:
    if not math.isfinite(value) or value <= 0:
        raise ValidationError("Вес еды должен быть больше нуля.")
    if value >= SQLITE_REAL_LIMIT:
        raise ValidationError("Вес еды: слишком большое число.")
    if value > MAX_SERVING_GRAMS:
        raise ValidationError(f"Вес еды: не больше {_limit(MAX_SERVING_GRAMS)} г.")
    return value


def check_macro(value: float, label: str) -> float:
    if not math.isfinite(value) or not 0 <= value <= 100:
        raise ValidationError(f"{_label(label)}: от 0 до 100 г на 100 г.")
    return value


def check_daily_goal(value: float) -> float:
    if not math.isfinite(value) or value <= 0:
        raise ValidationError("Цель по калориям должна быть больше нуля.")
    if value > MAX_DAILY_GOAL_KCAL:
        raise ValidationError(
            f"Цель по калориям: не больше {_limit(MAX_DAILY_GOAL_KCAL)} ккал."
        )
    return value


def check_servings(value: float) -> float:
    if not math.isfinite(value) or value <= 0:
        raise ValidationError("Количество порций должно быть больше нуля.")
    if value > MAX_SERVINGS:
        raise ValidationError(f"Количество порций: не больше {_limit(MAX_SERVINGS)}.")
    return value


def check_calories_per_serving(value: float) -> float:
    if not math.isfinite(value) or value < 0:
        raise ValidationError("Калории не могут быть отрицательными.")
    if value > MAX_CALORIES_PER_SERVING:
        raise ValidationError(
            f"Калории: не больше {_limit(MAX_CALORIES_PER_SERVING)} на порцию."
        )
    return value


def check_macro_per_serving(value: float, label: str) -> float:
    if not math.isfinite(value) or not 0 <= value <= MAX_MACRO_PER_SERVING:
        raise ValidationError(
            f"{_label(label)}: от 0 до {_limit(MAX_MACRO_PER_SERVING)} г на порцию."
        )
    return value


def check_weight_kg(value: float) -> float:
    if not math.isfinite(value) or not MIN_WEIGHT_KG <= value <= MAX_WEIGHT_KG:
        raise ValidationError(
            f"Укажите вес от {MIN_WEIGHT_KG:.0f} до {MAX_WEIGHT_KG:.0f} кг."
        )
    return value


def parse_calories(text: str) -> float:
    return check_calories_per_100g(_parse_finite(text, "calories"))


def parse_servings(text: str) -> float:
    return check_servings(_parse_finite(text, "Количество порций"))


def parse_calories_per_serving(text: str) -> float:
    return check_calories_per_serving(_parse_finite(text, "calories"))


def parse_macro_per_serving(text: str, label: str) -> float:
    return check_macro_per_serving(_parse_finite(text, label), label)


def parse_nutrient_value(text: str, label: str) -> float:
    """Parse a non-negative nutrition number; unit-specific limits are
    enforced where the entry or favorite is updated."""
    value = _parse_finite(text, label)
    if value < 0:
        raise ValidationError(f"{_label(label)}: число не может быть отрицательным.")
    return value


def parse_weight(text: str) -> float:
    cleaned = " ".join(text.split())
    for suffix in ("kg", "кг"):
        if cleaned.lower().endswith(suffix):
            cleaned = cleaned[: -len(suffix)].strip()
            break
    return check_weight_kg(_parse_finite(cleaned, "Вес"))


def parse_grams(text: str) -> float:
    return check_serving_grams(_parse_finite(text, "Вес еды"))


def parse_macro(text: str, label: str) -> float:
    return check_macro(_parse_finite(text, label), label)


def parse_daily_goal(text: str) -> float:
    return check_daily_goal(_parse_finite(text, "Цель по калориям"))


GOAL_NUTRIENTS = ("calories", "protein", "fat", "carbs")


@dataclass(frozen=True)
class Goals:
    """Optional daily targets: calories in kcal, macronutrients in grams."""

    calories: Optional[float] = None
    protein: Optional[float] = None
    fat: Optional[float] = None
    carbs: Optional[float] = None

    @property
    def has_macros(self) -> bool:
        return any(value is not None for value in (self.protein, self.fat, self.carbs))

    def merged(self, changes: dict[str, Optional[float]]) -> Goals:
        """These goals with the given nutrients replaced (None clears one)."""
        values = {key: getattr(self, key) for key in GOAL_NUTRIENTS}
        for key, value in changes.items():
            if key not in values:
                raise ValueError(f"Unknown goal nutrient: {key}")
            values[key] = value
        return Goals(**values)


def check_macro_goal(value: float, label: str) -> float:
    if not math.isfinite(value) or not 0 < value <= MAX_MACRO_GOAL_G:
        raise ValidationError(
            f"{_label(label)}: цель — больше 0 и не больше {_limit(MAX_MACRO_GOAL_G)} г."
        )
    return value


def check_goals(goals: Goals) -> Goals:
    if goals.calories is not None:
        check_daily_goal(goals.calories)
    for label, value in (
        ("protein", goals.protein),
        ("fat", goals.fat),
        ("carbs", goals.carbs),
    ):
        if value is not None:
            check_macro_goal(value, label)
    return goals


GOALS_FORMAT_HINT = (
    "Напишите цели так: 2000 б150 ж70 у200 — калории, затем по желанию белки (б), "
    "жиры (ж) и углеводы (у) в граммах. б0 убирает цель по белкам."
)
_GOAL_MACRO = re.compile(r"([pfcбжу])(\d+(?:[.,]\d+)?)")
_GOAL_CALORIES = re.compile(r"(\d+(?:[.,]\d+)?)(kcal|cal|ккал|кал)?")


def parse_goals(text: str) -> dict[str, Optional[float]]:
    """Parse a goal message into the nutrients it changes.

    ``2000`` changes only the calorie goal, exactly as before macro goals
    existed. Macro tokens use the quick-add syntax (``p150 f70 c200`` or
    ``б150 ж70 у200``, in grams) and may come with or without calories, in any
    order. Nutrients not mentioned keep their current goal; a macro token of
    0 (``p0``) removes that macro goal. The result maps each mentioned
    nutrient to its new goal, None meaning removed.
    """
    tokens = [token.lower().rstrip(".") for token in text.split()]
    if len(tokens) == 1 and not (
        _GOAL_MACRO.fullmatch(tokens[0]) or _GOAL_CALORIES.fullmatch(tokens[0])
    ):
        # Keep the original single-number behavior and messages.
        return {"calories": parse_daily_goal(text)}
    changes: dict[str, Optional[float]] = {}
    index = 0
    while index < len(tokens):
        token = tokens[index]
        # Allow "p 150" as well as "p150".
        if (
            token in _QUICK_ADD_MACRO_PREFIXES
            and index + 1 < len(tokens)
            and re.fullmatch(r"\d+(?:[.,]\d+)?", tokens[index + 1])
        ):
            token += tokens[index + 1]
            index += 1
        macro = _GOAL_MACRO.fullmatch(token)
        calories = None if macro else _GOAL_CALORIES.fullmatch(token)
        if macro is not None:
            nutrient = _QUICK_ADD_MACRO_PREFIXES[macro.group(1)]
            raw = macro.group(2)
        elif calories is not None:
            nutrient, raw = "calories", calories.group(1)
        elif token in _QUICK_ADD_CALORIE_UNITS and "calories" in changes:
            index += 1
            continue
        else:
            raise ValidationError(GOALS_FORMAT_HINT)
        if nutrient in changes:
            raise ValidationError(
                f"{_label(nutrient)}: укажите цель один раз. {GOALS_FORMAT_HINT}"
            )
        value = _quick_add_float(raw)
        if nutrient == "calories":
            changes[nutrient] = check_daily_goal(value)
        else:
            changes[nutrient] = (
                None if value == 0 else check_macro_goal(value, nutrient)
            )
        index += 1
    if not changes:
        raise ValidationError(GOALS_FORMAT_HINT)
    return changes


def parse_reminder_time(text: str) -> int:
    """Parse a local time of day like ``21:00``, ``9.30`` or ``21``; returns
    minutes after midnight."""
    match = re.fullmatch(r"(\d{1,2})(?:[:.](\d{2}))?", text.strip())
    if match is not None:
        hour, minute = int(match.group(1)), int(match.group(2) or 0)
        if hour < 24 and minute < 60:
            return hour * 60 + minute
    raise ValidationError("Введите время в формате ЧЧ:ММ, например 21:00.")


def minute_text(minute: int) -> str:
    return f"{minute // 60:02d}:{minute % 60:02d}"


def normalize_food_name(text: str) -> str:
    name = " ".join(text.split())
    if not name:
        raise ValidationError("Название не может быть пустым.")
    if len(name) > 200:
        raise ValidationError("Название — не длиннее 200 символов.")
    return name


def normalize_search_query(text: str) -> str:
    query = " ".join(text.split())
    if not query:
        raise ValidationError("Введите название для поиска.")
    if len(query) > 200:
        raise ValidationError("Запрос — не длиннее 200 символов.")
    return query


def validate_macro_sum(
    protein: Optional[float], fat: Optional[float], carbs: Optional[float]
) -> None:
    values = (protein, fat, carbs)
    for value in values:
        if value is not None and (not math.isfinite(value) or not 0 <= value <= 100):
            raise ValidationError("Белки, жиры и углеводы: от 0 до 100 г на 100 г.")
    if sum(value or 0.0 for value in values) > 100.000001:
        raise ValidationError(
            "Белки, жиры и углеводы вместе не могут быть больше 100 г на 100 г."
        )


def scale_per_100(
    calories_per_100g: float,
    grams: float,
    protein_per_100g: Optional[float],
    fat_per_100g: Optional[float],
    carbs_per_100g: Optional[float],
) -> NutritionTotals:
    if (
        not math.isfinite(calories_per_100g)
        or calories_per_100g < 0
        or calories_per_100g >= SQLITE_REAL_LIMIT
    ):
        raise ValidationError("Калории не могут быть отрицательными.")
    if not math.isfinite(grams) or grams <= 0 or grams >= SQLITE_REAL_LIMIT:
        raise ValidationError("Вес еды должен быть больше нуля.")
    for label, value in (
        ("protein", protein_per_100g),
        ("fat", fat_per_100g),
        ("carbs", carbs_per_100g),
    ):
        if value is not None and (not math.isfinite(value) or not 0 <= value <= 100):
            raise ValidationError(f"{_label(label)}: от 0 до 100 г на 100 г.")
    validate_macro_sum(protein_per_100g, fat_per_100g, carbs_per_100g)
    factor = grams / 100.0
    calories = calories_per_100g * factor
    protein = None if protein_per_100g is None else protein_per_100g * factor
    fat = None if fat_per_100g is None else fat_per_100g * factor
    carbs = None if carbs_per_100g is None else carbs_per_100g * factor
    for value in (calories, protein, fat, carbs):
        if value is not None and (
            not math.isfinite(value) or value >= SQLITE_REAL_LIMIT
        ):
            raise ValidationError(
                "Слишком большое значение: проверьте калории, БЖУ и количество."
            )
    return NutritionTotals(
        calories=calories,
        grams=grams,
        protein=protein,
        fat=fat,
        carbs=carbs,
    )


def scale_per_serving(
    calories_per_serving: float,
    servings: float,
    protein_per_serving: Optional[float],
    fat_per_serving: Optional[float],
    carbs_per_serving: Optional[float],
    serving_grams: Optional[float] = None,
) -> NutritionTotals:
    """Totals for a serving-based entry; values are absolute per one serving."""
    check_calories_per_serving(calories_per_serving)
    check_servings(servings)
    for label, value in (
        ("protein", protein_per_serving),
        ("fat", fat_per_serving),
        ("carbs", carbs_per_serving),
    ):
        if value is not None:
            check_macro_per_serving(value, label)
    if serving_grams is not None:
        check_serving_grams(serving_grams * servings)

    def scaled(value: Optional[float]) -> Optional[float]:
        if value is None:
            return None
        result = value * servings
        if not math.isfinite(result) or result >= SQLITE_REAL_LIMIT:
            raise ValidationError(
                "Слишком большое значение: проверьте калории, БЖУ и количество."
            )
        return result

    calories = scaled(calories_per_serving)
    assert calories is not None
    return NutritionTotals(
        calories=calories,
        grams=None if serving_grams is None else serving_grams * servings,
        protein=scaled(protein_per_serving),
        fat=scaled(fat_per_serving),
        carbs=scaled(carbs_per_serving),
        servings=servings,
    )


def per_unit_from_totals(
    totals: NutritionTotals,
) -> tuple[str, float, Optional[float], Optional[float], Optional[float]]:
    """Recover per-unit values from a stored entry so it can be re-scaled.

    Returns ``(unit, calories, protein, fat, carbs)`` where the values are per
    100g for gram-based entries and per one serving for serving-based entries.
    """
    if totals.servings is not None:
        if not math.isfinite(totals.servings) or totals.servings <= 0:
            raise ValidationError("В этой записи неверное количество порций.")
        factor = 1.0 / totals.servings

        def scaled(value: Optional[float]) -> Optional[float]:
            return None if value is None else value * factor

        return (
            UNIT_SERVING,
            totals.calories * factor,
            scaled(totals.protein),
            scaled(totals.fat),
            scaled(totals.carbs),
        )
    return (UNIT_100G, *per_100_from_totals(totals))


def per_100_from_totals(
    totals: NutritionTotals,
) -> tuple[float, Optional[float], Optional[float], Optional[float]]:
    """Recover per-100g values from a stored entry so it can be re-scaled.

    Macros are clamped to the valid 0..100 range because floating-point
    round-trips can push a boundary value like 100.0 slightly past it.
    """
    if totals.grams is None or not math.isfinite(totals.grams) or totals.grams <= 0:
        raise ValidationError("В этой записи неверный вес еды.")
    factor = 100.0 / totals.grams

    def scaled_macro(value: Optional[float]) -> Optional[float]:
        return None if value is None else min(100.0, max(0.0, value * factor))

    return (
        totals.calories * factor,
        scaled_macro(totals.protein),
        scaled_macro(totals.fat),
        scaled_macro(totals.carbs),
    )


@dataclass(frozen=True)
class Ingredient:
    """One raw ingredient of a recipe, weighed before cooking; values per 100g."""

    name: str
    grams: float
    calories_per_100g: float
    protein_per_100g: Optional[float] = None
    fat_per_100g: Optional[float] = None
    carbs_per_100g: Optional[float] = None


@dataclass(frozen=True)
class RecipeNutrition:
    """Totals of a whole dish and its weight once cooked.

    A macro total sums the ingredients that state it and is None only when no
    ingredient does. ``incomplete`` names the ingredients that carry energy
    but miss a macro, so such totals can be shown as approximate; water, salt
    and spices at 0 kcal are not expected to state macros.
    """

    raw_grams: float
    grams: float
    calories: float
    protein: Optional[float]
    fat: Optional[float]
    carbs: Optional[float]
    incomplete: tuple[str, ...] = ()

    def per_100g(
        self,
    ) -> tuple[float, Optional[float], Optional[float], Optional[float]]:
        factor = 100.0 / self.grams

        def scaled(value: Optional[float]) -> Optional[float]:
            return None if value is None else value * factor

        return (
            self.calories * factor,
            scaled(self.protein),
            scaled(self.fat),
            scaled(self.carbs),
        )


def recipe_nutrition(
    ingredients: tuple[Ingredient, ...], cooked_grams: Optional[float] = None
) -> RecipeNutrition:
    """Sum raw ingredients; the dish weighs cooked_grams, or its raw weight.

    Cooking boils water off or soaks it up, so energy per 100g of the finished
    dish follows its cooked weight while the dish's total energy stays put.
    """
    if not ingredients:
        raise ValidationError("Добавьте хотя бы один ингредиент.")
    raw_grams = sum(item.grams for item in ingredients)

    def total(key: str) -> Optional[float]:
        known = [
            item.grams * value / 100.0
            for item in ingredients
            if (value := getattr(item, key + "_per_100g")) is not None
        ]
        return sum(known) if known else None

    return RecipeNutrition(
        raw_grams=raw_grams,
        grams=raw_grams if cooked_grams is None else cooked_grams,
        calories=total("calories") or 0.0,
        protein=total("protein"),
        fat=total("fat"),
        carbs=total("carbs"),
        incomplete=tuple(
            item.name
            for item in ingredients
            if item.calories_per_100g > 0
            and None in (item.protein_per_100g, item.fat_per_100g, item.carbs_per_100g)
        ),
    )


@dataclass(frozen=True)
class QuickAdd:
    name: str
    calories_per_100g: float
    serving_grams: float
    protein_per_100g: Optional[float] = None
    fat_per_100g: Optional[float] = None
    carbs_per_100g: Optional[float] = None


_QUICK_ADD_CALORIE_UNITS = frozenset({"kcal", "cal", "ккал", "кал"})
_QUICK_ADD_GRAM_UNITS = frozenset(
    {"g", "gr", "gram", "grams", "г", "гр", "грамм", "граммов"}
)
_QUICK_ADD_MACRO_PREFIXES = {
    "p": "protein",
    "f": "fat",
    "c": "carbs",
    "б": "protein",
    "ж": "fat",
    "у": "carbs",
}
_QUICK_ADD_NUMBER = re.compile(r"(\d+(?:[.,]\d+)?)([a-zа-яё]*)")
_QUICK_ADD_MACRO = re.compile(r"([pfcбжу])(\d+(?:[.,]\d+)?)")


# A bare calorie number up to this is taken for a fat percentage or a count:
# «творог 5 200 г», «сметана 10 50». Hardly any food has so few calories per
# 100 g, while 0 is what people write for water and zero-calorie drinks.
QUICK_ADD_DOUBTFUL_KCAL = 10.0


def _quick_add_float(raw: str) -> float:
    return float(raw.replace(",", "."))


def parse_quick_add(text: str) -> Optional[QuickAdd]:
    """Parse a one-message food entry like ``bread 250 kcal 150 g p8 f3 c47``.

    The expected shape is a food name followed by calories per 100g and the
    serving weight in grams. Units (``kcal``/``g`` and their Russian forms) are
    optional and may fix the value order; without units the first number is
    calories and the second is grams. Optional macro tokens ``p``/``f``/``c``
    (or ``б``/``ж``/``у``) give protein, fat, and carbs per 100g.

    Returns None when the text does not look like a quick-add entry, and
    raises ValidationError when it does but the values are invalid. A calorie
    number without its unit that is implausibly low raises AmbiguousQuickAdd.
    """
    tokens = text.split()
    values: list[tuple[float, Optional[str]]] = []
    macros: dict[str, float] = {}
    pending_unit: Optional[str] = None
    index = len(tokens) - 1
    while index >= 0:
        token = tokens[index].lower().rstrip(".")
        if token in _QUICK_ADD_CALORIE_UNITS or token in _QUICK_ADD_GRAM_UNITS:
            if pending_unit is not None:
                break
            pending_unit = "kcal" if token in _QUICK_ADD_CALORIE_UNITS else "g"
            index -= 1
            continue
        macro_match = _QUICK_ADD_MACRO.fullmatch(token)
        if macro_match is not None and pending_unit is None:
            nutrient = _QUICK_ADD_MACRO_PREFIXES[macro_match.group(1)]
            if nutrient in macros:
                break
            macros[nutrient] = _quick_add_float(macro_match.group(2))
            index -= 1
            continue
        number_match = _QUICK_ADD_NUMBER.fullmatch(token)
        if number_match is None:
            break
        suffix = number_match.group(2)
        if suffix == "":
            kind = pending_unit
        elif pending_unit is not None:
            break
        elif suffix in _QUICK_ADD_CALORIE_UNITS:
            kind = "kcal"
        elif suffix in _QUICK_ADD_GRAM_UNITS:
            kind = "g"
        else:
            break
        values.append((_quick_add_float(number_match.group(1)), kind))
        pending_unit = None
        index -= 1
    if pending_unit is not None or len(values) != 2 or index < 0:
        return None
    values.reverse()

    kinds = [kind for _, kind in values]
    if kinds.count("kcal") > 1 or kinds.count("g") > 1:
        raise ValidationError(
            "Укажите калории и граммы по одному разу, например: хлеб 250 ккал 150 г."
        )
    calories: Optional[float] = None
    grams: Optional[float] = None
    unassigned: list[float] = []
    for value, kind in values:
        if kind == "kcal":
            calories = value
        elif kind == "g":
            grams = value
        else:
            unassigned.append(value)
    guessed_calories = calories is None
    if calories is None and unassigned:
        calories = unassigned.pop(0)
    if grams is None and unassigned:
        grams = unassigned.pop(0)
    if calories is None or grams is None:
        return None

    name = normalize_food_name(" ".join(tokens[: index + 1]))
    calories = check_calories_per_100g(calories)
    grams = check_serving_grams(grams)
    protein = macros.get("protein")
    fat = macros.get("fat")
    carbs = macros.get("carbs")
    for label, value in (("protein", protein), ("fat", fat), ("carbs", carbs)):
        if value is not None:
            check_macro(value, label)
    validate_macro_sum(protein, fat, carbs)
    if guessed_calories and 0 < calories <= QUICK_ADD_DOUBTFUL_KCAL:
        shown = f"{calories:g}".replace(".", ",")
        raise AmbiguousQuickAdd(
            f"Непонятно, что значит {shown}: калории, жирность или количество. "
            "Напишите калории на 100 г с единицей, например: творог 121 ккал 200 г. "
            f"Если на 100 г и правда {shown} ккал, так и напишите: «{shown} ккал»."
        )
    return QuickAdd(name, calories, grams, protein, fat, carbs)


def parse_entry_time(
    text: str, timezone_name: str, now_utc: int, day: Optional[date] = None
) -> int:
    """Parse ``HH:MM`` or a full local datetime in the user's timezone.

    A bare ``HH:MM`` falls on ``day``, the local date it is relative to: the
    entry's own day when an existing entry is retimed, today when omitted.
    """
    try:
        zone = ZoneInfo(timezone_name)
    except ZoneInfoNotFoundError as exc:
        raise ValidationError(
            "Сохранённый часовой пояс больше недоступен. Укажите его заново."
        ) from exc
    raw = " ".join(text.split())
    parsed: Optional[datetime] = None
    for pattern in ("%Y-%m-%d %H:%M", "%d.%m.%Y %H:%M"):
        try:
            parsed = datetime.strptime(raw, pattern)
            break
        except ValueError:
            continue
    if parsed is None:
        try:
            clock = datetime.strptime(raw, "%H:%M")
        except ValueError as exc:
            raise ValidationError(
                "Введите время в формате ЧЧ:ММ или ДД.ММ.ГГГГ ЧЧ:ММ."
            ) from exc
        if day is None:
            day = datetime.fromtimestamp(now_utc, UTC).astimezone(zone).date()
        parsed = datetime.combine(day, clock.time())
    try:
        epoch = int(parsed.replace(tzinfo=zone).astimezone(UTC).timestamp())
    except OverflowError:
        # Only the first and last days of the calendar cannot be converted,
        # and both are far outside the accepted range.
        epoch = 0 if parsed.year == 1 else now_utc + ENTRY_TIME_GRACE_SECONDS + 1
    if epoch > now_utc + ENTRY_TIME_GRACE_SECONDS:
        raise ValidationError("Дата и время не могут быть в будущем.")
    if epoch < now_utc - MAX_ENTRY_AGE_SECONDS:
        raise ValidationError(
            "Можно добавить или перенести запись не более чем на год назад."
        )
    return epoch


@lru_cache(maxsize=1)
def _timezone_index() -> tuple[dict[str, str], dict[str, tuple[str, ...]]]:
    full: dict[str, str] = {}
    suffixes: dict[str, list[str]] = {}
    for key in available_timezones():
        full[key.casefold()] = key
        suffix = key.rsplit("/", 1)[-1].casefold()
        suffixes.setdefault(suffix, []).append(key)
    return full, {key: tuple(sorted(values)) for key, values in suffixes.items()}


def canonical_timezone(value: str) -> str:
    candidate = value.strip().replace(" ", "_")
    if not candidate or len(candidate) > 128:
        raise ValidationError("Укажите часовой пояс, например Europe/Moscow.")

    full, suffixes = _timezone_index()
    canonical = full.get(candidate.casefold())
    if canonical is None and "/" not in candidate:
        matches = suffixes.get(candidate.casefold(), ())
        if len(matches) == 1:
            canonical = matches[0]
        elif len(matches) > 1:
            raise ValidationError(
                "Этому городу подходит несколько часовых поясов. Укажите регион и город, "
                "например Europe/London."
            )
    if canonical is None:
        raise ValidationError(
            "Не удалось определить часовой пояс. Укажите регион и город латиницей, "
            "например Europe/Moscow. Если вашего города нет в списке поясов, "
            "возьмите крупный город с тем же временем."
        )
    try:
        return ZoneInfo(canonical).key
    except ZoneInfoNotFoundError as exc:
        raise ValidationError("Для этого места нет данных о часовом поясе.") from exc


def period_bounds(
    period: Period, timezone_name: str, now_utc: Optional[datetime] = None
) -> PeriodBounds:
    try:
        zone = ZoneInfo(timezone_name)
    except ZoneInfoNotFoundError as exc:
        raise ValidationError(
            "Сохранённый часовой пояс больше недоступен. Укажите его заново."
        ) from exc

    current = now_utc or datetime.now(UTC)
    if current.tzinfo is None:
        raise ValueError("now_utc must be timezone-aware")
    today = current.astimezone(zone).date()

    if period == Period.TODAY:
        start_date, end_date = today, today + timedelta(days=1)
    elif period == Period.YESTERDAY:
        start_date, end_date = today - timedelta(days=1), today
    elif period == Period.WEEK:
        start_date, end_date = today - timedelta(days=6), today + timedelta(days=1)
    elif period == Period.MONTH:
        start_date = today.replace(day=1)
        end_date = today + timedelta(days=1)
    else:
        raise ValueError(f"Unsupported period: {period}")

    return _bounds_from_dates(zone, start_date, end_date)


def month_bounds(year: int, month: int, timezone_name: str) -> PeriodBounds:
    """Bounds of one local calendar month, for browsing past statistics."""
    try:
        zone = ZoneInfo(timezone_name)
    except ZoneInfoNotFoundError as exc:
        raise ValidationError(
            "Сохранённый часовой пояс больше недоступен. Укажите его заново."
        ) from exc
    if not 2000 <= year <= 2100 or not 1 <= month <= 12:
        raise ValidationError("Статистика за этот месяц недоступна.")
    start_date = date(year, month, 1)
    end_date = date(year + 1, 1, 1) if month == 12 else date(year, month + 1, 1)
    return _bounds_from_dates(zone, start_date, end_date)


def _bounds_from_dates(
    zone: ZoneInfo, start_date: date, end_date: date
) -> PeriodBounds:
    start_local = datetime.combine(start_date, time.min, tzinfo=zone)
    end_local = datetime.combine(end_date, time.min, tzinfo=zone)
    return PeriodBounds(
        start_utc=int(start_local.astimezone(UTC).timestamp()),
        end_utc=int(end_local.astimezone(UTC).timestamp()),
        start_local_date=start_date,
        end_local_date=end_date,
    )


def local_date(timestamp_utc: int, timezone_name: str) -> date:
    return local_datetime(timestamp_utc, timezone_name).date()


def local_datetime(timestamp_utc: int, timezone_name: str) -> datetime:
    return datetime.fromtimestamp(timestamp_utc, UTC).astimezone(
        ZoneInfo(timezone_name)
    )


def day_bounds(day: date, timezone_name: str) -> PeriodBounds:
    """Bounds of one local calendar day, for browsing the diary by day."""
    try:
        zone = ZoneInfo(timezone_name)
    except ZoneInfoNotFoundError as exc:
        raise ValidationError(
            "Сохранённый часовой пояс больше недоступен. Укажите его заново."
        ) from exc
    return _bounds_from_dates(zone, day, day + timedelta(days=1))


@dataclass(frozen=True)
class NotificationSettings:
    """A user's reminder and weekly-summary settings and delivery state."""

    user_id: int
    timezone: Optional[str]
    reminder_minute: Optional[int] = None
    reminder_sent_day: Optional[date] = None
    weekly_summary: bool = False
    summary_sent_week: Optional[date] = None


def stored_date(value: Optional[str]) -> Optional[date]:
    """A stored ISO date, or None when absent or unreadable."""
    try:
        return None if value is None else date.fromisoformat(value)
    except ValueError:
        return None


def _local_now(now_utc: int, timezone_name: str) -> Optional[datetime]:
    try:
        return local_datetime(now_utc, timezone_name)
    except (ZoneInfoNotFoundError, ValueError):
        return None


def reminder_due_day(
    now_utc: int,
    timezone_name: str,
    reminder_minute: Optional[int],
    sent_day: Optional[date],
) -> Optional[date]:
    """The local day whose evening reminder is due at ``now_utc``, or None.

    A reminder becomes due once the local wall clock reaches the chosen time
    and stays due for the rest of that local day, so a bot that was down at
    the exact minute still sends it after a restart. On a spring-forward day
    a time inside the skipped hour fires at the first tick after the jump; on
    a fall-back day the repeated hour cannot fire twice because ``sent_day``
    already holds the date.

    ``sent_day`` is the last local day that was handled (sent, or skipped
    because food was logged). It is compared as a date, not for equality: after
    a timezone change moves the user west across midnight the stored day can
    be "tomorrow", and that must not trigger a second reminder within hours.
    A stored day more than one day ahead cannot come from a timezone change
    (offsets differ by at most 26 hours), so it is treated as corrupt rather
    than suppressing reminders forever.
    """
    if reminder_minute is None:
        return None
    local = _local_now(now_utc, timezone_name)
    if local is None:
        return None
    today = local.date()
    if sent_day is not None and today <= sent_day <= today + timedelta(days=1):
        return None
    if local.hour * 60 + local.minute < reminder_minute:
        return None
    return today


def latest_summary_week(now_utc: int, timezone_name: str) -> Optional[date]:
    """Monday of the latest local Monday-Sunday week whose summary is released.

    A week's summary is released on the following Monday at
    WEEKLY_SUMMARY_MINUTE local time.
    """
    local = _local_now(now_utc, timezone_name)
    if local is None:
        return None
    monday = local.date() - timedelta(days=local.weekday())
    released = (
        local.weekday() > 0 or local.hour * 60 + local.minute >= WEEKLY_SUMMARY_MINUTE
    )
    return monday - timedelta(days=7 if released else 14)


def summary_due_week(
    now_utc: int, timezone_name: str, sent_week: Optional[date]
) -> Optional[date]:
    """Monday of the week whose summary is due at ``now_utc``, or None.

    Only the latest released week is ever due: after a long outage the bot
    sends one summary, not a backlog. ``sent_week`` is the Monday of the last
    week handled; a value up to one week ahead can follow a westward timezone
    change and suppresses a repeat, anything later is treated as corrupt.
    """
    week = latest_summary_week(now_utc, timezone_name)
    if week is None:
        return None
    if sent_week is not None and week <= sent_week <= week + timedelta(days=7):
        return None
    return week


def week_bounds(week_start: date, timezone_name: str) -> PeriodBounds:
    """Bounds of the seven local days starting at ``week_start``."""
    try:
        zone = ZoneInfo(timezone_name)
    except ZoneInfoNotFoundError as exc:
        raise ValidationError(
            "Сохранённый часовой пояс больше недоступен. Укажите его заново."
        ) from exc
    return _bounds_from_dates(zone, week_start, week_start + timedelta(days=7))
