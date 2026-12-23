"""A suggested daily calorie goal, and the weight trend it relies on.

Pure functions: the caller supplies the body profile, the weights and the
logged days. A plan is only a suggestion the user may apply. Everything that
limits it for safety is explained in a note, because a goal that silently
differs from the requested pace looks like a mistake.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, replace
from datetime import date, timedelta
from statistics import mean, median
from typing import Any, Optional, Sequence

ACTIVITY_FACTORS = {
    "sedentary": 1.2,
    "light": 1.375,
    "moderate": 1.55,
    "high": 1.725,
    "very_high": 1.9,
}
TARGETS = ("lose", "keep", "gain")
SEXES = ("male", "female")

# The usual energy value of a kilogram of body weight gained or lost.
KCAL_PER_KG = 7700.0
ADULT_AGE = 18
# The formula is meaningless for a mistyped weight.
MIN_PLAN_WEIGHT_KG = 30.0
MAX_PLAN_WEIGHT_KG = 350.0
MAX_WEEKLY_WEIGHT_SHARE = 0.01
# Deficit or surplus as a share of the daily expenditure.
MAX_DEFICIT_SHARE = 0.25
MAX_SURPLUS_SHARE = 0.20
MIN_CALORIES = {"female": 1200, "male": 1500}
MIN_BMI = 18.5
# A plan is meant to be recalculated about monthly, so it must keep the BMI
# out of the underweight range at least that long.
PLAN_WEEKS = 4

PROTEIN_PER_KG = {"lose": 1.8, "keep": 1.4, "gain": 1.8}
FAT_PER_KG = 0.8
FAT_MIN_SHARE = 0.25
# Fat tissue needs no protein of its own: above this BMI the grams per
# kilogram are counted from the weight that has this BMI.
REFERENCE_BMI = 25.0
MAX_MACRO_SHARE = 0.35

ADAPTIVE_DAYS = 28
MIN_LOGGED_DAYS = 14
# Logging only one half of the window would compare that half's food with the
# whole window's weight change.
MIN_LOGGED_DAYS_PER_HALF = 5
# Daily weight swings by a kilogram with water, so each end needs several.
WEIGHT_END_DAYS = 10
MIN_WEIGHTS_PER_END = 3
# A day below this share of the usual intake, or of the basal rate, was most
# likely not logged in full.
INCOMPLETE_SHARE = 0.5
# How far the measured expenditure may be from the formula.
ADAPTIVE_BOUND_SHARE = 0.25
# Nobody who is up and about burns less than this multiple of the basal rate.
MIN_ACTIVITY = 1.1

TREND_TAU_DAYS = 10.0
# Older measurements would have next to no weight in the trend.
TREND_WARMUP_DAYS = 90

NO_FORMULA = "Сначала укажите параметры тела."
DISCLAIMER = (
    "Это приблизительная оценка, а не медицинская рекомендация. При беременности, "
    "кормлении грудью, хронических болезнях или расстройстве пищевого поведения "
    "обсудите цель с врачом."
)


@dataclass(frozen=True)
class BodyProfile:
    # The order follows the body_* columns of the users table.
    sex: str
    birth_year: int
    height_cm: float
    activity: str
    target: str
    rate_kg_week: float


@dataclass(frozen=True)
class Adaptive:
    """Daily expenditure measured from the diary and the weight trend."""

    available: bool
    reason: Optional[str]
    days_logged: int
    weight_change_kg: Optional[float] = None
    tdee: Optional[float] = None
    bounded: bool = False


def _text(value: float, digits: int = 1) -> str:
    text = f"{value:.{digits}f}"
    return (text.rstrip("0").rstrip(".") if "." in text else text).replace(".", ",")


def weight_trend(points: Sequence[tuple[date, float]]) -> list[float]:
    """Exponentially smoothed weights for (day, weight) points in day order.

    The longer the gap since the previous measurement, the more the new one
    counts, so the trend does not depend on how often the user weighs himself.
    """
    trend: list[float] = []
    previous: Optional[date] = None
    for day, weight in points:
        if previous is None:
            trend.append(weight)
        else:
            share = 1.0 - math.exp(-(day - previous).days / TREND_TAU_DAYS)
            trend.append(trend[-1] + share * (weight - trend[-1]))
        previous = day
    return trend


def bmr(body: BodyProfile, weight_kg: float, today: date) -> float:
    """Basal metabolic rate by Mifflin-St Jeor, kcal per day."""
    age = today.year - body.birth_year
    return (
        10.0 * weight_kg
        + 6.25 * body.height_cm
        - 5.0 * age
        + (5.0 if body.sex == "male" else -161.0)
    )


def _slope(points: Sequence[tuple[int, float]]) -> float:
    """Least-squares slope, per unit of x; the x values must not all be equal."""
    middle_x = mean(x for x, _ in points)
    middle_y = mean(y for _, y in points)
    return sum((x - middle_x) * (y - middle_y) for x, y in points) / sum(
        (x - middle_x) ** 2 for x, _ in points
    )


def adaptive_tdee(
    intake: Sequence[tuple[date, float]],
    weights: Sequence[tuple[date, float]],
    today: date,
    basal: Optional[float],
    formula: Optional[float],
) -> Adaptive:
    """Expenditure = average intake minus what went into the weight change.

    ``intake`` holds the logged days' calories and ``weights`` the mean weight
    of each day with a measurement. Today is not over, so its food is ignored.
    """
    start = today - timedelta(days=ADAPTIVE_DAYS)
    logged = [(day, kcal) for day, kcal in intake if start <= day < today and kcal > 0]
    if logged:
        # Typical intake first, so a user who really eats little is not
        # judged by the formula alone.
        floor = INCOMPLETE_SHARE * median(kcal for _, kcal in logged)
        if basal is not None:
            floor = max(floor, INCOMPLETE_SHARE * basal)
        logged = [(day, kcal) for day, kcal in logged if kcal >= floor]
    count = len(logged)

    measured = [
        ((day - start).days, weight) for day, weight in weights if start <= day <= today
    ]
    early = sum(offset < WEIGHT_END_DAYS for offset, _ in measured)
    late = sum(offset > ADAPTIVE_DAYS - WEIGHT_END_DAYS for offset, _ in measured)
    slope = change = None
    if min(early, late) >= MIN_WEIGHTS_PER_END:
        slope = _slope(measured)
        span = max(x for x, _ in measured) - min(x for x, _ in measured)
        change = round(slope * span, 1)

    def unavailable(reason: str) -> Adaptive:
        return Adaptive(False, reason, count, change)

    if count < MIN_LOGGED_DAYS:
        return unavailable(
            f"Чтобы посчитать расход по вашим записям, нужно хотя бы {MIN_LOGGED_DAYS} "
            f"полностью записанных дней за последние {ADAPTIVE_DAYS}, сейчас: {count}."
        )
    half = start + timedelta(days=ADAPTIVE_DAYS // 2)
    first_half = sum(day < half for day, _ in logged)
    if min(first_half, count - first_half) < MIN_LOGGED_DAYS_PER_HALF:
        return unavailable(
            "Записанные дни идут в основном подряд. Для расчёта расхода нужны записи "
            f"и в начале, и в конце последних {ADAPTIVE_DAYS} дней."
        )
    if slope is None:
        return unavailable(
            f"Нужно хотя бы по {MIN_WEIGHTS_PER_END} дня со взвешиванием в начале и "
            f"в конце последних {ADAPTIVE_DAYS} дней."
        )
    if basal is None or formula is None:
        return unavailable(NO_FORMULA)
    tdee = mean(kcal for _, kcal in logged) - slope * KCAL_PER_KG
    low = max((1.0 - ADAPTIVE_BOUND_SHARE) * formula, MIN_ACTIVITY * basal)
    high = (1.0 + ADAPTIVE_BOUND_SHARE) * formula
    if tdee < low:
        # Most likely some food was not logged. A goal built on that would tell
        # the user to eat even less, so the formula is the safer answer.
        return unavailable(
            "По записям расход получается неправдоподобно низким: скорее всего, "
            "записана не вся еда. Поэтому план посчитан по формуле."
        )
    return Adaptive(True, None, count, change, min(tdee, high), tdee > high)


def _calories(
    body: BodyProfile, weight_kg: float, tdee: float, notes: list[str]
) -> int:
    """Daily calories for the target, with every safety limit applied."""
    minimum = MIN_CALORIES[body.sex]
    limited = False
    change = 0.0
    if body.target != "keep":
        losing = body.target == "lose"
        rate = body.rate_kg_week
        if rate == 0:
            notes.append("Темп не задан, поэтому план рассчитан на удержание веса.")
        safe_rate = MAX_WEEKLY_WEIGHT_SHARE * weight_kg
        if rate > safe_rate:
            rate, limited = safe_rate, True
            notes.append(
                f"Темп ограничен 1% вашего веса в неделю, то есть {_text(rate, 2)} кг: "
                "быстрее небезопасно."
            )
        change = rate * KCAL_PER_KG / 7.0
        share = MAX_DEFICIT_SHARE if losing else MAX_SURPLUS_SHARE
        if change > share * tdee:
            change, limited = share * tdee, True
            notes.append(
                f"{'Дефицит' if losing else 'Профицит'} ограничен {share:.0%} "
                "дневного расхода."
            )
        change = -change if losing else change
    calories = round((tdee + change) / 10.0) * 10
    if calories < minimum:
        calories, limited = minimum, True
        notes.append(
            f"Цель поднята до {minimum} ккал: меньше не рекомендуется "
            f"{'женщинам' if body.sex == 'female' else 'мужчинам'} без наблюдения врача."
        )
    if limited and body.target != "keep":
        pace = abs(tdee - calories) * 7.0 / KCAL_PER_KG
        if body.target == "lose" and calories > tdee - 100:
            notes.append(
                "При вашем расходе безопасного дефицита не остаётся: увеличьте "
                "активность, а не урезайте питание."
            )
        else:
            notes.append(f"Ожидаемый темп — около {_text(pace, 2)} кг в неделю.")
    return calories


def _macros(body: BodyProfile, weight_kg: float, calories: int) -> tuple[int, ...]:
    """Protein, fat and carbs in whole grams that add up to the calories."""
    reference = min(weight_kg, REFERENCE_BMI * (body.height_cm / 100.0) ** 2)
    protein = min(
        PROTEIN_PER_KG[body.target] * reference, MAX_MACRO_SHARE * calories / 4.0
    )
    fat = min(
        max(FAT_PER_KG * reference, FAT_MIN_SHARE * calories / 9.0),
        MAX_MACRO_SHARE * calories / 9.0,
    )
    protein, fat = round(protein), round(fat)
    return protein, fat, round((calories - 4 * protein - 9 * fat) / 4.0)


def _refusal(
    body: Optional[BodyProfile], weight_kg: Optional[float], today: date
) -> Optional[str]:
    """Why no plan can be suggested at all, in Russian."""
    if body is None:
        return "Укажите пол, год рождения, рост, активность и цель."
    if today.year - body.birth_year < ADULT_AGE:
        return (
            f"Расчёт подходит только взрослым, с {ADULT_AGE} лет. Детям и подросткам "
            "цель по питанию должен подбирать врач."
        )
    if weight_kg is None:
        return "Запишите свой вес, чтобы рассчитать цель."
    if not MIN_PLAN_WEIGHT_KG <= weight_kg <= MAX_PLAN_WEIGHT_KG:
        return "Для такого веса формула не подходит. Проверьте последнее измерение."
    if body.target == "lose" and _bmi(body, weight_kg) < MIN_BMI:
        return (
            "Индекс массы тела уже ниже нормы (18,5), поэтому план снижения веса не "
            "предлагается. Обсудите цель с врачом."
        )
    return None


def _bmi(body: BodyProfile, weight_kg: float) -> float:
    return weight_kg / (body.height_cm / 100.0) ** 2


def goal_plan(
    body: Optional[BodyProfile],
    weight_kg: Optional[float],
    intake: Sequence[tuple[date, float]],
    weights: Sequence[tuple[date, float]],
    today: date,
    weight_age_days: int = 0,
) -> dict[str, Any]:
    """The suggested goals, or the reason there are none.

    ``weight_kg`` is the current weight, ``weight_age_days`` old; see
    adaptive_tdee for ``intake`` and ``weights``.
    """
    reason = _refusal(body, weight_kg, today)
    basal = formula = None
    if reason is None:
        assert body is not None and weight_kg is not None
        basal = bmr(body, weight_kg, today)
        formula = basal * ACTIVITY_FACTORS[body.activity]
    adaptive = adaptive_tdee(intake, weights, today, basal, formula)
    if adaptive.reason == NO_FORMULA:
        adaptive = replace(adaptive, reason=reason)
    plan = None
    if reason is None:
        assert basal is not None and formula is not None
        notes: list[str] = []
        tdee = adaptive.tdee if adaptive.tdee is not None else formula
        if adaptive.bounded:
            notes.append(
                "Расход по записям намного выше, чем по формуле, поэтому взят "
                "ближайший правдоподобный."
            )
        if weight_age_days > 30:
            notes.append(
                f"Последнее измерение веса было {weight_age_days} дн. назад — "
                "взвесьтесь, чтобы расчёт был точнее."
            )
        calories = _calories(body, weight_kg, tdee, notes)
        loss = (tdee - calories) * 7.0 / KCAL_PER_KG * PLAN_WEEKS
        if body.target == "lose" and _bmi(body, weight_kg - loss) < MIN_BMI:
            reason = (
                f"При таком темпе индекс массы тела за {PLAN_WEEKS} недели опустится "
                "ниже нормы (18,5). Выберите меньший темп или удержание веса."
            )
        else:
            if body.target != "lose" and _bmi(body, weight_kg) < MIN_BMI:
                notes.append(
                    "Индекс массы тела ниже нормы (18,5) — обсудите питание с врачом."
                )
            protein, fat, carbs = _macros(body, weight_kg, calories)
            plan = {
                "calories": calories,
                "protein": protein,
                "fat": fat,
                "carbs": carbs,
                "bmr": round(basal),
                "tdee": round(tdee),
                "method": "adaptive" if adaptive.available else "formula",
                "notes": [*notes, DISCLAIMER],
            }
    return {
        "weight_kg": None if weight_kg is None else round(weight_kg, 2),
        "plan": plan,
        "reason": reason,
        "adaptive": {
            "available": adaptive.available,
            "reason": adaptive.reason,
            "days_logged": adaptive.days_logged,
            "weight_change_kg": adaptive.weight_change_kg,
            "tdee": None if adaptive.tdee is None else round(adaptive.tdee),
        },
    }
