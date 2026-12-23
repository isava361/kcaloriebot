"""Keyboards, prompts, and message formatting shared by the bot handlers."""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any, Optional, Union

from telegram import (
    InlineKeyboardButton,
    KeyboardButton,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
)

from .callbacks import PAGE_SIZE
from .domain import (
    EARLIEST_DIARY_DATE,
    NUTRIENT_LABELS,
    UNIT_SERVING,
    DayStats,
    FavoriteFood,
    FoodEntry,
    Goals,
    NotificationSettings,
    NutritionTotals,
    Page,
    Session,
    SessionState,
    Stats,
    local_datetime,
    minute_text,
    per_unit_from_totals,
)


Markup = Union[ReplyKeyboardMarkup, ReplyKeyboardRemove]

# Reply-keyboard labels. handle_text and the input sessions compare messages with
# these, so each one is both what the user sees and the action it stands for.
ADD_FOOD = "Добавить еду"
DIARY = "Дневник"
RECENT = "Недавнее"
FAVORITES = "Избранное"
STATISTICS = "Статистика"
SETTINGS = "Настройки"
WEEK_STATS = "За неделю"
MONTH_STATS = "За месяц"
WEIGHT = "Вес"
MAIN_MENU = "Главное меню"
DAILY_GOAL = "Цель"
TIMEZONE = "Часовой пояс"
REMINDERS = "Напоминания"
APPLE_HEALTH = "Apple Health"
EXPORT_DATA = "Экспорт данных"
SEARCH_FAVORITES = "Поиск в избранном"
CANCEL = "Отмена"
SKIP = "Пропустить"
# Not «Да»/«Нет»: those are natural replies to a question in a photo proposal,
# where button labels are not taken as corrections.
SAVE_FAVORITE = "Сохранить в избранное"
DO_NOT_SAVE = "Не сохранять"
REMOVE_GOALS = "Убрать цели"
REMINDER_OFF = "Выключить"
SAME_AS_LAST_TIME = "Как в прошлый раз"
ENTER_MANUALLY = "Ввести вручную"
PER_SERVING = "На порцию"

# The bot spoke English until December 2026. Telegram keeps an old reply
# keyboard on screen until a new one replaces it, so its buttons still arrive.
LEGACY_LABELS = {
    "Add food": ADD_FOOD,
    "Add Food": ADD_FOOD,
    "Diary": DIARY,
    "Food Today": DIARY,
    "Recent foods": RECENT,
    "Recent Foods": RECENT,
    "Favorites": FAVORITES,
    "My Favorites": FAVORITES,
    "Search favorites": SEARCH_FAVORITES,
    "Search Favorites": SEARCH_FAVORITES,
    "Progress": STATISTICS,
    "Statistics": STATISTICS,
    "Settings": SETTINGS,
    "Week Stats": WEEK_STATS,
    "Month Stats": MONTH_STATS,
    "Weight": WEIGHT,
    "Main menu": MAIN_MENU,
    "Back": MAIN_MENU,
    "Daily goal": DAILY_GOAL,
    "Daily Goal": DAILY_GOAL,
    "Timezone": TIMEZONE,
    "Update Timezone": TIMEZONE,
    "Reminders": REMINDERS,
    "Apple Health": APPLE_HEALTH,
    "Export data": EXPORT_DATA,
    "Cancel": CANCEL,
    "Skip": SKIP,
    "Yes": SAVE_FAVORITE,
    "No": DO_NOT_SAVE,
    "Remove": REMOVE_GOALS,
    "Off": REMINDER_OFF,
    "Same as last time": SAME_AS_LAST_TIME,
    "Enter Manually": ENTER_MANUALLY,
    "Per Serving": PER_SERVING,
}
# Every label that is a command rather than an answer, old and new.
BUTTON_LABELS = frozenset(LEGACY_LABELS) | frozenset(LEGACY_LABELS.values())
# These have always been accepted in any letter case; the rest match exactly,
# so that ordinary text is not taken for a button.
_ANY_CASE = {
    label.casefold(): action
    for old, action in LEGACY_LABELS.items()
    if action in {ADD_FOOD, RECENT, SEARCH_FAVORITES, DAILY_GOAL}
    for label in (old, action)
}


def button_action(text: str) -> str:
    """The current label for a pressed button, old or new; other text as is."""
    return LEGACY_LABELS.get(text) or _ANY_CASE.get(text.casefold(), text)


def _reply_keyboard(*rows: tuple[str, ...]) -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        [[KeyboardButton(label) for label in row] for row in rows],
        resize_keyboard=True,
    )


MAIN_KEYBOARD = _reply_keyboard(
    (ADD_FOOD, DIARY), (RECENT, FAVORITES), (STATISTICS, SETTINGS)
)
STATS_KEYBOARD = _reply_keyboard((WEEK_STATS, MONTH_STATS), (WEIGHT, MAIN_MENU))
SETTINGS_KEYBOARD = _reply_keyboard(
    (DAILY_GOAL, TIMEZONE), (REMINDERS, APPLE_HEALTH), (EXPORT_DATA,), (MAIN_MENU,)
)
CANCEL_KEYBOARD = _reply_keyboard((CANCEL,))
SKIP_KEYBOARD = _reply_keyboard((SKIP, CANCEL))
FAVORITE_DECISION_KEYBOARD = _reply_keyboard((SAVE_FAVORITE, DO_NOT_SAVE))
GOAL_KEYBOARD = _reply_keyboard((REMOVE_GOALS, CANCEL))
REMINDER_TIME_KEYBOARD = _reply_keyboard(
    ("20:00", "21:00", "22:00"), (REMINDER_OFF, CANCEL)
)
REPEAT_KEYBOARD = _reply_keyboard((SAME_AS_LAST_TIME,), (CANCEL,))
MANUAL_ENTRY_KEYBOARD = _reply_keyboard((ENTER_MANUALLY, CANCEL))
PER_SERVING_KEYBOARD = _reply_keyboard((PER_SERVING, CANCEL))
SERVINGS_KEYBOARD = _reply_keyboard(("0,5", "1", "2"), (CANCEL,))
FAVORITE_SERVINGS_MANUAL_KEYBOARD = _reply_keyboard(
    ("0,5", "1", "2"), (ENTER_MANUALLY, CANCEL)
)

# IANA names: a tapped button is sent as the answer.
TIMEZONE_CHOICES = (
    ("Europe/Moscow", "Europe/London"),
    ("America/New_York", "Asia/Dubai"),
)
TIMEZONE_REQUIRED_MARKUP = _reply_keyboard(*TIMEZONE_CHOICES)
TIMEZONE_CHANGE_KEYBOARD = _reply_keyboard(*TIMEZONE_CHOICES, (CANCEL,))


MENU_PROMPT = "Выберите действие:"
MENU_HINT = (
    "Выберите действие на клавиатуре или запишите еду одним сообщением, "
    "например: овсянка 370 60."
)
STATISTICS_PROMPT = "Статистика питания и вес:"
SETTINGS_PROMPT = (
    "Настройки: цель, часовой пояс, напоминания, Apple Health и экспорт данных."
)
SET_TIMEZONE_FIRST = "Сначала укажите часовой пояс: /updatetimezone."
TIMEZONE_ONBOARDING_PROMPT = (
    "Здесь можно записывать еду и видеть итоги за день. Сначала укажите часовой "
    "пояс, чтобы записи попадали в правильный день.\n\nВыберите его ниже или "
    "напишите регион и город латиницей, например Europe/Paris."
)
TIMEZONE_SETUP_REQUIRED_PROMPT = (
    "Укажите часовой пояс, чтобы записи попадали в правильный день. Выберите его "
    "ниже или напишите название, например Europe/Paris:"
)
TIMEZONE_CHANGE_PROMPT = (
    "Выберите новый часовой пояс ниже или напишите название, например "
    "Europe/Paris. Записи около полуночи могут перейти на соседний день дневника:"
)
FOOD_NAME_PROMPT = f"Введите название еды или нажмите «{SKIP}»:"
CALORIES_PROMPT = "Введите калории на 100 г:"
GRAMS_PROMPT = "Сколько съедено, в граммах?"
PROTEIN_PROMPT = f"Введите белки на 100 г или нажмите «{SKIP}»:"
FAT_PROMPT = f"Введите жиры на 100 г или нажмите «{SKIP}»:"
CARBS_PROMPT = f"Введите углеводы на 100 г или нажмите «{SKIP}»:"
SAVE_FAVORITE_PROMPT = "Еда уже записана в дневник. Сохранить её в избранное?"
FAVORITE_SEARCH_PROMPT = "Введите название еды из избранного:"
FAVORITE_GRAMS_PROMPT = "Еда из избранного: сколько съедено, в граммах?"
FAVORITE_MATCH_GRAMS_PROMPT = (
    f"Введите, сколько съедено в граммах, или нажмите «{ENTER_MANUALLY}», чтобы "
    "указать свои калории и БЖУ:"
)
GOAL_PROMPT = (
    "Введите цель на день в ккал, например 2000. Цели по БЖУ в граммах — по "
    "желанию, в том же сообщении: 2000 б150 ж70 у200. Что не указано, не "
    f"изменится; б0 убирает цель по белкам. «{REMOVE_GOALS}» — удалить все цели:"
)
REMINDER_TIME_PROMPT = (
    "Введите время напоминания в формате ЧЧ:ММ, например 21:00. Напоминание "
    "придёт, только если за день нет записей. Чтобы его отключить, нажмите "
    f"«{REMINDER_OFF}»:"
)
RECENT_GRAMS_PROMPT = (
    f"Введите, сколько съедено в граммах, или нажмите «{SAME_AS_LAST_TIME}»:"
)
RECENT_SERVINGS_PROMPT = f"Введите количество порций или нажмите «{SAME_AS_LAST_TIME}»:"
ENTRY_GRAMS_PROMPT = "Введите новый вес еды в граммах:"
ENTRY_SERVINGS_PROMPT = "Введите новое количество порций, например 1 или 0,5:"
ENTRY_TIME_PROMPT = (
    "Введите новое время: ЧЧ:ММ — день записи не изменится, ДД.ММ.ГГГГ ЧЧ:ММ — "
    "запись перейдёт на другой день:"
)
ENTRY_NAME_PROMPT = "Введите новое название:"
SERVING_CALORIES_PROMPT = "Введите калории на одну порцию:"
SERVINGS_COUNT_PROMPT = "Введите количество порций, например 1 или 0,5:"
SERVING_PROTEIN_PROMPT = f"Введите белки на порцию в граммах или нажмите «{SKIP}»:"
SERVING_FAT_PROMPT = f"Введите жиры на порцию в граммах или нажмите «{SKIP}»:"
SERVING_CARBS_PROMPT = f"Введите углеводы на порцию в граммах или нажмите «{SKIP}»:"
FAVORITE_SERVINGS_PROMPT = "Введите количество порций, например 1 или 0,5:"
FAVORITE_TO_SERVING_PROMPT = (
    "Сколько граммов в одной порции? Калории и БЖУ пересчитаем на порцию:"
)
WEIGHT_PROMPT = "Введите свой вес в кг, например 82,5:"
WEIGHT_EDIT_PROMPT = "Введите правильный вес в кг:"
QUICK_ADD_USAGE = (
    "Запишите еду одним сообщением: название, ккал на 100 г, граммы.\n"
    "Например: овсянка 370 60 или хлеб 250 ккал 150 г.\n"
    "БЖУ на 100 г — по желанию: б12 ж6 у60."
)

UNNAMED_FOOD = "Без названия"

# strftime names months and weekdays in the process locale, which on a server
# is usually C, so the Russian names are spelled out.
_MONTHS = (
    ("Январь", "января", "янв"),
    ("Февраль", "февраля", "фев"),
    ("Март", "марта", "мар"),
    ("Апрель", "апреля", "апр"),
    ("Май", "мая", "мая"),
    ("Июнь", "июня", "июн"),
    ("Июль", "июля", "июл"),
    ("Август", "августа", "авг"),
    ("Сентябрь", "сентября", "сен"),
    ("Октябрь", "октября", "окт"),
    ("Ноябрь", "ноября", "ноя"),
    ("Декабрь", "декабря", "дек"),
)
_WEEKDAYS = ("пн", "вт", "ср", "чт", "пт", "сб", "вс")


def month_title(month: date) -> str:
    """«Ноябрь 2026»."""
    return f"{_MONTHS[month.month - 1][0]} {month.year}"


def day_text(day: date, today: Optional[date] = None) -> str:
    """«5 ноября»; the year is left out only when it is the year of ``today``."""
    text = f"{day.day} {_MONTHS[day.month - 1][1]}"
    return (
        text if today is not None and day.year == today.year else f"{text} {day.year}"
    )


def day_button(day: date) -> str:
    """«5 ноя», for buttons."""
    return f"{day.day} {_MONTHS[day.month - 1][2]}"


def weekday_text(day: date) -> str:
    """«чт, 5 ноября»."""
    return f"{_WEEKDAYS[day.weekday()]}, {day.day} {_MONTHS[day.month - 1][1]}"


def relative_day(day: date, today: date) -> str:
    """«сегодня», «вчера» or the date: fits after «за» and «на»."""
    if day == today:
        return "сегодня"
    if day == today - timedelta(days=1):
        return "вчера"
    return day_text(day, today)


def named_day(day: date, today: date) -> str:
    """«вчера, 23 декабря»: says both, so the day cannot be mistaken."""
    named = relative_day(day, today)
    return f"{named}, {day_text(day, today)}" if named == "вчера" else named


def plural(count: float, one: str, few: str, many: str) -> str:
    """The noun form for a count: 1 порция, 2 порции, 5 порций, 0,5 порции."""
    if count != int(count):
        return few
    last_two = int(count) % 100
    if 11 <= last_two <= 14:
        return many
    last = last_two % 10
    return one if last == 1 else few if 2 <= last <= 4 else many


def _out_of_entries(known: int, total: int) -> str:
    """«2 из 3 записей», «1 из 21 записи»: genitive after «из»."""
    return f"{known} из {total} {plural(total, 'записи', 'записей', 'записей')}"


_NUTRIENTS_GENITIVE = {
    "calories": "калорий",
    "protein": "белков",
    "fat": "жиров",
    "carbs": "углеводов",
}


def _new_value_prompt(nutrient: Optional[str], basis: str = "") -> str:
    if nutrient is None:
        return "Введите новое значение:"
    grams = "" if nutrient == "calories" else ", в граммах"
    basis = f" {basis}" if basis else ""
    return f"Введите, сколько {_NUTRIENTS_GENITIVE[nutrient]}{basis}{grams}:"


def session_prompt(session: Session, has_timezone: bool) -> tuple[str, Markup]:
    """Return the prompt and keyboard that re-ask the session's current step."""
    if session.prompt_text is not None:
        return session.prompt_text, CANCEL_KEYBOARD
    serving_mode = session.draft_unit == UNIT_SERVING
    prompts: dict[SessionState, tuple[str, Markup]] = {
        SessionState.WAIT_TIMEZONE: (
            TIMEZONE_CHANGE_PROMPT if has_timezone else TIMEZONE_ONBOARDING_PROMPT,
            TIMEZONE_CHANGE_KEYBOARD if has_timezone else TIMEZONE_REQUIRED_MARKUP,
        ),
        SessionState.WAIT_FOOD_NAME: (FOOD_NAME_PROMPT, SKIP_KEYBOARD),
        SessionState.WAIT_CALORIES: (
            (SERVING_CALORIES_PROMPT, CANCEL_KEYBOARD)
            if serving_mode
            else (CALORIES_PROMPT, PER_SERVING_KEYBOARD)
        ),
        SessionState.WAIT_GRAMS: (
            (SERVINGS_COUNT_PROMPT, SERVINGS_KEYBOARD)
            if serving_mode
            else (GRAMS_PROMPT, CANCEL_KEYBOARD)
        ),
        SessionState.WAIT_PROTEIN: (
            SERVING_PROTEIN_PROMPT if serving_mode else PROTEIN_PROMPT,
            SKIP_KEYBOARD,
        ),
        SessionState.WAIT_FAT: (
            SERVING_FAT_PROMPT if serving_mode else FAT_PROMPT,
            SKIP_KEYBOARD,
        ),
        SessionState.WAIT_CARBS: (
            SERVING_CARBS_PROMPT if serving_mode else CARBS_PROMPT,
            SKIP_KEYBOARD,
        ),
        SessionState.WAIT_SAVE_FAVORITE: (
            SAVE_FAVORITE_PROMPT,
            FAVORITE_DECISION_KEYBOARD,
        ),
        SessionState.WAIT_FAVORITE_SEARCH: (FAVORITE_SEARCH_PROMPT, CANCEL_KEYBOARD),
        SessionState.WAIT_FAVORITE_GRAMS: (
            (FAVORITE_MATCH_GRAMS_PROMPT, MANUAL_ENTRY_KEYBOARD)
            if session.draft_name is not None
            and session.selected_favorite_id is not None
            else (FAVORITE_GRAMS_PROMPT, CANCEL_KEYBOARD)
        ),
        SessionState.WAIT_FAVORITE_SERVINGS: (
            (FAVORITE_SERVINGS_PROMPT, FAVORITE_SERVINGS_MANUAL_KEYBOARD)
            if session.draft_name is not None
            and session.selected_favorite_id is not None
            else (FAVORITE_SERVINGS_PROMPT, SERVINGS_KEYBOARD)
        ),
        SessionState.WAIT_FAVORITE_TO_SERVING: (
            FAVORITE_TO_SERVING_PROMPT,
            CANCEL_KEYBOARD,
        ),
        SessionState.WAIT_FAVORITE_AMENDMENT: (
            _new_value_prompt(session.selected_nutrient),
            CANCEL_KEYBOARD,
        ),
        SessionState.WAIT_GOAL: (GOAL_PROMPT, GOAL_KEYBOARD),
        SessionState.WAIT_RECENT_GRAMS: (
            RECENT_SERVINGS_PROMPT if serving_mode else RECENT_GRAMS_PROMPT,
            REPEAT_KEYBOARD,
        ),
        SessionState.WAIT_ENTRY_GRAMS: (
            ENTRY_SERVINGS_PROMPT if serving_mode else ENTRY_GRAMS_PROMPT,
            CANCEL_KEYBOARD,
        ),
        SessionState.WAIT_ENTRY_TIME: (ENTRY_TIME_PROMPT, CANCEL_KEYBOARD),
        SessionState.WAIT_ENTRY_NAME: (ENTRY_NAME_PROMPT, CANCEL_KEYBOARD),
        SessionState.WAIT_ENTRY_AMENDMENT: (
            _new_value_prompt(
                session.selected_nutrient, "на порцию" if serving_mode else "на 100 г"
            ),
            CANCEL_KEYBOARD,
        ),
        SessionState.WAIT_WEIGHT: (WEIGHT_PROMPT, CANCEL_KEYBOARD),
        SessionState.WAIT_WEIGHT_EDIT: (
            WEIGHT_EDIT_PROMPT,
            CANCEL_KEYBOARD,
        ),
        SessionState.WAIT_REMINDER_TIME: (REMINDER_TIME_PROMPT, REMINDER_TIME_KEYBOARD),
    }
    return prompts[session.state]


def navigation_row(
    page: Page[Any], prefix: str, page_size: int = PAGE_SIZE
) -> list[InlineKeyboardButton]:
    row: list[InlineKeyboardButton] = []
    if page.has_previous:
        row.append(
            InlineKeyboardButton(
                "◀ Назад", callback_data=f"{prefix}:{max(0, page.offset - page_size)}"
            )
        )
    if page.has_next:
        row.append(
            InlineKeyboardButton(
                "Дальше ▶", callback_data=f"{prefix}:{page.offset + page_size}"
            )
        )
    return row


def short(value: str, limit: int = 42) -> str:
    return value if len(value) <= limit else value[: limit - 3] + "..."


def number(value: float) -> str:
    return f"{value:.2f}".rstrip("0").rstrip(".").replace(".", ",")


def kg_text(value: float) -> str:
    return f"{value:.1f} кг".replace(".", ",")


def kg_change(value: float) -> str:
    """A signed difference; adding 0.0 turns a rounded -0.0 into plain zero."""
    return f"{round(value, 1) + 0.0:+.1f} кг".replace(".", ",")


def optional_grams(value: Optional[float]) -> str:
    return "не указаны" if value is None else f"{number(value)} г"


def macro_text(
    protein: Optional[float], fat: Optional[float], carbs: Optional[float]
) -> str:
    if protein is None and fat is None and carbs is None:
        return "БЖУ не указаны"
    return " · ".join(
        f"{letter} {'—' if value is None else number(value)}"
        for letter, value in (("Б", protein), ("Ж", fat), ("У", carbs))
    )


def stats_totals_text(
    title: str,
    stats: Stats,
    goal: Optional[float] = None,
    macro_goals: Optional[Goals] = None,
) -> str:
    calories_line = f"Калории: {stats.calories:.0f} ккал"
    if goal is not None:
        calories_line += f" / цель {goal:.0f} ({_remaining(goal - stats.calories)})"
    has_macro_goals = macro_goals is not None and macro_goals.has_macros
    if (
        stats.protein is None
        and stats.fat is None
        and stats.carbs is None
        and not has_macro_goals
    ):
        return f"{title}:\n{calories_line}\nБЖУ не указаны"
    lines = [f"{title}:", calories_line]
    for key, value, coverage in (
        ("protein", stats.protein, stats.protein_coverage),
        ("fat", stats.fat, stats.fat_coverage),
        ("carbs", stats.carbs, stats.carbs_coverage),
    ):
        line = f"{NUTRIENT_LABELS[key]}: {optional_grams(value)}"
        if 0 < coverage < stats.coverage_total:
            line += f" (указаны в {_out_of_entries(coverage, stats.coverage_total)})"
        target = None if macro_goals is None else getattr(macro_goals, key)
        if target is not None:
            line += " / " + macro_goal_progress(
                value, coverage, stats.coverage_total, target
            )
        lines.append(line)
    return "\n".join(lines)


def _remaining(remaining: float) -> str:
    if remaining >= 0:
        return f"осталось {remaining:.0f}"
    return f"больше на {-remaining:.0f}"


def macro_goal_progress(
    value: Optional[float], coverage: int, entry_count: int, goal: float
) -> str:
    """Progress towards one macro goal that never overstates what is known.

    When some entries lack the macro the known total is only a lower bound,
    so no remaining amount is shown unless that bound already exceeds the
    goal.
    """
    known = value or 0.0
    if coverage < entry_count:
        if known > goal:
            return f"цель {number(goal)} г (больше минимум на {known - goal:.0f})"
        return f"цель {number(goal)} г (остаток неизвестен)"
    return f"цель {number(goal)} г ({_remaining(goal - known)})"


def _macro_today_fragment(
    label: str, value: Optional[float], coverage: int, entry_count: int, goal: float
) -> str:
    known = value or 0.0
    if entry_count and coverage == 0:
        return f"{label} не указаны / {number(goal)} г"
    if coverage < entry_count:
        return (
            f"{label} не меньше {known:.0f} / {number(goal)} г "
            f"(указаны в {_out_of_entries(coverage, entry_count)})"
        )
    return f"{label} {known:.0f} / {number(goal)} г ({_remaining(goal - known)})"


def today_progress_text(stats: Stats, goals: Goals) -> str:
    """Today's calorie total with goal progress, plus macro goals if set."""
    total = stats.calories
    if goals.calories is None:
        text = f"Сегодня: {total:.0f} ккал."
    else:
        text = (
            f"Сегодня: {total:.0f} / {goals.calories:.0f} ккал "
            f"({_remaining(goals.calories - total)})."
        )
    fragments = [
        _macro_today_fragment(
            NUTRIENT_LABELS[key].lower(), value, coverage, stats.coverage_total, goal
        )
        for key, value, coverage, goal in (
            ("protein", stats.protein, stats.protein_coverage, goals.protein),
            ("fat", stats.fat, stats.fat_coverage, goals.fat),
            ("carbs", stats.carbs, stats.carbs_coverage, goals.carbs),
        )
        if goal is not None
    ]
    if fragments:
        text += "\nБЖУ сегодня: " + " · ".join(fragments) + "."
    return text


def other_day_progress_text(day: date, today: date, stats: Stats) -> str:
    """For an entry of another day: name it, so it does not look like today's.

    Goals are left out: they are today's, and may not have applied then.
    """
    return (
        f"День: {named_day(day, today)}. Итого за этот день: {stats.calories:.0f} ккал."
    )


def goals_summary(goals: Goals) -> str:
    """The goals in the same shape they are entered, e.g. 2000 ккал б150 ж70."""
    parts = [] if goals.calories is None else [f"{goals.calories:.0f} ккал"]
    for prefix, value in (("б", goals.protein), ("ж", goals.fat), ("у", goals.carbs)):
        if value is not None:
            parts.append(f"{prefix}{number(value)}")
    return " ".join(parts)


def month_navigation_row(
    year: int, month: int, current: date
) -> list[InlineKeyboardButton]:
    """Buttons that switch the month statistics to an adjacent month."""
    row: list[InlineKeyboardButton] = []
    previous = date(year - 1, 12, 1) if month == 1 else date(year, month - 1, 1)
    if previous >= EARLIEST_DIARY_DATE:
        row.append(
            InlineKeyboardButton(
                f"◀ {month_title(previous)}",
                callback_data=f"stats:month:{previous:%Y-%m}:0",
            )
        )
    upcoming = date(year + 1, 1, 1) if month == 12 else date(year, month + 1, 1)
    if (upcoming.year, upcoming.month) <= (current.year, current.month):
        row.append(
            InlineKeyboardButton(
                f"{month_title(upcoming)} ▶",
                callback_data=f"stats:month:{upcoming:%Y-%m}:0",
            )
        )
    return row


def _day_macro(
    letter: str, value: Optional[float], coverage: int, entry_count: int
) -> str:
    rendered = f"{letter} {'—' if value is None else number(value)}"
    if 0 < coverage < entry_count:
        rendered += f" (в {_out_of_entries(coverage, entry_count)})"
    return rendered


def day_stats_block(stats: DayStats) -> str:
    macros = " · ".join(
        _day_macro(letter, value, coverage, stats.entry_count)
        for letter, value, coverage in (
            ("Б", stats.protein, stats.protein_coverage),
            ("Ж", stats.fat, stats.fat_coverage),
            ("У", stats.carbs, stats.carbs_coverage),
        )
    )
    if stats.protein is None and stats.fat is None and stats.carbs is None:
        macros = "БЖУ не указаны"
    return f"{weekday_text(stats.day)} — {stats.calories:.0f} ккал\n{macros}"


def amount_text(nutrition: NutritionTotals) -> str:
    """Human-readable amount: grams, servings, or servings with known weight."""
    if nutrition.servings is not None:
        noun = plural(nutrition.servings, "порция", "порции", "порций")
        rendered = f"{nutrition.servings:g} {noun}".replace(".", ",")
        if nutrition.grams is not None:
            rendered += f" ({number(nutrition.grams)} г)"
        return rendered
    assert nutrition.grams is not None
    return f"{number(nutrition.grams)} г"


def entry_button_text(entry: FoodEntry, timezone_name: Optional[str] = None) -> str:
    name = short(entry.name or UNNAMED_FOOD, 22)
    prefix = ""
    if timezone_name is not None:
        prefix = f"{local_datetime(entry.eaten_at_utc, timezone_name):%H:%M} "
    return f"{prefix}{name} · {entry.nutrition.calories:.0f} ккал"


def favorite_button_text(favorite: FavoriteFood) -> str:
    unit = "порция" if favorite.unit == UNIT_SERVING else "100 г"
    return f"{short(favorite.name, 22)} · {favorite.calories_per_100g:.0f} ккал/{unit}"


def entry_details(entry: FoodEntry, timezone_name: Optional[str] = None) -> str:
    time_line = ""
    if timezone_name is not None:
        # The format ENTRY_TIME_PROMPT asks for, so it can be copied and edited.
        eaten_at = local_datetime(entry.eaten_at_utc, timezone_name)
        time_line = f"Время: {eaten_at:%d.%m.%Y %H:%M}\n"
    return (
        f"{entry.name or UNNAMED_FOOD} · {amount_text(entry.nutrition)}\n"
        f"{time_line}"
        f"{entry.nutrition.calories:.0f} ккал\n"
        f"{macro_text(entry.nutrition.protein, entry.nutrition.fat, entry.nutrition.carbs)}"
    )


def favorite_details(favorite: FavoriteFood) -> str:
    if favorite.unit == UNIT_SERVING:
        header = f"{favorite.name} · на порцию"
        if favorite.serving_grams is not None:
            header += f" ({number(favorite.serving_grams)} г)"
    else:
        header = f"{favorite.name} · на 100 г"
    return (
        f"{header}\n"
        f"{favorite.calories_per_100g:.0f} ккал\n"
        f"{macro_text(favorite.protein_per_100g, favorite.fat_per_100g, favorite.carbs_per_100g)}"
    )


def nutrient_edit_prompt(item: Union[FoodEntry, FavoriteFood], nutrient: str) -> str:
    """Explain the editable label value separately from the amount consumed."""
    suffix = "ккал" if nutrient == "calories" else "г"
    if isinstance(item, FoodEntry):
        unit, *values = per_unit_from_totals(item.nutrition)
        value = dict(zip(("calories", "protein", "fat", "carbs"), values))[nutrient]
        total = getattr(item.nutrition, nutrient)
        header = f"{item.name or UNNAMED_FOOD} · {amount_text(item.nutrition)}"
        logged = "" if total is None else f" → записано {number(total)} {suffix}"
    else:
        unit = item.unit
        value = getattr(item, f"{nutrient}_per_100g")
        header, logged = item.name, ""
    basis = "на порцию" if unit == UNIT_SERVING else "на 100 г"
    current = "не указаны" if value is None else f"{number(value)} {suffix} {basis}"
    return (
        f"{header}\n{NUTRIENT_LABELS[nutrient]} сейчас: {current}{logged}\n\n"
        f"{_new_value_prompt(nutrient, basis)}"
    )


def contextual(data: str, offset: int = 0, day: Optional[str] = None) -> str:
    return f"{data}|{offset}|{day or ''}" if offset or day else data


def entry_action_rows(
    entry: FoodEntry, offset: int, day: Optional[str]
) -> list[list[InlineKeyboardButton]]:
    def button(label: str, action: str) -> InlineKeyboardButton:
        return InlineKeyboardButton(
            label, callback_data=contextual(action, offset, day)
        )

    prefix = f"entry:field:{entry.entry_id}"
    back = f"entry:list:{day}:{offset}" if day else f"entry:list:{offset}"
    return [
        [
            button("Количество", f"entry:grams:{entry.entry_id}"),
            button("Время", f"entry:time:{entry.entry_id}"),
            button("Название", f"entry:name:{entry.entry_id}"),
        ],
        [
            button("Калории", f"{prefix}:calories"),
            button("Белки", f"{prefix}:protein"),
        ],
        [button("Жиры", f"{prefix}:fat"), button("Углеводы", f"{prefix}:carbs")],
        [
            button("Удалить", f"entry:delete:{entry.entry_id}"),
            InlineKeyboardButton("К дневнику", callback_data=back),
        ],
    ]


def favorite_action_rows(
    favorite: FavoriteFood, offset: int
) -> list[list[InlineKeyboardButton]]:
    def button(label: str, action: str) -> InlineKeyboardButton:
        return InlineKeyboardButton(label, callback_data=contextual(action, offset))

    rows = [
        [
            InlineKeyboardButton(
                "Записать", callback_data=f"fav:use:{favorite.favorite_id}"
            ),
            button("Изменить КБЖУ", f"fav:edit:{favorite.favorite_id}"),
        ],
        [
            button("Удалить", f"fav:delete:{favorite.favorite_id}"),
            InlineKeyboardButton("К избранному", callback_data=f"fav:list:{offset}"),
        ],
    ]
    if favorite.unit != UNIT_SERVING:
        rows.insert(
            1, [button("Задать вес порции", f"fav:serving:{favorite.favorite_id}")]
        )
    return rows


def day_navigation_row(
    day: date, today: date, oldest: date
) -> list[InlineKeyboardButton]:
    """Previous/next-day buttons for the diary, bounded by history and today."""
    row: list[InlineKeyboardButton] = []
    previous = day - timedelta(days=1)
    if previous >= oldest:
        row.append(
            InlineKeyboardButton(
                f"◀ {day_button(previous)}",
                callback_data=f"entry:list:{previous.isoformat()}:0",
            )
        )
    upcoming = day + timedelta(days=1)
    if upcoming <= today:
        row.append(
            InlineKeyboardButton(
                f"{day_button(upcoming)} ▶",
                callback_data=f"entry:list:{upcoming.isoformat()}:0",
            )
        )
    if day != today:
        row.append(InlineKeyboardButton("Сегодня", callback_data="entry:list:0"))
    return row


def export_row(target: str) -> list[InlineKeyboardButton]:
    """Button that sends the shown day, week or month as a CSV file."""
    return [InlineKeyboardButton("Экспорт в CSV", callback_data=f"export:{target}")]


def stats_day_rows(
    days: tuple[DayStats, ...], per_row: int = 4
) -> list[list[InlineKeyboardButton]]:
    """Buttons that open the diary page of each listed statistics day."""
    buttons = [
        InlineKeyboardButton(
            day_button(stats.day),
            callback_data=f"entry:list:{stats.day.isoformat()}:0",
        )
        for stats in days
    ]
    return [
        buttons[start : start + per_row] for start in range(0, len(buttons), per_row)
    ]


def reminder_settings_text(settings: NotificationSettings) -> str:
    """The Reminders panel: what is on, when, and what each one does."""
    zone = settings.timezone or "ваш часовой пояс"
    if settings.reminder_minute is None:
        reminder = "Вечернее напоминание: выключено."
    else:
        reminder = (
            f"Вечернее напоминание: в {minute_text(settings.reminder_minute)} "
            f"({zone}), только если за день нет записей."
        )
    weekly = (
        "Итоги недели: включены, приходят в понедельник утром."
        if settings.weekly_summary
        else "Итоги недели: выключены."
    )
    return (
        f"Напоминания\n\n{reminder}\n{weekly}\n\n"
        "В итогах недели — дни с записями, средние калории, цели, дни с самой "
        "высокой и самой низкой калорийностью и изменение веса."
    )


def reminder_settings_rows(
    settings: NotificationSettings,
) -> list[list[InlineKeyboardButton]]:
    reminder_row = [
        InlineKeyboardButton(
            "Включить напоминание"
            if settings.reminder_minute is None
            else "Изменить время",
            callback_data="notify:reminder:time",
        )
    ]
    if settings.reminder_minute is not None:
        reminder_row.append(
            InlineKeyboardButton(
                "Выключить напоминание", callback_data="notify:reminder:off"
            )
        )
    return [
        reminder_row,
        [
            InlineKeyboardButton(
                "Выключить итоги недели"
                if settings.weekly_summary
                else "Включить итоги недели",
                callback_data="notify:weekly:off"
                if settings.weekly_summary
                else "notify:weekly:on",
            )
        ],
    ]
