from __future__ import annotations

import asyncio
import html
import logging
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, Optional, TypeVar
from urllib.parse import urljoin

from telegram import (
    BotCommand,
    BotCommandScopeChat,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Update,
    WebAppInfo,
)
from telegram.constants import ChatType, ParseMode
from telegram.error import BadRequest, TelegramError
from telegram.ext import (
    Application,
    ApplicationBuilder,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from .callbacks import (
    CallbackAction,
    PAGE_SIZE,
    STATS_PAGE_SIZE,
    confirmation_expired,
    parse_callback,
)
from .config import Settings
from .database import Database
from .export import food_csv, weight_csv
from .health import HealthStore
from .photo_ai import (
    MAX_IMAGE_BYTES,
    MAX_IMAGES_PER_REQUEST,
    MAX_OWNER_FAVORITES,
    MAX_OWNER_RECENT,
    MAX_REQUEST_IMAGE_BYTES,
    SUPPORTED_MEDIA_TYPES,
    OwnerFood,
    PhotoAnalysis,
    PhotoAnalyzer,
    PhotoImage,
    PhotoUnavailable,
    build_analyzer,
    owner_foods_from,
)
from .photo_proposals import (
    CANCELLED,
    OPEN,
    SAVED,
    PhotoProposal,
    PhotoProposalStore,
    food_totals,
    has_proposal_buttons,
    missing_weight_alert,
    proposal_keyboard,
    proposal_text,
    saved_items,
    saved_keyboard,
    saved_text,
)
from .domain import (
    EARLIEST_DIARY_DATE,
    NUTRIENT_LABELS,
    AmbiguousQuickAdd,
    FoodEntry,
    WeightRecord,
    UNIT_100G,
    UNIT_SERVING,
    NotFound,
    NotificationSettings,
    Period,
    Session,
    SessionState,
    StateConflict,
    ValidationError,
    WEEKLY_SUMMARY_MINUTE,
    canonical_timezone,
    day_bounds,
    local_date,
    local_datetime,
    minute_text,
    month_bounds,
    normalize_food_name,
    normalize_search_query,
    parse_calories,
    parse_calories_per_serving,
    parse_entry_time,
    parse_goals,
    parse_grams,
    parse_macro,
    parse_macro_per_serving,
    parse_nutrient_value,
    parse_quick_add,
    parse_reminder_time,
    parse_servings,
    parse_weight,
    period_bounds,
    validate_macro_sum,
)
from .render import (
    ADD_FOOD,
    APPLE_HEALTH,
    BUTTON_LABELS,
    CANCEL,
    DAILY_GOAL,
    DIARY,
    DO_NOT_SAVE,
    ENTER_MANUALLY,
    EXPORT_DATA,
    FAVORITES,
    MAIN_MENU,
    MENU_HINT,
    MENU_PROMPT,
    MONTH_STATS,
    PER_SERVING,
    RECENT,
    REMINDERS,
    REMINDER_OFF,
    REMOVE_GOALS,
    SAME_AS_LAST_TIME,
    SAVE_FAVORITE,
    SEARCH_FAVORITES,
    SETTINGS,
    SETTINGS_PROMPT,
    SET_TIMEZONE_FIRST,
    SKIP,
    STATISTICS,
    STATISTICS_PROMPT,
    TIMEZONE,
    UNNAMED_FOOD,
    WEEK_STATS,
    WEIGHT,
    WEIGHT_EDIT_PROMPT,
    button_action,
    day_text,
    kg_change,
    kg_text,
    month_title,
    other_day_progress_text,
    plural,
    relative_day,
    weekday_text,
    CANCEL_KEYBOARD,
    ENTRY_GRAMS_PROMPT,
    ENTRY_NAME_PROMPT,
    ENTRY_SERVINGS_PROMPT,
    ENTRY_TIME_PROMPT,
    FAVORITE_DECISION_KEYBOARD,
    FAVORITE_MATCH_GRAMS_PROMPT,
    FAVORITE_SEARCH_PROMPT,
    FAVORITE_SERVINGS_MANUAL_KEYBOARD,
    FAVORITE_SERVINGS_PROMPT,
    FAVORITE_TO_SERVING_PROMPT,
    FOOD_NAME_PROMPT,
    GOAL_KEYBOARD,
    GOAL_PROMPT,
    MAIN_KEYBOARD,
    MANUAL_ENTRY_KEYBOARD,
    Markup,
    QUICK_ADD_USAGE,
    REPEAT_KEYBOARD,
    SERVINGS_KEYBOARD,
    SKIP_KEYBOARD,
    STATS_KEYBOARD,
    TIMEZONE_CHANGE_PROMPT,
    TIMEZONE_ONBOARDING_PROMPT,
    TIMEZONE_REQUIRED_MARKUP,
    TIMEZONE_CHANGE_KEYBOARD,
    SETTINGS_KEYBOARD,
    TIMEZONE_SETUP_REQUIRED_PROMPT,
    WEIGHT_PROMPT,
    amount_text,
    contextual,
    entry_action_rows,
    favorite_action_rows,
    macro_text,
    nutrient_edit_prompt,
    day_navigation_row,
    day_stats_block,
    entry_button_text,
    export_row,
    entry_details,
    favorite_button_text,
    favorite_details,
    month_navigation_row,
    navigation_row,
    session_prompt,
    stats_day_rows,
    stats_totals_text,
    goals_summary,
    reminder_settings_rows,
    reminder_settings_text,
    today_progress_text,
    REMINDER_TIME_KEYBOARD,
    REMINDER_TIME_PROMPT,
)
from .notifications import start_notifier, stop_notifier


__all__ = [
    "CallbackAction",
    "parse_callback",
    "PAGE_SIZE",
    "MAIN_KEYBOARD",
    "STATS_KEYBOARD",
    "CANCEL_KEYBOARD",
    "SKIP_KEYBOARD",
    "FAVORITE_DECISION_KEYBOARD",
    "TIMEZONE_REQUIRED_MARKUP",
    "start",
    "cancel",
    "update_timezone",
    "add_command",
    "weight_command",
    "handle_text",
    "handle_callback",
    "unknown_command",
    "handle_non_text",
    "handle_photo",
    "handle_photo_callback",
    "handle_error",
    "build_application",
]

logger = logging.getLogger(__name__)
NOT_SAVED_AS_FAVORITE = "В избранное не сохранено. Запись осталась в дневнике."
NON_TEXT_HINT = "Здесь нужен текст. Выберите действие на клавиатуре."
REMINDER_TURNED_OFF = "Вечернее напоминание выключено."
ACTION_EXPIRED = "Кнопка устарела или не работает."
T = TypeVar("T")
# An input prompt survives restarts and /start resumes it, but only while it is
# in use: a draft left idle this long is abandoned, so a message sent later (say,
# the next day's quick add) is no longer taken as its answer.
SESSION_TTL_SECONDS = 3 * 60 * 60
# Callbacks that only show records. They neither start nor change an input, so
# an open prompt has no reason to block them.
READ_ONLY_CALLBACKS = frozenset(
    {
        "entry_list",
        "entry_view",
        "favorite_list",
        "favorite_view",
        "stats_page",
        "stats_day",
        "weight_view",
        "export",
    }
)


@dataclass
class Turn:
    """Everything the shared handler preamble established for one update."""

    database: Database
    user_id: int
    chat_id: int
    message: Any
    session: Optional[Session]
    session_expired: bool


def _is_admin(context: ContextTypes.DEFAULT_TYPE, user_id: int) -> bool:
    """Whether this account may run admin commands (ADMIN_USER_ID)."""
    return user_id == context.application.bot_data.get("admin_user_id")


def _may_use_ai(context: ContextTypes.DEFAULT_TYPE, user_id: int) -> bool:
    """Whether this account's food may be sent to Claude (AI_USER_IDS)."""
    return user_id in context.application.bot_data.get("ai_user_ids", ())


def _db(context: ContextTypes.DEFAULT_TYPE) -> Database:
    return context.application.bot_data["database"]


async def _call(function: Callable[..., T], *args: object, **kwargs: object) -> T:
    return await asyncio.to_thread(function, *args, **kwargs)


def _identity(update: Update) -> tuple[int, int]:
    if update.effective_user is None or update.effective_chat is None:
        raise RuntimeError("Update has no user or chat identity")
    return update.effective_user.id, update.effective_chat.id


async def _answer(query: Any, *args: Any, **kwargs: Any) -> None:
    """Acknowledge a callback; a stale query must not abort the action itself.

    Telegram refuses to answer a query after a short while (for example when
    the bot catches up after a restart), but the message can still be edited.
    """
    try:
        await query.answer(*args, **kwargs)
    except BadRequest as exc:
        text = exc.message.lower()
        if "query is too old" not in text and "query id is invalid" not in text:
            raise


async def _edit(
    query: Any, text: str, reply_markup: Optional[InlineKeyboardMarkup] = None
) -> None:
    """Edit a callback's message; an identical edit (a repeated tap) is a no-op."""
    try:
        await query.edit_message_text(text, reply_markup=reply_markup)
    except BadRequest as exc:
        if "message is not modified" not in exc.message.lower():
            raise


async def _require_private(update: Update) -> bool:
    chat = update.effective_chat
    if chat is not None and chat.type == ChatType.PRIVATE:
        return True
    if chat is None:
        if update.callback_query is not None:
            await _answer(update.callback_query, "Это действие недоступно.")
        return False
    if update.callback_query is not None:
        await _answer(
            update.callback_query,
            "Откройте личный чат с ботом: дневник питания виден только вам.",
            show_alert=True,
        )
    elif update.effective_message is not None:
        await update.effective_message.reply_text(
            "Напишите боту в личный чат: дневник питания виден только вам."
        )
    return False


async def _active_session(
    database: Database, user_id: int, chat_id: int
) -> tuple[Optional[Session], bool]:
    """Fetch the current session, clearing and flagging it when expired."""
    session = await _call(database.get_session, user_id, chat_id)
    if session is None or not _session_expired(session, database.now_epoch()):
        return session, False
    # Onboarding is mandatory, so its prompt never goes stale: a timezone sent
    # the next day is still the answer it asked for.
    if (
        session.state == SessionState.WAIT_TIMEZONE
        and await _call(database.get_timezone, user_id) is None
    ):
        return session, False
    await _call(database.clear_session, user_id, chat_id)
    return None, True


async def _begin(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    *,
    register_user: bool = False,
) -> Optional[Turn]:
    """Shared message-handler preamble; returns None when the update is ignored."""
    if not await _require_private(update) or update.effective_message is None:
        return None
    user_id, chat_id = _identity(update)
    database = _db(context)
    if register_user:
        await _call(database.ensure_user, user_id)
    session, expired = await _active_session(database, user_id, chat_id)
    return Turn(database, user_id, chat_id, update.effective_message, session, expired)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    turn = await _begin(update, context, register_user=True)
    if turn is None:
        return
    database = turn.database
    timezone_name = await _call(database.get_timezone, turn.user_id)
    session = turn.session
    if session is not None:
        if timezone_name is None and session.state != SessionState.WAIT_TIMEZONE:
            session = await _call(
                database.start_session,
                turn.user_id,
                turn.chat_id,
                SessionState.WAIT_TIMEZONE,
                prompt_pending=True,
            )
        else:
            refreshed = replace(session, updated_at_utc=database.now_epoch())
            session = await _call(database.update_session, session, refreshed)
        prompt, markup = session_prompt(session, timezone_name is not None)
        await turn.message.reply_text(prompt, reply_markup=markup)
        if session.prompt_pending:
            await _mark_prompt_delivered(database, session)
        return
    if timezone_name is None:
        await _start_with_prompt(
            database,
            turn.user_id,
            turn.chat_id,
            SessionState.WAIT_TIMEZONE,
            turn.message,
            TIMEZONE_ONBOARDING_PROMPT,
            TIMEZONE_REQUIRED_MARKUP,
        )
        return
    await turn.message.reply_text(
        f"Это дневник питания. {MENU_HINT}", reply_markup=MAIN_KEYBOARD
    )


async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    turn = await _begin(update, context)
    if turn is None:
        return
    database = turn.database
    timezone_name = await _call(database.get_timezone, turn.user_id)
    if timezone_name is None:
        await _start_with_prompt(
            database,
            turn.user_id,
            turn.chat_id,
            SessionState.WAIT_TIMEZONE,
            turn.message,
            TIMEZONE_SETUP_REQUIRED_PROMPT,
            TIMEZONE_REQUIRED_MARKUP,
        )
        return
    await _call(database.clear_session, turn.user_id, turn.chat_id)
    text = (
        NOT_SAVED_AS_FAVORITE
        if turn.session is not None
        and turn.session.state == SessionState.WAIT_SAVE_FAVORITE
        else "Отменено."
    )
    await turn.message.reply_text(text, reply_markup=MAIN_KEYBOARD)
    if turn.session is not None:
        await _return_to_item(turn, turn.session)


async def update_timezone(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    turn = await _begin(update, context, register_user=True)
    if turn is None:
        return
    database = turn.database
    active = turn.session
    if active is not None and active.state != SessionState.WAIT_TIMEZONE:
        prompt, markup = session_prompt(
            active, await _call(database.get_timezone, turn.user_id) is not None
        )
        await turn.message.reply_text(
            "Сначала завершите или отмените текущий ввод, затем меняйте часовой "
            "пояс.\n\n" + prompt,
            reply_markup=markup,
        )
        await _mark_prompt_delivered(database, active)
        return
    await _start_with_prompt(
        database,
        turn.user_id,
        turn.chat_id,
        SessionState.WAIT_TIMEZONE,
        turn.message,
        TIMEZONE_CHANGE_PROMPT,
        TIMEZONE_CHANGE_KEYBOARD,
    )


async def add_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    turn = await _begin(update, context, register_user=True)
    if turn is None or turn.message.text is None:
        return
    database = turn.database
    if turn.session is not None:
        prompt, markup = session_prompt(
            turn.session, await _call(database.get_timezone, turn.user_id) is not None
        )
        await turn.message.reply_text(
            "Сначала завершите или отмените текущий ввод, затем добавляйте еду.\n\n"
            + prompt,
            reply_markup=markup,
        )
        await _mark_prompt_delivered(database, turn.session)
        return
    if await _call(database.get_timezone, turn.user_id) is None:
        await _start_with_prompt(
            database,
            turn.user_id,
            turn.chat_id,
            SessionState.WAIT_TIMEZONE,
            turn.message,
            TIMEZONE_ONBOARDING_PROMPT,
            TIMEZONE_REQUIRED_MARKUP,
        )
        return
    parts = turn.message.text.split(maxsplit=1)
    payload = parts[1].strip() if len(parts) > 1 else ""
    usage = QUICK_ADD_USAGE
    try:
        if payload and await _log_quick_add(turn, payload):
            return
    except AmbiguousQuickAdd as exc:
        usage = str(exc)
    await turn.message.reply_text(usage, reply_markup=MAIN_KEYBOARD)


async def _start_weight_prompt(turn: Turn) -> None:
    """Show the weight summary and ask for a new measurement."""
    summary = await _weight_summary(turn.database, turn.user_id)
    prompt = WEIGHT_PROMPT if summary is None else f"{summary}\n\n{WEIGHT_PROMPT}"
    await _start_with_prompt(
        turn.database,
        turn.user_id,
        turn.chat_id,
        SessionState.WAIT_WEIGHT,
        turn.message,
        prompt,
        CANCEL_KEYBOARD,
    )


async def weight_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    turn = await _begin(update, context, register_user=True)
    if turn is None or turn.message.text is None:
        return
    database = turn.database
    if turn.session is not None:
        prompt, markup = session_prompt(
            turn.session, await _call(database.get_timezone, turn.user_id) is not None
        )
        await turn.message.reply_text(
            "Сначала завершите или отмените текущий ввод, затем записывайте вес.\n\n"
            + prompt,
            reply_markup=markup,
        )
        await _mark_prompt_delivered(database, turn.session)
        return
    if await _call(database.get_timezone, turn.user_id) is None:
        await _start_with_prompt(
            database,
            turn.user_id,
            turn.chat_id,
            SessionState.WAIT_TIMEZONE,
            turn.message,
            TIMEZONE_ONBOARDING_PROMPT,
            TIMEZONE_REQUIRED_MARKUP,
        )
        return
    parts = turn.message.text.split(maxsplit=1)
    payload = parts[1].strip() if len(parts) > 1 else ""
    if not payload:
        await _start_weight_prompt(turn)
        return
    try:
        weight = parse_weight(payload)
    except ValidationError as exc:
        await turn.message.reply_text(str(exc), reply_markup=MAIN_KEYBOARD)
        return
    message_date = getattr(turn.message, "date", None)
    measured_at = (
        int(message_date.timestamp())
        if message_date is not None
        else database.now_epoch()
    )
    record = await _call(database.add_weight, turn.user_id, measured_at, weight)
    await _send_weight_receipt(database, turn.user_id, turn.message, record)


async def _log_quick_add(turn: Turn, text: str) -> bool:
    """Try to log the text as a one-message food entry; True when handled.

    AmbiguousQuickAdd is left to the caller, which may have a better answer
    than its hint.
    """
    try:
        quick = parse_quick_add(text)
    except AmbiguousQuickAdd:
        raise
    except ValidationError as exc:
        await turn.message.reply_text(str(exc), reply_markup=MAIN_KEYBOARD)
        return True
    if quick is None:
        return False
    message_date = getattr(turn.message, "date", None)
    event_epoch = (
        int(message_date.timestamp())
        if message_date is not None
        else turn.database.now_epoch()
    )
    entry = await _call(
        turn.database.add_entry,
        turn.user_id,
        event_epoch,
        quick.name,
        quick.calories_per_100g,
        quick.serving_grams,
        quick.protein_per_100g,
        quick.fat_per_100g,
        quick.carbs_per_100g,
    )
    await _send_receipt(turn.database, turn.user_id, turn.message, entry)
    return True


async def _today_progress(database: Database, user_id: int) -> str:
    """Calorie total for the user's local today, with goal progress if set."""
    timezone_name = await _call(database.get_timezone, user_id)
    if timezone_name is None:
        return ""
    bounds = period_bounds(Period.TODAY, timezone_name)
    stats = await _call(database.stats, user_id, bounds.start_utc, bounds.end_utc)
    goals = await _call(database.get_goals, user_id)
    return today_progress_text(stats, goals)


async def _entry_day_progress(database: Database, user_id: int, entry: Any) -> str:
    """Progress of the entry's own local day, which is named unless it is today.

    A message can be processed after midnight, or after an outage, while its
    entry keeps the time it was sent.
    """
    timezone_name = await _call(database.get_timezone, user_id)
    if timezone_name is not None:
        day = local_date(entry.eaten_at_utc, timezone_name)
        today = local_date(database.now_epoch(), timezone_name)
        if day != today:
            bounds = day_bounds(day, timezone_name)
            stats = await _call(
                database.stats, user_id, bounds.start_utc, bounds.end_utc
            )
            return other_day_progress_text(day, today, stats)
    return await _today_progress(database, user_id)


async def _send_receipt(
    database: Database,
    user_id: int,
    message: Any,
    entry: Any,
    restore_keyboard: bool = False,
) -> None:
    """Confirm a saved entry with its details and Undo/Edit inline actions."""
    progress = await _entry_day_progress(database, user_id, entry)
    text = (
        f"Записано: {entry.name or UNNAMED_FOOD} · {amount_text(entry.nutrition)}\n"
        f"{entry.nutrition.calories:.0f} ккал\n"
        f"{macro_text(entry.nutrition.protein, entry.nutrition.fat, entry.nutrition.carbs)}\n"
        f"{progress}"
    )
    rows = [
        [
            InlineKeyboardButton(
                "Отменить",
                callback_data=(f"entry:undo:{entry.entry_id}:{database.now_epoch()}"),
            ),
            InlineKeyboardButton(
                "Изменить", callback_data=f"entry:view:{entry.entry_id}:0"
            ),
        ]
    ]
    if entry.name is not None:
        rows.append(
            [
                InlineKeyboardButton(
                    "В избранное",
                    callback_data=f"entry:fav:{entry.entry_id}",
                )
            ]
        )
    if restore_keyboard:
        await message.reply_text("Сохранено в дневник.", reply_markup=MAIN_KEYBOARD)
    await message.reply_text(text, reply_markup=InlineKeyboardMarkup(rows))


async def _send_weight_receipt(
    database: Database,
    user_id: int,
    message: Any,
    record: WeightRecord,
    restore_keyboard: bool = False,
    edited: bool = False,
    viewing: bool = False,
) -> None:
    if restore_keyboard:
        await message.reply_text(
            "Вес исправлен." if edited else "Вес записан.",
            reply_markup=STATS_KEYBOARD,
        )
    timezone_name = await _call(database.get_timezone, user_id)
    measured_on = local_date(record.measured_at_utc, timezone_name or "UTC")
    summary = await _weight_summary(database, user_id)
    label = "Измерение" if viewing else "Исправлено" if edited else "Записано"
    text = f"{label}: {kg_text(record.weight_kg)} · {day_text(measured_on)}"
    if summary:
        text += f"\n\n{summary}"
    await message.reply_text(
        text,
        reply_markup=InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(
                        "Исправить",
                        callback_data=f"weight:edit:{record.weight_id}",
                    ),
                    InlineKeyboardButton(
                        "Удалить измерение" if edited or viewing else "Отменить",
                        callback_data=f"weight:undo:{record.weight_id}",
                    ),
                ],
                [InlineKeyboardButton("К статистике", callback_data="menu:progress")],
            ]
        ),
    )


async def _entry_card(
    database: Database,
    user_id: int,
    entry: FoodEntry,
    offset: int = 0,
    day: Optional[str] = None,
) -> tuple[str, InlineKeyboardMarkup]:
    timezone_name = await _call(database.get_timezone, user_id)
    if day is None and timezone_name is not None:
        day = local_date(entry.eaten_at_utc, timezone_name).isoformat()
    text = f"{entry_details(entry, timezone_name)}\n\nЧто изменить?"
    return text, InlineKeyboardMarkup(entry_action_rows(entry, offset, day))


async def _return_to_item(turn: Turn, session: Session) -> None:
    if (
        session.state
        in {
            SessionState.WAIT_ENTRY_GRAMS,
            SessionState.WAIT_ENTRY_NAME,
            SessionState.WAIT_ENTRY_TIME,
            SessionState.WAIT_ENTRY_AMENDMENT,
        }
        and session.selected_entry_id is not None
    ):
        entry = await _call(
            turn.database.get_entry, turn.user_id, session.selected_entry_id
        )
        if entry is not None:
            text, keyboard = await _entry_card(
                turn.database,
                turn.user_id,
                entry,
                session.return_offset,
                session.return_day,
            )
            await turn.message.reply_text(text, reply_markup=keyboard)
    elif session.state in {
        SessionState.WAIT_FAVORITE_AMENDMENT,
        SessionState.WAIT_FAVORITE_TO_SERVING,
    }:
        favorite = await _call(
            turn.database.get_favorite, turn.user_id, session.selected_favorite_id
        )
        if favorite is not None:
            await turn.message.reply_text(
                favorite_details(favorite),
                reply_markup=InlineKeyboardMarkup(
                    favorite_action_rows(favorite, session.return_offset)
                ),
            )
    elif (
        session.state == SessionState.WAIT_WEIGHT_EDIT
        and session.selected_weight_id is not None
    ):
        record = await _call(
            turn.database.get_weight, turn.user_id, session.selected_weight_id
        )
        if record is not None:
            await _send_weight_receipt(
                turn.database, turn.user_id, turn.message, record, viewing=True
            )


async def _weight_summary(database: Database, user_id: int) -> Optional[str]:
    """Latest weight plus the floating 7-day average and week-over-week delta."""
    latest = await _call(database.latest_weight, user_id)
    if latest is None:
        return None
    timezone_name = await _call(database.get_timezone, user_id)
    if timezone_name is None:
        return f"Последний вес: {kg_text(latest.weight_kg)}."
    today = local_date(database.now_epoch(), timezone_name)
    week_start = day_bounds(today - timedelta(days=6), timezone_name).start_utc
    week_end = day_bounds(today, timezone_name).end_utc
    previous_start = day_bounds(today - timedelta(days=13), timezone_name).start_utc
    current = await _call(database.average_weight, user_id, week_start, week_end)
    previous = await _call(database.average_weight, user_id, previous_start, week_start)
    measured_on = local_date(latest.measured_at_utc, timezone_name)
    lines = [
        f"Последний вес: {kg_text(latest.weight_kg)} ({day_text(measured_on, today)})."
    ]
    if current is not None:
        line = f"Среднее за 7 дней: {kg_text(current)}"
        if previous is not None:
            line += f" ({kg_change(current - previous)} к прошлой неделе)"
        lines.append(line + ".")
    return "\n".join(lines)


async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    turn = await _begin(update, context, register_user=True)
    if turn is None or turn.message.text is None:
        return
    text = turn.message.text.strip()
    database = turn.database
    if await _handle_photo_correction(turn, context, text):
        return

    text = button_action(text)
    if text == CANCEL:
        if (
            turn.session is not None
            and turn.session.state == SessionState.WAIT_SAVE_FAVORITE
        ):
            await _call(database.clear_session, turn.user_id, turn.chat_id)
            await turn.message.reply_text(
                NOT_SAVED_AS_FAVORITE,
                reply_markup=MAIN_KEYBOARD,
            )
            return
        await cancel(update, context)
        return

    session = turn.session
    timezone_name = await _call(database.get_timezone, turn.user_id)
    if turn.session_expired:
        if timezone_name is None:
            await _start_with_prompt(
                database,
                turn.user_id,
                turn.chat_id,
                SessionState.WAIT_TIMEZONE,
                turn.message,
                "Прошлый ввод устарел. Чтобы продолжить, укажите часовой пояс:",
                TIMEZONE_REQUIRED_MARKUP,
            )
            return
        # The draft was abandoned; this message is not its answer, so it is
        # handled as if no input were open.
        await turn.message.reply_text(
            "Прошлый незавершённый ввод устарел.", reply_markup=MAIN_KEYBOARD
        )
    message_id = getattr(turn.message, "message_id", None)
    if session is not None and (
        session.prompt_pending
        or (message_id is not None and message_id == session.last_message_id)
    ):
        prompt, markup = session_prompt(session, timezone_name is not None)
        prefix = (
            "Прошлый вопрос мог не дойти."
            if session.prompt_pending
            else "Это сообщение уже обработано."
        )
        await turn.message.reply_text(f"{prefix}\n\n{prompt}", reply_markup=markup)
        if session.prompt_pending:
            await _mark_prompt_delivered(database, session)
        return
    if timezone_name is None and (
        session is None or session.state != SessionState.WAIT_TIMEZONE
    ):
        await _start_with_prompt(
            database,
            turn.user_id,
            turn.chat_id,
            SessionState.WAIT_TIMEZONE,
            turn.message,
            TIMEZONE_ONBOARDING_PROMPT,
            TIMEZONE_REQUIRED_MARKUP,
        )
        return

    if session is not None:
        await _handle_session_text(update, context, session, text)
        return

    if text == ADD_FOOD:
        await _start_with_prompt(
            database,
            turn.user_id,
            turn.chat_id,
            SessionState.WAIT_FOOD_NAME,
            turn.message,
            FOOD_NAME_PROMPT,
            SKIP_KEYBOARD,
        )
    elif text == DIARY:
        await _show_entries(update, context, 0)
    elif text == STATISTICS:
        await turn.message.reply_text(STATISTICS_PROMPT, reply_markup=STATS_KEYBOARD)
    elif text == SETTINGS:
        await turn.message.reply_text(SETTINGS_PROMPT, reply_markup=SETTINGS_KEYBOARD)
    elif text == APPLE_HEALTH:
        await _health_action(update, context, [])
    elif text == EXPORT_DATA:
        await _send_export(turn, timezone_name)
    elif text == WEEK_STATS:
        await _show_daily_stats(update, context, Period.WEEK, 0)
    elif text == MONTH_STATS:
        await _show_daily_stats(update, context, Period.MONTH, 0)
    elif text == SEARCH_FAVORITES:
        await _start_with_prompt(
            database,
            turn.user_id,
            turn.chat_id,
            SessionState.WAIT_FAVORITE_SEARCH,
            turn.message,
            FAVORITE_SEARCH_PROMPT,
            CANCEL_KEYBOARD,
        )
    elif text == FAVORITES:
        await _show_favorites(update, context, 0)
    elif text == RECENT:
        await _show_recent(update, context)
    elif text == DAILY_GOAL:
        goals = await _call(database.get_goals, turn.user_id)
        current = goals_summary(goals)
        prompt = f"Ваши цели: {current}. {GOAL_PROMPT}" if current else GOAL_PROMPT
        await _start_with_prompt(
            database,
            turn.user_id,
            turn.chat_id,
            SessionState.WAIT_GOAL,
            turn.message,
            prompt,
            GOAL_KEYBOARD,
        )
    elif text == WEIGHT:
        await _start_weight_prompt(turn)
    elif text == TIMEZONE:
        await _start_with_prompt(
            database,
            turn.user_id,
            turn.chat_id,
            SessionState.WAIT_TIMEZONE,
            turn.message,
            TIMEZONE_CHANGE_PROMPT,
            TIMEZONE_CHANGE_KEYBOARD,
        )
    elif text == MAIN_MENU:
        await turn.message.reply_text(MENU_PROMPT, reply_markup=MAIN_KEYBOARD)
    elif text == REMINDERS:
        await _show_reminder_settings(database, turn.user_id, turn.message)
    else:
        hint = MENU_HINT
        try:
            if await _log_quick_add(turn, text):
                return
        except AmbiguousQuickAdd as exc:
            # «творог 5 200 г»: Claude can tell a fat percentage from calories;
            # without Claude the user is told how to write it.
            hint = str(exc)
        if not await _propose_from_words(turn, context, text):
            await turn.message.reply_text(hint, reply_markup=MAIN_KEYBOARD)


async def _handle_session_text(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    session: Session,
    text: str,
) -> None:
    message = update.effective_message
    if message is None:
        return
    database = _db(context)
    now = database.now_epoch()
    message_date = getattr(message, "date", None)
    event_epoch = int(message_date.timestamp()) if message_date is not None else now
    message_id = getattr(message, "message_id", None)

    try:
        if session.state == SessionState.WAIT_TIMEZONE:
            timezone_name = canonical_timezone(text)
            await _call(database.complete_timezone_session, session, timezone_name, now)
            await message.reply_text(
                f"Часовой пояс: {timezone_name}. Записи будут попадать в ваш "
                f"местный день.\n\nЧтобы записать еду, нажмите «{ADD_FOOD}» или "
                "отправьте одно сообщение: овсянка 370 60 (370 ккал на 100 г, "
                "съедено 60 г).",
                reply_markup=MAIN_KEYBOARD,
            )
        elif session.state == SessionState.WAIT_FOOD_NAME:
            name = None if text == SKIP else _typed_food_name(text)
            favorite = (
                None
                if name is None
                else await _call(database.find_favorite_by_name, session.user_id, name)
            )
            if favorite is None:
                await _advance_with_prompt(
                    database,
                    session,
                    SessionState.WAIT_CALORIES,
                    message,
                    message_id,
                    draft_name=name,
                )
            elif favorite.unit == UNIT_SERVING:
                advanced = await _transition(
                    database,
                    session,
                    SessionState.WAIT_FAVORITE_SERVINGS,
                    message_id,
                    draft_name=name,
                    selected_favorite_id=favorite.favorite_id,
                )
                await message.reply_text(
                    f"Есть в избранном: {favorite.name} "
                    f"({favorite.calories_per_100g:.0f} ккал на порцию). "
                    f"{FAVORITE_SERVINGS_PROMPT}",
                    reply_markup=FAVORITE_SERVINGS_MANUAL_KEYBOARD,
                )
                await _mark_prompt_delivered(database, advanced)
            else:
                advanced = await _transition(
                    database,
                    session,
                    SessionState.WAIT_FAVORITE_GRAMS,
                    message_id,
                    draft_name=name,
                    selected_favorite_id=favorite.favorite_id,
                )
                await message.reply_text(
                    f"Есть в избранном: {favorite.name} "
                    f"({favorite.calories_per_100g:.0f} ккал на 100 г). "
                    f"{FAVORITE_MATCH_GRAMS_PROMPT}",
                    reply_markup=MANUAL_ENTRY_KEYBOARD,
                )
                await _mark_prompt_delivered(database, advanced)
        elif session.state == SessionState.WAIT_CALORIES:
            if text == PER_SERVING and session.draft_unit == UNIT_100G:
                await _advance_with_prompt(
                    database,
                    session,
                    SessionState.WAIT_CALORIES,
                    message,
                    message_id,
                    draft_unit=UNIT_SERVING,
                )
            else:
                serving_mode = session.draft_unit == UNIT_SERVING
                calories = (
                    parse_calories_per_serving(text)
                    if serving_mode
                    else parse_calories(text)
                )
                await _advance_with_prompt(
                    database,
                    session,
                    SessionState.WAIT_GRAMS,
                    message,
                    message_id,
                    calories_per_100g=calories,
                )
        elif session.state == SessionState.WAIT_GRAMS:
            if session.draft_unit == UNIT_SERVING:
                servings = parse_servings(text)
                await _advance_with_prompt(
                    database,
                    session,
                    SessionState.WAIT_PROTEIN,
                    message,
                    message_id,
                    draft_servings=servings,
                )
            else:
                grams = parse_grams(text)
                await _advance_with_prompt(
                    database,
                    session,
                    SessionState.WAIT_PROTEIN,
                    message,
                    message_id,
                    serving_grams=grams,
                )
        elif session.state == SessionState.WAIT_PROTEIN:
            protein = (
                None if text == SKIP else _parse_draft_macro(session, text, "protein")
            )
            if session.draft_unit == UNIT_100G:
                validate_macro_sum(
                    protein, session.fat_per_100g, session.carbs_per_100g
                )
            await _advance_with_prompt(
                database,
                session,
                SessionState.WAIT_FAT,
                message,
                message_id,
                protein_per_100g=protein,
            )
        elif session.state == SessionState.WAIT_FAT:
            fat = None if text == SKIP else _parse_draft_macro(session, text, "fat")
            if session.draft_unit == UNIT_100G:
                validate_macro_sum(
                    session.protein_per_100g, fat, session.carbs_per_100g
                )
            await _advance_with_prompt(
                database,
                session,
                SessionState.WAIT_CARBS,
                message,
                message_id,
                fat_per_100g=fat,
            )
        elif session.state == SessionState.WAIT_CARBS:
            carbs = None if text == SKIP else _parse_draft_macro(session, text, "carbs")
            if session.draft_unit == UNIT_100G:
                validate_macro_sum(
                    session.protein_per_100g, session.fat_per_100g, carbs
                )
            completed = replace(
                session, carbs_per_100g=carbs, last_message_id=message_id
            )
            entry = await _call(database.complete_food_draft, completed, event_epoch)
            await _send_receipt(
                database, session.user_id, message, entry, restore_keyboard=True
            )
        elif session.state == SessionState.WAIT_SAVE_FAVORITE:
            if text == SAVE_FAVORITE:
                await _call(
                    database.save_session_as_favorite,
                    session.user_id,
                    session.chat_id,
                    now,
                )
                await message.reply_text(
                    "Сохранено в избранное.", reply_markup=MAIN_KEYBOARD
                )
            elif text == DO_NOT_SAVE:
                await _call(database.clear_session, session.user_id, session.chat_id)
                await message.reply_text("Готово.", reply_markup=MAIN_KEYBOARD)
            else:
                await message.reply_text(
                    f"Нажмите «{SAVE_FAVORITE}» или «{DO_NOT_SAVE}».",
                    reply_markup=FAVORITE_DECISION_KEYBOARD,
                )
        elif session.state == SessionState.WAIT_FAVORITE_SEARCH:
            query = normalize_search_query(text)
            matches = await _call(database.search_favorites, session.user_id, query, 21)
            favorites = matches[:20]
            if not favorites:
                await message.reply_text(
                    "В избранном ничего не нашлось. Попробуйте другое название или "
                    "добавьте новую еду.",
                    reply_markup=InlineKeyboardMarkup(
                        [
                            [
                                InlineKeyboardButton(
                                    "Искать ещё", callback_data="menu:search"
                                ),
                                InlineKeyboardButton(
                                    "Всё избранное", callback_data="fav:list:0"
                                ),
                            ],
                            [InlineKeyboardButton(ADD_FOOD, callback_data="menu:add")],
                        ]
                    ),
                )
            else:
                keyboard = InlineKeyboardMarkup(
                    [
                        [
                            InlineKeyboardButton(
                                favorite_button_text(favorite),
                                callback_data=f"fav:use:{favorite.favorite_id}",
                            )
                        ]
                        for favorite in favorites
                    ]
                    + [
                        [
                            InlineKeyboardButton(
                                "Искать ещё", callback_data="menu:search"
                            ),
                            InlineKeyboardButton(
                                "Всё избранное", callback_data="fav:list:0"
                            ),
                        ]
                    ]
                )
                label = (
                    "Выберите еду (первые 20 совпадений):"
                    if len(matches) > 20
                    else "Выберите еду:"
                )
                await message.reply_text(label, reply_markup=keyboard)
            await message.reply_text(
                "Выберите еду из списка выше или найдите другую."
                if favorites
                else MENU_PROMPT,
                reply_markup=MAIN_KEYBOARD,
            )
            await _call(database.clear_session, session.user_id, session.chat_id)
        elif session.state in {
            SessionState.WAIT_FAVORITE_GRAMS,
            SessionState.WAIT_FAVORITE_SERVINGS,
        }:
            if text == ENTER_MANUALLY and session.draft_name is not None:
                await _advance_with_prompt(
                    database,
                    session,
                    SessionState.WAIT_CALORIES,
                    message,
                    message_id,
                    selected_favorite_id=None,
                )
            else:
                amount = (
                    parse_servings(text)
                    if session.state == SessionState.WAIT_FAVORITE_SERVINGS
                    else parse_grams(text)
                )
                entry = await _call(
                    database.use_selected_favorite,
                    session.user_id,
                    session.chat_id,
                    amount,
                    event_epoch,
                )
                await _send_receipt(
                    database, session.user_id, message, entry, restore_keyboard=True
                )
        elif session.state == SessionState.WAIT_RECENT_GRAMS:
            amount = (
                None
                if text == SAME_AS_LAST_TIME
                else _parse_entry_amount(session, text)
            )
            entry = await _call(
                database.use_selected_entry,
                session.user_id,
                session.chat_id,
                amount,
                event_epoch,
            )
            await _send_receipt(
                database, session.user_id, message, entry, restore_keyboard=True
            )
        elif session.state == SessionState.WAIT_GOAL:
            changes = None if text == REMOVE_GOALS else parse_goals(text)
            goals = await _call(database.complete_goals_session, session, changes, now)
            summary = goals_summary(goals)
            await message.reply_text(
                f"Цели сохранены: {summary}." if summary else "Целей больше нет.",
                reply_markup=MAIN_KEYBOARD,
            )
        elif session.state == SessionState.WAIT_REMINDER_TIME:
            minute = None if text == REMINDER_OFF else parse_reminder_time(text)
            settings = await _call(
                database.complete_reminder_session, session, minute, now
            )
            await message.reply_text(
                _reminder_confirmation(settings, now), reply_markup=MAIN_KEYBOARD
            )
        elif session.state == SessionState.WAIT_ENTRY_GRAMS:
            amount = _parse_entry_amount(session, text)
            entry = await _call(
                database.update_entry_amount,
                session.user_id,
                session.chat_id,
                amount,
                now,
            )
            await message.reply_text(
                f"Количество изменено: {amount_text(entry.nutrition)} "
                f"({entry.nutrition.calories:.0f} ккал).",
                reply_markup=MAIN_KEYBOARD,
            )
        elif session.state == SessionState.WAIT_ENTRY_NAME:
            entry = await _call(
                database.update_entry_name,
                session.user_id,
                session.chat_id,
                _typed_food_name(text),
                now,
            )
            await message.reply_text(
                f"Новое название: {entry.name}.", reply_markup=MAIN_KEYBOARD
            )
        elif session.state == SessionState.WAIT_ENTRY_AMENDMENT:
            value = parse_nutrient_value(text, session.selected_nutrient or "Число")
            entry = await _call(
                database.update_entry_field,
                session.user_id,
                session.chat_id,
                value,
                now,
            )
            await message.reply_text(
                "Запись изменена.",
                reply_markup=MAIN_KEYBOARD,
            )
        elif session.state == SessionState.WAIT_FAVORITE_TO_SERVING:
            grams = parse_grams(text)
            favorite = await _call(
                database.convert_favorite_to_serving,
                session.user_id,
                session.chat_id,
                grams,
                now,
            )
            await message.reply_text(
                "Теперь эта еда считается порциями.",
                reply_markup=MAIN_KEYBOARD,
            )
        elif session.state == SessionState.WAIT_WEIGHT:
            weight = parse_weight(text)
            record = await _call(
                database.complete_weight_session, session, weight, event_epoch
            )
            await _send_weight_receipt(
                database, session.user_id, message, record, restore_keyboard=True
            )
        elif session.state == SessionState.WAIT_WEIGHT_EDIT:
            record = await _call(
                database.complete_weight_edit, session, parse_weight(text)
            )
            await _send_weight_receipt(
                database,
                session.user_id,
                message,
                record,
                restore_keyboard=True,
                edited=True,
            )
        elif session.state == SessionState.WAIT_ENTRY_TIME:
            timezone_name = await _call(database.get_timezone, session.user_id)
            if timezone_name is None:
                raise StateConflict("Timezone is required to edit entry time")
            entry = (
                await _call(
                    database.get_entry, session.user_id, session.selected_entry_id
                )
                if session.selected_entry_id is not None
                else None
            )
            if entry is None:
                raise NotFound("Food entry not found")
            # A bare HH:MM keeps the entry on its own day: retiming yesterday's
            # dinner must not move it to today.
            eaten_at = parse_entry_time(
                text,
                timezone_name,
                now,
                local_date(entry.eaten_at_utc, timezone_name),
            )
            await _call(
                database.update_entry_time,
                session.user_id,
                session.chat_id,
                eaten_at,
                now,
            )
            await message.reply_text(
                "Время записи изменено.", reply_markup=MAIN_KEYBOARD
            )
        elif session.state == SessionState.WAIT_FAVORITE_AMENDMENT:
            if session.selected_nutrient not in {
                "calories",
                "protein",
                "fat",
                "carbs",
            }:
                raise StateConflict("Favorite amendment context is incomplete")
            # Unit-specific limits are enforced by the database against the
            # favorite's own unit (per 100g or per serving).
            value = parse_nutrient_value(text, session.selected_nutrient)
            await _call(
                database.complete_favorite_amendment,
                session.user_id,
                session.chat_id,
                value,
                now,
            )
            await message.reply_text("Избранное изменено.", reply_markup=MAIN_KEYBOARD)
        else:
            raise StateConflict("Unknown workflow state")
        if session.state != SessionState.WAIT_WEIGHT_EDIT:
            await _return_to_item(
                Turn(database, session.user_id, session.chat_id, message, None, False),
                session,
            )
    except ValidationError as exc:
        current = await _call(database.get_session, session.user_id, session.chat_id)
        if current is not None and current.revision == session.revision:
            refreshed = replace(current, updated_at_utc=database.now_epoch())
            await _call(database.update_session, current, refreshed)
        await message.reply_text(str(exc))
    except (StateConflict, NotFound):
        await _call(database.clear_session, session.user_id, session.chat_id)
        await message.reply_text(
            "Этот ввод больше не действует. Начните заново.",
            reply_markup=MAIN_KEYBOARD,
        )


def _typed_food_name(text: str) -> str:
    """A food name; a button of another keyboard still on screen is not one."""
    if text in BUTTON_LABELS:
        raise ValidationError(
            f"«{text}» — это кнопка. Введите название еды или нажмите «{CANCEL}»."
        )
    return normalize_food_name(text)


def _parse_draft_macro(session: Session, text: str, label: str) -> float:
    if session.draft_unit == UNIT_SERVING:
        return parse_macro_per_serving(text, label)
    return parse_macro(text, label)


def _parse_entry_amount(session: Session, text: str) -> float:
    """Parse an amount in the selected entry's own unit.

    The unit is carried on the session so the prompt, the validation limits,
    and the error message all agree on grams versus servings.
    """
    if session.draft_unit == UNIT_SERVING:
        return parse_servings(text)
    return parse_grams(text)


async def _transition(
    database: Database,
    session: Session,
    state: SessionState,
    message_id: Optional[int],
    **changes: object,
) -> Session:
    updated = replace(
        session,
        state=state,
        prompt_pending=True,
        last_message_id=message_id,
        updated_at_utc=database.now_epoch(),
        **changes,
    )
    return await _call(database.update_session, session, updated)


async def _mark_prompt_delivered(database: Database, session: Session) -> Session:
    ready = replace(
        session,
        prompt_pending=False,
        updated_at_utc=database.now_epoch(),
    )
    return await _call(database.update_session, session, ready)


async def _advance_with_prompt(
    database: Database,
    session: Session,
    state: SessionState,
    message: Any,
    message_id: Optional[int],
    **changes: object,
) -> Session:
    advanced = await _transition(
        database, session, state, message_id=message_id, **changes
    )
    prompt, markup = session_prompt(advanced, True)
    await message.reply_text(prompt, reply_markup=markup)
    return await _mark_prompt_delivered(database, advanced)


async def _start_with_prompt(
    database: Database,
    user_id: int,
    chat_id: int,
    state: SessionState,
    message: Any,
    prompt: str,
    markup: Markup,
    **values: object,
) -> Session:
    values.setdefault("last_message_id", getattr(message, "message_id", None))
    started = await _call(
        database.start_session,
        user_id,
        chat_id,
        state,
        prompt_pending=True,
        **values,
    )
    await message.reply_text(prompt, reply_markup=markup)
    return await _mark_prompt_delivered(database, started)


def _session_expired(session: Session, now_utc: int) -> bool:
    return session.updated_at_utc < now_utc - SESSION_TTL_SECONDS


async def _reprompt(turn: Turn, prefix: str) -> None:
    """Repeat the active session's prompt below a short explanation."""
    session = turn.session
    if session is None:
        return
    has_timezone = await _call(turn.database.get_timezone, turn.user_id) is not None
    prompt, markup = session_prompt(session, has_timezone)
    await turn.message.reply_text(f"{prefix}\n\n{prompt}", reply_markup=markup)
    await _mark_prompt_delivered(turn.database, session)


async def _day_totals_text(
    database: Database,
    user_id: int,
    timezone_name: str,
    day: date,
    today: date,
) -> Optional[str]:
    """Totals block for one local day; None when the day has no entries."""
    bounds = day_bounds(day, timezone_name)
    stats = await _call(database.stats, user_id, bounds.start_utc, bounds.end_utc)
    if stats.entry_count == 0:
        return None
    title = f"Итого за {relative_day(day, today)}"
    goals = await _call(database.get_goals, user_id) if day == today else None
    return stats_totals_text(
        title, stats, None if goals is None else goals.calories, goals
    )


async def _show_daily_stats(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    period: Period,
    offset: int,
    edit: bool = False,
    month: Optional[tuple[int, int]] = None,
) -> None:
    user_id, _ = _identity(update)
    database = _db(context)
    timezone_name = await _call(database.get_timezone, user_id)
    if timezone_name is None:
        if update.effective_message is not None:
            await update.effective_message.reply_text(SET_TIMEZONE_FIRST)
        return
    today = local_date(database.now_epoch(), timezone_name)
    if period == Period.MONTH:
        year, month_number = month or (today.year, today.month)
        bounds = month_bounds(year, month_number, timezone_name)
        shown_month = date(year, month_number, 1)
        prefix = f"stats:month:{shown_month:%Y-%m}"
        title = month_title(shown_month)
    else:
        bounds = period_bounds(period, timezone_name)
        shown_month = None
        prefix = "stats:week"
        title = "Последние 7 дней"
    page = await _call(
        database.daily_breakdown,
        user_id,
        bounds.start_utc,
        bounds.end_utc,
        timezone_name,
        offset,
        STATS_PAGE_SIZE,
    )
    if not page.items and offset > 0:
        page = await _call(
            database.daily_breakdown,
            user_id,
            bounds.start_utc,
            bounds.end_utc,
            timezone_name,
            0,
            STATS_PAGE_SIZE,
        )
    rows: list[list[InlineKeyboardButton]] = []
    if not page.items:
        text = f"{title}: записей нет."
    else:
        blocks = "\n\n".join(day_stats_block(day) for day in page.items)
        text = (
            f"{title}, дни с записями:\n\nНажмите день ниже, чтобы открыть его "
            f"дневник.\n\n{blocks}"
        )
        rows.extend(stats_day_rows(page.items))
        navigation = navigation_row(page, prefix, STATS_PAGE_SIZE)
        if navigation:
            rows.append(navigation)
        rows.append(
            export_row("week" if shown_month is None else f"month:{shown_month:%Y-%m}")
        )
    if shown_month is not None:
        months = month_navigation_row(shown_month.year, shown_month.month, today)
        if months:
            rows.append(months)
    keyboard = InlineKeyboardMarkup(rows) if rows else None
    if edit and update.callback_query is not None:
        await _edit(update.callback_query, text, reply_markup=keyboard)
    elif update.effective_message is not None:
        await update.effective_message.reply_text(text, reply_markup=keyboard)


async def _show_entries(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    offset: int,
    edit: bool = False,
    day: Optional[date] = None,
) -> None:
    """Diary page for one local day (today when ``day`` is None)."""
    user_id, _ = _identity(update)
    database = _db(context)
    timezone_name = await _call(database.get_timezone, user_id)
    if timezone_name is None:
        if update.effective_message is not None:
            await update.effective_message.reply_text(SET_TIMEZONE_FIRST)
        return
    today = local_date(database.now_epoch(), timezone_name)
    oldest = min(EARLIEST_DIARY_DATE, today)
    shown_day = today if day is None else min(max(day, oldest), today)
    is_today = shown_day == today
    bounds = day_bounds(shown_day, timezone_name)
    page = await _call(
        database.page_entries,
        user_id,
        bounds.start_utc,
        bounds.end_utc,
        offset,
        PAGE_SIZE,
    )
    if not page.items and offset > 0:
        page = await _call(
            database.page_entries,
            user_id,
            bounds.start_utc,
            bounds.end_utc,
            0,
            PAGE_SIZE,
        )
    list_prefix = "entry:list" if is_today else f"entry:list:{shown_day.isoformat()}"
    view_suffix = "" if is_today else f":{shown_day.isoformat()}"
    day_label = relative_day(shown_day, today)
    rows: list[list[InlineKeyboardButton]] = []
    if not page.items:
        text = (
            f"Записей за {day_label} нет. Чтобы записать еду на сегодня, нажмите "
            f"«{ADD_FOOD}»."
        )
        rows.append([InlineKeyboardButton(ADD_FOOD, callback_data="menu:add")])
    else:
        totals = await _day_totals_text(
            database, user_id, timezone_name, shown_day, today
        )
        text = f"{totals}\n\nЗаписи за {day_label}:"
        rows = [
            [
                InlineKeyboardButton(
                    entry_button_text(entry, timezone_name),
                    callback_data=(
                        f"entry:view:{entry.entry_id}:{page.offset}{view_suffix}"
                    ),
                )
            ]
            for entry in page.items
        ]
        navigation = navigation_row(page, list_prefix)
        if navigation:
            rows.append(navigation)
        rows.append(export_row(f"day:{shown_day.isoformat()}"))
    day_navigation = day_navigation_row(shown_day, today, oldest)
    if day_navigation:
        rows.append(day_navigation)
    keyboard = InlineKeyboardMarkup(rows)
    if edit and update.callback_query is not None:
        await _edit(update.callback_query, text, reply_markup=keyboard)
    elif update.effective_message is not None:
        await update.effective_message.reply_text(text, reply_markup=keyboard)


async def _show_favorites(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    offset: int,
    edit: bool = False,
) -> None:
    user_id, _ = _identity(update)
    database = _db(context)
    page = await _call(database.page_favorites, user_id, offset, PAGE_SIZE)
    if not page.items and offset > 0:
        page = await _call(database.page_favorites, user_id, 0, PAGE_SIZE)
    if not page.items:
        text = (
            "В избранном пока пусто. Запишите еду и нажмите «В избранное» под "
            "сообщением о записи."
        )
        keyboard = InlineKeyboardMarkup(
            [
                [InlineKeyboardButton(ADD_FOOD, callback_data="menu:add")],
                [InlineKeyboardButton(SEARCH_FAVORITES, callback_data="menu:search")],
            ]
        )
    else:
        rows = [
            [
                InlineKeyboardButton(
                    favorite_button_text(favorite),
                    callback_data=f"fav:view:{favorite.favorite_id}:{page.offset}",
                )
            ]
            for favorite in page.items
        ]
        navigation = navigation_row(page, "fav:list")
        if navigation:
            rows.append(navigation)
        rows.append(
            [InlineKeyboardButton(SEARCH_FAVORITES, callback_data="menu:search")]
        )
        text, keyboard = "Избранное:", InlineKeyboardMarkup(rows)
    if edit and update.callback_query is not None:
        await _edit(update.callback_query, text, reply_markup=keyboard)
    elif update.effective_message is not None:
        await update.effective_message.reply_text(text, reply_markup=keyboard)


async def _show_recent(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    if message is None:
        return
    user_id, _ = _identity(update)
    database = _db(context)
    templates = await _call(database.recent_entry_templates, user_id, 10)
    if not templates:
        await message.reply_text(
            "Здесь появится недавно записанная еда.",
            reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton(ADD_FOOD, callback_data="menu:add")]]
            ),
        )
        return
    keyboard = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    entry_button_text(entry),
                    callback_data=f"recent:use:{entry.entry_id}",
                )
            ]
            for entry in templates
        ]
    )
    await message.reply_text("Что записать ещё раз?", reply_markup=keyboard)


async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if query is None:
        return
    if not await _require_private(update):
        return
    await _answer(query)
    if query.message is None or not query.message.is_accessible:
        return

    action = parse_callback(query.data or "")
    if action is None:
        await _edit(query, ACTION_EXPIRED)
        return

    user_id, chat_id = _identity(update)
    database = _db(context)
    active_session, _ = await _active_session(database, user_id, chat_id)
    if (
        active_session is not None
        and action.kind not in {"cancel", "dismiss"}
        and action.kind not in READ_ONLY_CALLBACKS
    ):
        has_timezone = await _call(database.get_timezone, user_id) is not None
        prompt, markup = session_prompt(active_session, has_timezone)
        await query.message.reply_text(
            f"Сначала завершите текущий ввод или нажмите «{CANCEL}».\n\n{prompt}",
            reply_markup=markup,
        )
        await _mark_prompt_delivered(database, active_session)
        return
    try:
        if (
            action.kind.startswith("entry_")
            and action.record_id is not None
            and action.day is None
        ):
            selected = await _call(database.get_entry, user_id, action.record_id)
            timezone_name = await _call(database.get_timezone, user_id)
            if selected is not None and timezone_name is not None:
                action = replace(
                    action, day=local_date(selected.eaten_at_utc, timezone_name)
                )
        if action.kind == "cancel":
            timezone_name = await _call(database.get_timezone, user_id)
            if timezone_name is None:
                await _edit(query, "Сначала укажите часовой пояс.")
                await _start_with_prompt(
                    database,
                    user_id,
                    chat_id,
                    SessionState.WAIT_TIMEZONE,
                    query.message,
                    TIMEZONE_ONBOARDING_PROMPT,
                    TIMEZONE_REQUIRED_MARKUP,
                )
            elif active_session is None or active_session.state not in {
                SessionState.WAIT_FAVORITE_SEARCH,
                SessionState.WAIT_FAVORITE_GRAMS,
                SessionState.WAIT_FAVORITE_SERVINGS,
                SessionState.WAIT_FAVORITE_AMENDMENT,
                SessionState.WAIT_FAVORITE_TO_SERVING,
                SessionState.WAIT_RECENT_GRAMS,
                SessionState.WAIT_ENTRY_GRAMS,
                SessionState.WAIT_ENTRY_TIME,
                SessionState.WAIT_ENTRY_NAME,
                SessionState.WAIT_ENTRY_AMENDMENT,
                SessionState.WAIT_GOAL,
                SessionState.WAIT_WEIGHT,
                SessionState.WAIT_WEIGHT_EDIT,
            }:
                await _edit(query, "Этот вопрос устарел.")
            else:
                await _call(database.clear_session, user_id, chat_id)
                await _edit(query, "Отменено.")
                await query.message.reply_text(MENU_PROMPT, reply_markup=MAIN_KEYBOARD)
                await _return_to_item(
                    Turn(database, user_id, chat_id, query.message, None, False),
                    active_session,
                )
        elif action.kind == "dismiss":
            await _edit(query, "Ничего не изменено.")
        elif action.kind in {"menu_add", "menu_search"}:
            has_timezone = await _call(database.get_timezone, user_id) is not None
            state = (
                SessionState.WAIT_FOOD_NAME
                if action.kind == "menu_add"
                else SessionState.WAIT_FAVORITE_SEARCH
            )
            prompt = (
                FOOD_NAME_PROMPT
                if action.kind == "menu_add"
                else FAVORITE_SEARCH_PROMPT
            )
            markup = SKIP_KEYBOARD if action.kind == "menu_add" else CANCEL_KEYBOARD
            if not has_timezone:
                state, prompt, markup = (
                    SessionState.WAIT_TIMEZONE,
                    TIMEZONE_ONBOARDING_PROMPT,
                    TIMEZONE_REQUIRED_MARKUP,
                )
            await _start_with_prompt(
                database, user_id, chat_id, state, query.message, prompt, markup
            )
        elif action.kind in {"menu_progress", "menu_settings"}:
            await query.message.reply_text(
                STATISTICS_PROMPT
                if action.kind == "menu_progress"
                else SETTINGS_PROMPT,
                reply_markup=STATS_KEYBOARD
                if action.kind == "menu_progress"
                else SETTINGS_KEYBOARD,
            )
        elif action.kind == "menu_reminders" or action.kind.startswith("notify_"):
            await _handle_notify_action(query, database, user_id, chat_id, action.kind)
        elif (
            action.kind in {"weight_edit", "weight_undo", "weight_view"}
            and action.record_id is not None
        ):
            record = await _call(database.get_weight, user_id, action.record_id)
            if record is None:
                await _edit(
                    query,
                    "Этого измерения больше нет.",
                    reply_markup=InlineKeyboardMarkup(
                        [
                            [
                                InlineKeyboardButton(
                                    "К статистике", callback_data="menu:progress"
                                )
                            ]
                        ]
                    ),
                )
            elif action.kind == "weight_undo":
                await _call(database.delete_weight, user_id, record.weight_id)
                summary = await _weight_summary(database, user_id)
                await _edit(
                    query,
                    "Измерение удалено.\n\n" + (summary or "Измерений пока нет."),
                    reply_markup=InlineKeyboardMarkup(
                        [
                            [
                                InlineKeyboardButton(
                                    "К статистике", callback_data="menu:progress"
                                )
                            ]
                        ]
                    ),
                )
            elif action.kind == "weight_view":
                await _send_weight_receipt(
                    database, user_id, query.message, record, viewing=True
                )
            else:
                timezone_name = await _call(database.get_timezone, user_id)
                measured_on = local_date(record.measured_at_utc, timezone_name or "UTC")
                prompt = (
                    f"Измерение за {day_text(measured_on)}: "
                    f"{kg_text(record.weight_kg)}.\n\n{WEIGHT_EDIT_PROMPT}"
                )
                await _start_with_prompt(
                    database,
                    user_id,
                    chat_id,
                    SessionState.WAIT_WEIGHT_EDIT,
                    query.message,
                    prompt,
                    CANCEL_KEYBOARD,
                    selected_weight_id=record.weight_id,
                    prompt_text=prompt,
                )
        elif action.kind == "entry_list":
            await _show_entries(
                update, context, action.offset, edit=True, day=action.day
            )
        elif action.kind == "stats_page" and action.period is not None:
            month = None
            if action.month is not None:
                year_text, month_text = action.month.split("-")
                month = (int(year_text), int(month_text))
            await _show_daily_stats(
                update,
                context,
                Period(action.period),
                action.offset,
                edit=True,
                month=month,
            )
        elif action.kind == "stats_day":
            timezone_name = await _call(database.get_timezone, user_id)
            if timezone_name is None:
                await _edit(query, SET_TIMEZONE_FIRST)
            else:
                yesterday = local_date(database.now_epoch(), timezone_name) - timedelta(
                    days=1
                )
                await _show_entries(update, context, 0, edit=True, day=yesterday)
        elif action.kind == "export":
            await _send_period_export(database, user_id, query.message, action)
        elif action.kind == "favorite_list":
            await _show_favorites(update, context, action.offset, edit=True)
        elif action.kind == "entry_view" and action.record_id is not None:
            entry = await _call(database.get_entry, user_id, action.record_id)
            if entry is None:
                raise NotFound("Food entry not found")
            text, keyboard = await _entry_card(
                database,
                user_id,
                entry,
                action.offset,
                action.day.isoformat() if action.day else None,
            )
            await _edit(query, text, reply_markup=keyboard)
        elif action.kind == "entry_grams" and action.record_id is not None:
            entry = await _call(database.get_entry, user_id, action.record_id)
            if entry is None:
                raise NotFound("Food entry not found")
            serving_based = entry.nutrition.servings is not None
            started = await _call(
                database.start_session,
                user_id,
                chat_id,
                SessionState.WAIT_ENTRY_GRAMS,
                selected_entry_id=entry.entry_id,
                return_day=action.day.isoformat() if action.day else None,
                return_offset=action.offset,
                draft_unit=UNIT_SERVING if serving_based else UNIT_100G,
                prompt_pending=True,
            )
            await _edit(
                query,
                f"Меняем количество: {entry.name or UNNAMED_FOOD}, "
                f"сейчас {amount_text(entry.nutrition)}.",
            )
            await query.message.reply_text(
                ENTRY_SERVINGS_PROMPT if serving_based else ENTRY_GRAMS_PROMPT,
                reply_markup=CANCEL_KEYBOARD,
            )
            await _mark_prompt_delivered(database, started)
        elif action.kind == "entry_name" and action.record_id is not None:
            entry = await _call(database.get_entry, user_id, action.record_id)
            if entry is None:
                raise NotFound("Food entry not found")
            started = await _call(
                database.start_session,
                user_id,
                chat_id,
                SessionState.WAIT_ENTRY_NAME,
                selected_entry_id=entry.entry_id,
                return_day=action.day.isoformat() if action.day else None,
                return_offset=action.offset,
                prompt_pending=True,
            )
            await _edit(query, f"Меняем название: {entry.name or UNNAMED_FOOD}.")
            await query.message.reply_text(
                ENTRY_NAME_PROMPT, reply_markup=CANCEL_KEYBOARD
            )
            await _mark_prompt_delivered(database, started)
        elif (
            action.kind == "entry_field"
            and action.record_id is not None
            and action.nutrient is not None
        ):
            entry = await _call(database.get_entry, user_id, action.record_id)
            if entry is None:
                raise NotFound("Food entry not found")
            serving_based = entry.nutrition.servings is not None
            started = await _call(
                database.start_session,
                user_id,
                chat_id,
                SessionState.WAIT_ENTRY_AMENDMENT,
                selected_entry_id=entry.entry_id,
                return_day=action.day.isoformat() if action.day else None,
                return_offset=action.offset,
                selected_nutrient=action.nutrient,
                prompt_text=nutrient_edit_prompt(entry, action.nutrient),
                draft_unit=UNIT_SERVING if serving_based else UNIT_100G,
                prompt_pending=True,
            )
            await _edit(
                query,
                f"Меняем {NUTRIENT_LABELS[action.nutrient].lower()}: "
                f"{entry.name or UNNAMED_FOOD}.",
            )
            await query.message.reply_text(
                started.prompt_text,
                reply_markup=CANCEL_KEYBOARD,
            )
            await _mark_prompt_delivered(database, started)
        elif action.kind == "entry_favorite" and action.record_id is not None:
            favorite, created = await _call(
                database.add_favorite_from_entry, user_id, action.record_id
            )
            await query.message.reply_text(
                (
                    f"«{favorite.name}» теперь в избранном."
                    if created
                    else f"«{favorite.name}» в избранном: значения обновлены."
                ),
                reply_markup=MAIN_KEYBOARD,
            )
        elif action.kind == "entry_time" and action.record_id is not None:
            entry = await _call(database.get_entry, user_id, action.record_id)
            if entry is None:
                raise NotFound("Food entry not found")
            started = await _call(
                database.start_session,
                user_id,
                chat_id,
                SessionState.WAIT_ENTRY_TIME,
                selected_entry_id=entry.entry_id,
                return_day=action.day.isoformat() if action.day else None,
                return_offset=action.offset,
                prompt_pending=True,
            )
            await _edit(query, f"Меняем время: {entry.name or UNNAMED_FOOD}.")
            await query.message.reply_text(
                ENTRY_TIME_PROMPT, reply_markup=CANCEL_KEYBOARD
            )
            await _mark_prompt_delivered(database, started)
        elif action.kind == "recent_use" and action.record_id is not None:
            entry = await _call(database.get_entry, user_id, action.record_id)
            if entry is None:
                raise NotFound("Food entry not found")
            serving_based = entry.nutrition.servings is not None
            started = await _call(
                database.start_session,
                user_id,
                chat_id,
                SessionState.WAIT_RECENT_GRAMS,
                selected_entry_id=entry.entry_id,
                return_day=action.day.isoformat() if action.day else None,
                return_offset=action.offset,
                draft_unit=UNIT_SERVING if serving_based else UNIT_100G,
                prompt_pending=True,
            )
            name = entry.name or UNNAMED_FOOD
            await _edit(query, f"Выбрано: {name}")
            amount = "количество порций" if serving_based else "вес в граммах"
            await query.message.reply_text(
                f"{name}: введите {amount} или нажмите "
                f"«{SAME_AS_LAST_TIME}» ({amount_text(entry.nutrition)}):",
                reply_markup=REPEAT_KEYBOARD,
            )
            await _mark_prompt_delivered(database, started)
        elif action.kind == "entry_delete" and action.record_id is not None:
            entry = await _call(database.get_entry, user_id, action.record_id)
            if entry is None:
                raise NotFound("Food entry not found")
            keyboard = InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton(
                            "Удалить",
                            callback_data=contextual(
                                f"entry:dc:{entry.entry_id}:{database.now_epoch()}",
                                action.offset,
                                action.day.isoformat() if action.day else None,
                            ),
                        ),
                        InlineKeyboardButton(
                            "Оставить",
                            callback_data=contextual(
                                f"entry:view:{entry.entry_id}",
                                action.offset,
                                action.day.isoformat() if action.day else None,
                            ),
                        ),
                    ]
                ]
            )
            await _edit(
                query,
                f"Удалить запись: {entry.name or UNNAMED_FOOD} · "
                f"{amount_text(entry.nutrition)}?",
                reply_markup=keyboard,
            )
        elif (
            action.kind in {"entry_delete_confirm", "entry_undo"}
            and action.record_id is not None
        ):
            if confirmation_expired(action, database.now_epoch()):
                await _edit(
                    query,
                    "Отменить уже нельзя. Откройте запись, чтобы изменить или удалить её."
                    if action.kind == "entry_undo"
                    else "Подтверждение устарело. Откройте запись и попробуйте снова.",
                    reply_markup=InlineKeyboardMarkup(
                        [
                            [
                                InlineKeyboardButton(
                                    "Открыть запись",
                                    callback_data=contextual(
                                        f"entry:view:{action.record_id}",
                                        action.offset,
                                        action.day.isoformat() if action.day else None,
                                    ),
                                )
                            ]
                        ]
                    ),
                )
                return
            try:
                await _call(database.delete_entry, user_id, action.record_id)
                text = "Запись удалена."
            except NotFound:
                # A repeated tap, or the entry was deleted elsewhere: the
                # outcome the user asked for already holds.
                text = "Эта запись уже удалена."
            await _edit(
                query,
                text,
                reply_markup=InlineKeyboardMarkup(
                    [
                        [
                            InlineKeyboardButton(
                                "К дневнику",
                                callback_data=(
                                    f"entry:list:{action.day.isoformat()}:{action.offset}"
                                    if action.day
                                    else f"entry:list:{action.offset}"
                                ),
                            )
                        ]
                    ]
                ),
            )
        elif action.kind == "favorite_view" and action.record_id is not None:
            favorite = await _call(database.get_favorite, user_id, action.record_id)
            if favorite is None:
                raise NotFound("Favorite not found")
            await _edit(
                query,
                favorite_details(favorite),
                reply_markup=InlineKeyboardMarkup(
                    favorite_action_rows(favorite, action.offset)
                ),
            )
        elif action.kind == "favorite_use" and action.record_id is not None:
            favorite = await _call(database.get_favorite, user_id, action.record_id)
            if favorite is None:
                raise NotFound("Favorite not found")
            serving_based = favorite.unit == UNIT_SERVING
            started = await _call(
                database.start_session,
                user_id,
                chat_id,
                SessionState.WAIT_FAVORITE_SERVINGS
                if serving_based
                else SessionState.WAIT_FAVORITE_GRAMS,
                selected_favorite_id=favorite.favorite_id,
                return_offset=action.offset,
                prompt_pending=True,
            )
            await _edit(query, f"Выбрано: {favorite.name}")
            if serving_based:
                await query.message.reply_text(
                    f"{favorite.name}: введите количество порций, например 1 или 0,5:",
                    reply_markup=SERVINGS_KEYBOARD,
                )
            else:
                await query.message.reply_text(
                    f"{favorite.name}: сколько съедено, в граммах?",
                    reply_markup=CANCEL_KEYBOARD,
                )
            await _mark_prompt_delivered(database, started)
        elif action.kind == "favorite_to_serving" and action.record_id is not None:
            favorite = await _call(database.get_favorite, user_id, action.record_id)
            if favorite is None:
                raise NotFound("Favorite not found")
            if favorite.unit == UNIT_SERVING:
                await _edit(query, "Эта еда уже считается порциями.")
            else:
                started = await _call(
                    database.start_session,
                    user_id,
                    chat_id,
                    SessionState.WAIT_FAVORITE_TO_SERVING,
                    selected_favorite_id=favorite.favorite_id,
                    return_offset=action.offset,
                    prompt_pending=True,
                )
                await _edit(query, f"Переводим в порции: {favorite.name}.")
                await query.message.reply_text(
                    FAVORITE_TO_SERVING_PROMPT, reply_markup=CANCEL_KEYBOARD
                )
                await _mark_prompt_delivered(database, started)
        elif action.kind == "favorite_edit" and action.record_id is not None:
            favorite = await _call(database.get_favorite, user_id, action.record_id)
            if favorite is None:
                raise NotFound("Favorite not found")
            keyboard = InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton(
                            NUTRIENT_LABELS["calories"],
                            callback_data=contextual(
                                f"fav:field:{favorite.favorite_id}:calories",
                                action.offset,
                            ),
                        ),
                        InlineKeyboardButton(
                            NUTRIENT_LABELS["protein"],
                            callback_data=contextual(
                                f"fav:field:{favorite.favorite_id}:protein",
                                action.offset,
                            ),
                        ),
                    ],
                    [
                        InlineKeyboardButton(
                            NUTRIENT_LABELS["fat"],
                            callback_data=contextual(
                                f"fav:field:{favorite.favorite_id}:fat", action.offset
                            ),
                        ),
                        InlineKeyboardButton(
                            NUTRIENT_LABELS["carbs"],
                            callback_data=contextual(
                                f"fav:field:{favorite.favorite_id}:carbs", action.offset
                            ),
                        ),
                    ],
                    [
                        InlineKeyboardButton(
                            "Назад",
                            callback_data=contextual(
                                f"fav:view:{favorite.favorite_id}", action.offset
                            ),
                        )
                    ],
                ]
            )
            await _edit(
                query,
                favorite_details(favorite) + "\n\nЧто изменить?",
                reply_markup=keyboard,
            )
        elif (
            action.kind == "favorite_field"
            and action.record_id is not None
            and action.nutrient is not None
        ):
            favorite = await _call(database.get_favorite, user_id, action.record_id)
            if favorite is None:
                raise NotFound("Favorite not found")
            started = await _call(
                database.start_session,
                user_id,
                chat_id,
                SessionState.WAIT_FAVORITE_AMENDMENT,
                selected_favorite_id=favorite.favorite_id,
                return_offset=action.offset,
                selected_nutrient=action.nutrient,
                prompt_text=nutrient_edit_prompt(favorite, action.nutrient),
                prompt_pending=True,
            )
            await _edit(
                query,
                f"Меняем {NUTRIENT_LABELS[action.nutrient].lower()}: {favorite.name}.",
            )
            await query.message.reply_text(
                started.prompt_text,
                reply_markup=CANCEL_KEYBOARD,
            )
            await _mark_prompt_delivered(database, started)
        elif action.kind == "favorite_delete" and action.record_id is not None:
            favorite = await _call(database.get_favorite, user_id, action.record_id)
            if favorite is None:
                raise NotFound("Favorite not found")
            keyboard = InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton(
                            "Удалить",
                            callback_data=contextual(
                                f"fav:delete-confirm:{favorite.favorite_id}:{database.now_epoch()}",
                                action.offset,
                            ),
                        ),
                        InlineKeyboardButton(
                            "Оставить",
                            callback_data=contextual(
                                f"fav:view:{favorite.favorite_id}", action.offset
                            ),
                        ),
                    ]
                ]
            )
            await _edit(
                query, f"Удалить из избранного: {favorite.name}?", reply_markup=keyboard
            )
        elif action.kind == "favorite_delete_confirm" and action.record_id is not None:
            if confirmation_expired(action, database.now_epoch()):
                await _edit(
                    query,
                    "Подтверждение устарело. Откройте карточку и попробуйте снова.",
                    reply_markup=InlineKeyboardMarkup(
                        [
                            [
                                InlineKeyboardButton(
                                    "Открыть карточку",
                                    callback_data=contextual(
                                        f"fav:view:{action.record_id}", action.offset
                                    ),
                                )
                            ]
                        ]
                    ),
                )
                return
            try:
                await _call(database.delete_favorite, user_id, action.record_id)
                text = "Удалено из избранного."
            except NotFound:
                text = "В избранном этого уже нет."
            await _edit(
                query,
                text,
                reply_markup=InlineKeyboardMarkup(
                    [
                        [
                            InlineKeyboardButton(
                                "К избранному",
                                callback_data=f"fav:list:{action.offset}",
                            )
                        ]
                    ]
                ),
            )
        else:
            await _edit(query, ACTION_EXPIRED)
    except (NotFound, StateConflict):
        await _edit(query, "Запись не найдена: возможно, она уже удалена.")
    except ValidationError as exc:
        await _edit(query, str(exc))


async def unknown_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    turn = await _begin(update, context)
    if turn is None:
        return
    if turn.session is None:
        await turn.message.reply_text(
            "Неизвестная команда. Отправьте /start или выберите действие на клавиатуре.",
            reply_markup=MAIN_KEYBOARD,
        )
        return
    await _reprompt(turn, "Неизвестная команда.")


async def handle_non_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    turn = await _begin(update, context)
    if turn is None:
        return
    if turn.session is None:
        await turn.message.reply_text(NON_TEXT_HINT, reply_markup=MAIN_KEYBOARD)
        return
    await _reprompt(turn, "Отправьте ответ текстом.")


async def handle_photo(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Admin-only: let Claude recognize food in a photo and log it."""
    analyzer: Optional[PhotoAnalyzer] = context.application.bot_data.get(
        "photo_analyzer"
    )
    if (
        analyzer is None
        or update.effective_user is None
        or not _may_use_ai(context, update.effective_user.id)
    ):
        await handle_non_text(update, context)
        return
    turn = await _begin(update, context, register_user=True)
    if turn is None:
        return
    if turn.session is not None:
        await _reprompt(
            turn, "Сначала завершите или отмените текущий ввод, затем отправляйте фото."
        )
        return
    database = turn.database
    if await _call(database.get_timezone, turn.user_id) is None:
        await _start_with_prompt(
            database,
            turn.user_id,
            turn.chat_id,
            SessionState.WAIT_TIMEZONE,
            turn.message,
            TIMEZONE_ONBOARDING_PROMPT,
            TIMEZONE_REQUIRED_MARKUP,
        )
        return
    message = turn.message
    if message.photo:
        attachment, media_type = message.photo[-1], "image/jpeg"
    else:
        attachment = message.document
        media_type = attachment.mime_type
    if media_type not in SUPPORTED_MEDIA_TYPES:
        await message.reply_text(
            "Поддерживаются JPEG, PNG, GIF и WebP.", reply_markup=MAIN_KEYBOARD
        )
        return
    if (attachment.file_size or 0) > MAX_IMAGE_BYTES:
        await message.reply_text(
            "Фото больше 5 МБ — отправьте его сжатым.", reply_markup=MAIN_KEYBOARD
        )
        return
    part = _PhotoPart(message, attachment, media_type)
    group = getattr(message, "media_group_id", None)
    albums = _photo_albums(context.application)
    album_key = (turn.chat_id, str(group))
    album = albums.get(album_key) if group is not None else None
    if album is not None:
        await _join_album(album, part)
        return
    if group is not None:
        # Register before the first await so the rest of the album joins it.
        album = _PendingAlbum([part], attachment.file_size or 0, asyncio.Event())
        albums[album_key] = album
    try:
        status = await message.reply_text("Распознаю фото…")
    except BaseException:
        if album is not None:
            albums.pop(album_key, None)
        raise
    # The Claude call takes up to minutes; run it off the single update lane.
    _start_photo_task(
        context.application,
        _propose_from_photo(
            _photo_store(context.application),
            analyzer,
            database,
            [part] if album is None else album.parts,
            status,
            turn.user_id,
            turn.chat_id,
            _sent_at(message),
            None if album is None else (albums, album_key, album),
        ),
        name=f"photo-{message.message_id}",
    )


PHOTO_FAILED_TEXT = (
    "Не удалось распознать фото. Попробуйте ещё раз или введите вручную."
)
# After a restart the bot no longer knows whether a proposal came from a photo.
PHOTO_EXPIRED_TEXT = "Предложение устарело — отправьте фото или описание ещё раз."
PHOTO_RESTART_TEXT = (
    "Бот перезапускается, фото не успело распознаться — отправьте его ещё раз."
)
TEXT_FAILED_TEXT = (
    "Не удалось разобрать описание. Попробуйте ещё раз или введите вручную."
)
TEXT_RESTART_TEXT = (
    "Бот перезапускается, описание не успело обработаться — отправьте его ещё раз."
)
# A description longer than this is far more likely an accidental paste than
# a meal, and is not sent to Claude.
MAX_DESCRIPTION_CHARS = 500
TEXT_TOO_LONG_TEXT = (
    f"Слишком длинное описание — опишите еду короче, до {MAX_DESCRIPTION_CHARS} "
    "символов."
)
# «ок», «+», «?» or a stray character is not worth a request.
MIN_DESCRIPTION_LETTERS = 3
TEXT_REPLY_IGNORED_TEXT = (
    "Открытого предложения для этого ответа нет. Чтобы записать еду, опишите её "
    "отдельным сообщением, не ответом."
)
PHOTO_CORRECTION_FAILED_TEXT = (
    "Не удалось учесть исправление — попробуйте ещё раз. Предложение не изменилось."
)
PHOTO_REMOVE_EXPIRED_TEXT = (
    "Убрать отсюда можно в течение 15 минут. Откройте запись кнопкой слева — "
    "там её можно удалить."
)
PHOTO_SAVE_FAILED_TEXT = (
    "Не удалось записать, в дневник ничего не попало. Нажмите «Записать» ещё раз."
)
PHOTO_BUSY_TEXT = "Пересчитываю с учётом исправления — подождите."
PHOTO_ALBUM_FULL_TEXT = (
    "Это фото не поместилось в общий запрос альбома — отправьте его отдельно."
)
# How long a restart waits for interrupted analyses to tell the owner.
PHOTO_SHUTDOWN_GRACE_SECONDS = 10.0
# Telegram delivers an album as separate messages sharing a media_group_id,
# with no marker for the last one. A client sends them in one burst, so the
# album counts as complete once no new photo arrived for ALBUM_QUIET_SECONDS;
# the analysis starts after ALBUM_MAX_WAIT_SECONDS at the latest. A photo
# outside an album is analyzed at once.
ALBUM_QUIET_SECONDS = 1.5
ALBUM_MAX_WAIT_SECONDS = 6.0
# Text sent by reply-keyboard buttons is never a correction, even when the
# owner taps a button while replying to a proposal.
_REPLY_KEYBOARD_LABELS = frozenset(
    button.text
    for markup in (
        MAIN_KEYBOARD,
        STATS_KEYBOARD,
        SETTINGS_KEYBOARD,
        CANCEL_KEYBOARD,
        SKIP_KEYBOARD,
        FAVORITE_DECISION_KEYBOARD,
        GOAL_KEYBOARD,
        REPEAT_KEYBOARD,
        MANUAL_ENTRY_KEYBOARD,
        SERVINGS_KEYBOARD,
        FAVORITE_SERVINGS_MANUAL_KEYBOARD,
        TIMEZONE_CHANGE_KEYBOARD,
        REMINDER_TIME_KEYBOARD,
    )
    for row in markup.keyboard
    for button in row
).union(BUTTON_LABELS)
# Menu words in any letter case (with the older labels handle_text still
# accepts) are never a meal description, so a slip such as «diary» gets the
# usual hint instead of a request to Claude.
_MENU_WORDS = frozenset(
    label.casefold()
    for label in (
        *_REPLY_KEYBOARD_LABELS,
        "Per Serving",
        "Food Today",
        "Statistics",
        "My Favorites",
        "Search favorites",
        "Update Timezone",
    )
)


@dataclass(frozen=True)
class _Wording:
    """What the background steps say, for a photo or for a text description."""

    failed: str
    restart: str
    nothing: str
    already_saved: str


_PHOTO_WORDING = _Wording(
    failed=PHOTO_FAILED_TEXT,
    restart=PHOTO_RESTART_TEXT,
    nothing="На фото не нашлось, что записать.",
    already_saved="Это фото уже записано.",
)
_TEXT_WORDING = _Wording(
    failed=TEXT_FAILED_TEXT,
    restart=TEXT_RESTART_TEXT,
    nothing="В сообщении не нашлось еды — ничего не записано.",
    already_saved="Это уже записано.",
)


def _wording(proposal: PhotoProposal) -> _Wording:
    return _TEXT_WORDING if proposal.from_text else _PHOTO_WORDING


def _photo_store(application: Any) -> PhotoProposalStore:
    return application.bot_data.setdefault("photo_proposals", PhotoProposalStore())


def _sent_at(message: Any) -> int:
    """When the owner sent a message, which may be well before it is handled."""
    sent = getattr(message, "date", None)
    return Database.now_epoch() if sent is None else int(sent.timestamp())


def _local_time(epoch: int, timezone_name: Optional[str]) -> Optional[datetime]:
    return None if timezone_name is None else local_datetime(epoch, timezone_name)


def _logged_at(
    analysis: PhotoAnalysis, local_now: Optional[datetime], fallback: int
) -> int:
    """The time to log: the one his words name, else ``fallback``."""
    if analysis.eaten_at is None or local_now is None:
        return fallback
    local = datetime.fromisoformat(analysis.eaten_at)
    return int(local.replace(tzinfo=local_now.tzinfo).timestamp())


@dataclass
class _PhotoPart:
    message: Any
    attachment: Any
    media_type: str


@dataclass
class _PendingAlbum:
    """Photos of one album, collected while more of them may still arrive."""

    parts: list[_PhotoPart]
    total_bytes: int
    arrived: asyncio.Event


_AlbumSlot = tuple[dict[tuple[int, str], _PendingAlbum], tuple[int, str], _PendingAlbum]


def _photo_albums(application: Any) -> dict[tuple[int, str], _PendingAlbum]:
    return application.bot_data.setdefault("photo_albums", {})


async def _join_album(album: _PendingAlbum, part: _PhotoPart) -> None:
    size = part.attachment.file_size or 0
    if (
        len(album.parts) >= MAX_IMAGES_PER_REQUEST
        or album.total_bytes + size > MAX_REQUEST_IMAGE_BYTES
    ):
        await part.message.reply_text(PHOTO_ALBUM_FULL_TEXT, reply_markup=MAIN_KEYBOARD)
        return
    album.parts.append(part)
    album.total_bytes += size
    album.arrived.set()


async def _collect_album(slot: _AlbumSlot) -> None:
    """Wait until the album stops growing, then close it to newcomers."""
    albums, key, album = slot
    loop = asyncio.get_running_loop()
    deadline = loop.time() + ALBUM_MAX_WAIT_SECONDS
    try:
        while (remaining := deadline - loop.time()) > 0:
            album.arrived.clear()
            try:
                await asyncio.wait_for(
                    album.arrived.wait(), min(ALBUM_QUIET_SECONDS, remaining)
                )
            except asyncio.TimeoutError:
                break
    finally:
        # A photo of this album arriving later starts its own analysis.
        if albums.get(key) is album:
            del albums[key]


async def _owner_foods(database: Database, user_id: int) -> tuple[OwnerFood, ...]:
    """The owner's favorites and recent foods; a failure only loses the hint."""
    try:
        favorites = await _call(
            database.page_favorites, user_id, 0, MAX_OWNER_FAVORITES
        )
        recent = await _call(database.recent_entry_templates, user_id, MAX_OWNER_RECENT)
    except Exception:
        logger.warning("Owner foods could not be loaded", exc_info=True)
        return ()
    return owner_foods_from(favorites.items, recent)


def _album_caption(parts: list[_PhotoPart]) -> Optional[str]:
    """The caption, which Telegram attaches to any one photo of an album."""
    captions = [
        caption.strip()
        for part in parts
        if isinstance(caption := getattr(part.message, "caption", None), str)
        and caption.strip()
    ]
    return "\n".join(captions) or None


async def _download_images(parts: list[_PhotoPart]) -> tuple[PhotoImage, ...]:
    images: list[PhotoImage] = []
    total = 0
    for part in parts:
        telegram_file = await part.attachment.get_file()
        data = bytes(await telegram_file.download_as_bytearray())
        if images and total + len(data) > MAX_REQUEST_IMAGE_BYTES:
            logger.warning("Album photo skipped: the request would be too large")
            continue
        total += len(data)
        images.append(PhotoImage(data, part.media_type))
    return tuple(images)


def _start_photo_task(application: Any, coroutine: Any, name: str) -> asyncio.Task:
    """Run a photo analysis in the background and keep a reference to it.

    Not Application.create_task: Application.stop() awaits those, so a restart
    would wait for the whole Claude call and then post a proposal whose buttons
    die with the process. These tasks are cancelled by _stop_photo_tasks.
    """
    tasks: set[asyncio.Task] = application.bot_data.setdefault("photo_tasks", set())
    task = asyncio.create_task(coroutine, name=name)
    tasks.add(task)
    task.add_done_callback(lambda done: _photo_task_done(tasks, done))
    return task


def _photo_task_done(tasks: set[asyncio.Task], task: asyncio.Task) -> None:
    tasks.discard(task)
    # The tasks report their own failures; this is the last line of defence.
    if not task.cancelled() and task.exception() is not None:
        logger.error(
            "Photo task %s crashed", task.get_name(), exc_info=task.exception()
        )


async def _stop_photo_tasks(application: Application) -> None:
    """post_stop hook: interrupt running analyses so they tell the owner."""
    tasks = list(application.bot_data.get("photo_tasks", ()))
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.wait(tasks, timeout=PHOTO_SHUTDOWN_GRACE_SECONDS)


async def _photo_post(
    status: Any, anchor: Any, text: str, reply_markup: Any = None
) -> Any:
    """Post a background result and remove the «working on it» status message.

    A new message (quoting the photo or correction it answers) notifies the
    owner, unlike an edit, and keeps several photos in flight apart.
    """
    sent = await anchor.reply_text(
        text,
        reply_markup=reply_markup,
        do_quote=True,
        allow_sending_without_reply=True,
    )
    try:
        await status.delete()
    except TelegramError:
        logger.warning("Photo status message could not be deleted", exc_info=True)
    return sent


async def _photo_report(status: Any, anchor: Any, text: str) -> None:
    """Tell the owner about a failed background step; never raises."""
    try:
        await _photo_post(status, anchor, text, MAIN_KEYBOARD)
    except Exception:
        logger.exception("Photo failure could not be reported")


async def _show_proposal(
    store: PhotoProposalStore,
    proposal: PhotoProposal,
    status: Any,
    anchor: Any,
    prefix: str = "",
) -> None:
    # Store first: the owner may tap the buttons as soon as they appear.
    store.add(proposal)
    shown = await _photo_post(
        status,
        anchor,
        proposal_text(
            proposal.analysis, prefix, proposal.meal_time(Database.now_epoch())
        ),
        proposal_keyboard(proposal.key),
    )
    proposal.show_in(shown)


# (images, caption or description, the owner's message IDs it answers)
_ProposalInputs = tuple[tuple[PhotoImage, ...], Optional[str], frozenset[int]]


async def _propose_from_photo(
    store: PhotoProposalStore,
    analyzer: PhotoAnalyzer,
    database: Database,
    parts: list[_PhotoPart],
    status: Any,
    user_id: int,
    chat_id: int,
    event_epoch: int,
    album: Optional[_AlbumSlot] = None,
) -> None:
    """Background task: analyze a photo or an album and show the result.

    For an album, ``parts`` keeps growing until _collect_album returns.
    """

    async def inputs() -> _ProposalInputs:
        if album is not None:
            await _collect_album(album)
        ordered = sorted(parts, key=lambda part: part.message.message_id)
        return (
            await _download_images(ordered),
            _album_caption(ordered),
            frozenset(part.message.message_id for part in ordered),
        )

    await _propose(
        store,
        analyzer,
        database,
        parts[0].message,
        status,
        user_id,
        chat_id,
        event_epoch,
        inputs,
    )


async def _propose_from_text(
    store: PhotoProposalStore,
    analyzer: PhotoAnalyzer,
    database: Database,
    message: Any,
    text: str,
    status: Any,
    user_id: int,
    chat_id: int,
    event_epoch: int,
) -> None:
    """Background task: analyze the owner's description of a meal."""

    async def inputs() -> _ProposalInputs:
        return (), text, frozenset({message.message_id})

    await _propose(
        store,
        analyzer,
        database,
        message,
        status,
        user_id,
        chat_id,
        event_epoch,
        inputs,
        from_text=True,
    )


async def _propose(
    store: PhotoProposalStore,
    analyzer: PhotoAnalyzer,
    database: Database,
    message: Any,
    status: Any,
    user_id: int,
    chat_id: int,
    event_epoch: int,
    inputs: Callable[[], Awaitable[_ProposalInputs]],
    from_text: bool = False,
) -> None:
    """Gather the inputs, analyze them and show one proposal, or say why not."""
    wording = _TEXT_WORDING if from_text else _PHOTO_WORDING
    try:
        try:
            images, caption, message_ids = await inputs()
            owner_foods = await _owner_foods(database, user_id)
            timezone_name = await _call(database.get_timezone, user_id)
            local_now = _local_time(event_epoch, timezone_name)
            analysis = await analyzer.analyze(
                images, caption, owner_foods=owner_foods, local_now=local_now
            )
        except (TelegramError, PhotoUnavailable):
            logger.warning("Food analysis failed user_id=%s", user_id, exc_info=True)
            await _photo_report(status, message, wording.failed)
            return
        if not analysis.foods and analysis.weight_kg is None:
            await _photo_post(
                status, message, analysis.comment or wording.nothing, MAIN_KEYBOARD
            )
            return
        proposal = PhotoProposal(
            key=min(message_ids),
            user_id=user_id,
            chat_id=chat_id,
            images=images,
            caption=caption,
            eaten_at_utc=_logged_at(analysis, local_now, event_epoch),
            analysis=analysis,
            owner_foods=owner_foods,
            photo_ids=message_ids,
            from_text=from_text,
            sent_at_utc=event_epoch,
            timezone_name=timezone_name,
        )
        await _show_proposal(store, proposal, status, message)
    except asyncio.CancelledError:
        await _photo_report(status, message, wording.restart)
        raise
    except Exception:
        logger.exception("Food proposal failed user_id=%s", user_id)
        await _photo_report(status, message, wording.failed)


async def _propose_from_words(
    turn: Turn, context: ContextTypes.DEFAULT_TYPE, text: str
) -> bool:
    """Admin-only: propose diary entries for a meal described in a message.

    handle_text calls this last, for text that no menu button, input session,
    proposal reply or quick-add claimed; returns True when the text was handled.
    """
    analyzer: Optional[PhotoAnalyzer] = context.application.bot_data.get(
        "photo_analyzer"
    )
    if (
        analyzer is None
        or not _may_use_ai(context, turn.user_id)
        or text.casefold() in _MENU_WORDS
        or sum(char.isalpha() for char in text) < MIN_DESCRIPTION_LETTERS
    ):
        return False
    message = turn.message
    if getattr(message, "reply_to_message", None) is not None:
        # Replies are corrections; one that found no open proposal (expired,
        # or answering a receipt) would log a fragment as a meal of its own.
        await message.reply_text(TEXT_REPLY_IGNORED_TEXT, reply_markup=MAIN_KEYBOARD)
        return True
    if len(text) > MAX_DESCRIPTION_CHARS:
        await message.reply_text(TEXT_TOO_LONG_TEXT, reply_markup=MAIN_KEYBOARD)
        return True
    status = await message.reply_text("Считаю калории…")
    _start_photo_task(
        context.application,
        _propose_from_text(
            _photo_store(context.application),
            analyzer,
            turn.database,
            message,
            text,
            status,
            turn.user_id,
            turn.chat_id,
            _sent_at(message),
        ),
        name=f"text-{message.message_id}",
    )
    return True


async def _revise_photo_proposal(
    store: PhotoProposalStore,
    analyzer: PhotoAnalyzer,
    proposal: PhotoProposal,
    status: Any,
    anchor: Any,
) -> None:
    """Background task: re-run the analysis with the owner's corrections."""
    try:
        # «Вчера» in a reply is counted from the reply, not from the photo.
        local_now = _local_time(_sent_at(anchor), proposal.timezone_name)
        try:
            analysis = await analyzer.analyze(
                proposal.images,
                proposal.caption,
                owner_foods=proposal.owner_foods,
                previous=proposal.analysis,
                corrections=tuple(proposal.corrections),
                local_now=local_now,
            )
        except Exception:
            logger.warning(
                "Photo correction failed user_id=%s", proposal.user_id, exc_info=True
            )
            proposal.corrections.pop()
            analysis = None
        proposal.busy = False
        if not store.is_current(proposal):
            await _photo_post(status, anchor, PHOTO_EXPIRED_TEXT, MAIN_KEYBOARD)
        elif analysis is None:
            await _show_proposal(
                store, proposal, status, anchor, PHOTO_CORRECTION_FAILED_TEXT
            )
        elif not analysis.foods and analysis.weight_kg is None:
            proposal.close(CANCELLED)
            await _photo_post(
                status,
                anchor,
                (analysis.comment or "После исправления записывать нечего.")
                + "\n\nНичего не записано.",
                MAIN_KEYBOARD,
            )
        else:
            proposal.analysis = analysis
            proposal.eaten_at_utc = _logged_at(
                analysis, local_now, proposal.eaten_at_utc
            )
            await _show_proposal(store, proposal, status, anchor)
    except asyncio.CancelledError:
        await _photo_report(status, anchor, _wording(proposal).restart)
        raise
    except Exception:
        proposal.busy = False
        logger.exception("Photo correction failed user_id=%s", proposal.user_id)
        await _photo_report(status, anchor, _wording(proposal).failed)


async def _handle_photo_correction(
    turn: Turn, context: ContextTypes.DEFAULT_TYPE, text: str
) -> bool:
    """Treat the owner's text reply to a proposal as a correction.

    Only an explicit reply to a proposal counts, so quick-add, menu buttons and
    active input sessions keep working; returns True when the text was handled.
    """
    reply_to = getattr(turn.message, "reply_to_message", None)
    if (
        reply_to is None
        or not _may_use_ai(context, turn.user_id)
        or context.application.bot_data.get("photo_analyzer") is None
        or not text
        or text in _REPLY_KEYBOARD_LABELS
    ):
        return False
    store = _photo_store(context.application)
    proposal = store.find_by_message(turn.user_id, turn.chat_id, reply_to.message_id)
    if proposal is None:
        if not has_proposal_buttons(reply_to):
            return False
        await turn.message.reply_text(PHOTO_EXPIRED_TEXT, reply_markup=MAIN_KEYBOARD)
        return True
    if proposal.state != OPEN:
        await turn.message.reply_text(
            _wording(proposal).already_saved
            if proposal.state == SAVED
            else "Это предложение уже отменено.",
            reply_markup=MAIN_KEYBOARD,
        )
        return True
    if proposal.busy:
        await turn.message.reply_text(PHOTO_BUSY_TEXT)
        return True
    proposal.busy = True
    try:
        status = await turn.message.reply_text("Пересчитываю с учётом исправления…")
    except BaseException:
        proposal.busy = False
        raise
    proposal.corrections.append(text)
    previous = proposal.message
    if previous is not None:
        # Take the buttons off the old version so it cannot be saved by mistake.
        try:
            await previous.edit_text("Исправление принято — новое предложение ниже.")
        except TelegramError:
            logger.warning("Old photo proposal could not be edited", exc_info=True)
    _start_photo_task(
        context.application,
        _revise_photo_proposal(
            store,
            context.application.bot_data["photo_analyzer"],
            proposal,
            status,
            turn.message,
        ),
        name=f"photo-{proposal.key}-correction",
    )
    return True


async def handle_photo_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Save («Записать») or discard («Отмена») a proposal, or remove a saved item."""
    query = update.callback_query
    if query is None or not await _require_private(update):
        return
    action = parse_callback(query.data or "")
    if query.message is None or not query.message.is_accessible:
        await _answer(query)
        return
    user_id, chat_id = _identity(update)
    if action is not None and action.kind in {"photo_drop", "photo_unweigh"}:
        await _remove_saved_item(query, _db(context), user_id, action)
        return
    proposal = (
        _photo_store(context.application).get(action.record_id, user_id, chat_id)
        if action is not None
        and action.kind in {"photo_save", "photo_cancel"}
        and action.record_id is not None
        else None
    )
    if proposal is None:
        await _answer(query)
        await _edit(query, PHOTO_EXPIRED_TEXT)
        return
    if proposal.state != OPEN:
        await _answer(
            query,
            "Уже записано." if proposal.state == SAVED else "Предложение уже отменено.",
        )
        return
    if proposal.busy:
        await _answer(query, PHOTO_BUSY_TEXT)
        return
    if action.kind == "photo_cancel":
        proposal.close(CANCELLED)
        await _answer(query)
        await _edit(query, "Отменено — ничего не записано.")
        return
    missing = proposal.analysis.missing_weight
    if missing:
        # Saving the rest would quietly leave out a food the owner ate.
        await _answer(query, missing_weight_alert(missing), show_alert=True)
        return
    # Mark it saved before the first await so a double tap cannot log twice, but
    # keep the photos: if saving fails, it is open for corrections again.
    proposal.state = SAVED
    database = _db(context)
    analysis = proposal.analysis
    try:
        entries, weight = await _call(
            database.log_meal,
            user_id,
            proposal.eaten_at_utc,
            [(food.name, food_totals(food)) for food in analysis.foods],
            analysis.weight_kg,
        )
    except Exception:
        proposal.state = OPEN
        logger.exception("Food proposal could not be saved user_id=%s", user_id)
        await _answer(query, PHOTO_SAVE_FAILED_TEXT, show_alert=True)
        return
    proposal.close(SAVED)
    await _answer(query)
    await _show_saved(
        query, database, user_id, list(entries), weight, database.now_epoch()
    )


async def _show_saved(
    query: Any,
    database: Database,
    user_id: int,
    entries: list[FoodEntry],
    weight: Optional[WeightRecord],
    issued_at: int,
) -> None:
    """Show what a confirmed proposal put in the diary, with the day's progress."""
    progress = await _saved_progress(database, user_id, entries)
    if weight is not None:
        progress.append(await _weight_summary(database, user_id) or "")
    await _edit(
        query,
        saved_text(entries, weight, "\n".join(line for line in progress if line)),
        reply_markup=saved_keyboard(entries, weight, issued_at),
    )


async def _saved_progress(
    database: Database, user_id: int, entries: list[FoodEntry]
) -> list[str]:
    """Progress of each day the entries are on: usually one, not always today."""
    timezone_name = await _call(database.get_timezone, user_id)
    if timezone_name is None:
        return []
    by_day = {local_date(e.eaten_at_utc, timezone_name): e for e in entries}
    return [
        await _entry_day_progress(database, user_id, by_day[day])
        for day in sorted(by_day)
    ]


async def _remove_saved_item(
    query: Any, database: Database, user_id: int, action: CallbackAction
) -> None:
    """«Убрать» in a saved summary: delete one item, keep the rest in view."""
    assert action.record_id is not None
    if action.kind == "photo_drop":
        if confirmation_expired(action, database.now_epoch()):
            # Same window as Undo on a receipt; later the entry is deleted
            # from its own card, where the deletion is confirmed.
            await _answer(query, PHOTO_REMOVE_EXPIRED_TEXT, show_alert=True)
            return
        delete = database.delete_entry
    else:
        delete = database.delete_weight
    try:
        await _call(delete, user_id, action.record_id)
    except NotFound:
        # A repeated tap, or it was deleted elsewhere: it is gone either way.
        pass
    await _answer(query)
    entry_ids, weight_id, issued_at = saved_items(query.message)
    entries = [
        entry
        for entry_id in entry_ids
        if (entry := await _call(database.get_entry, user_id, entry_id)) is not None
    ]
    weight = (
        await _call(database.get_weight, user_id, weight_id)
        if weight_id is not None
        else None
    )
    if not entries and weight is None:
        await _edit(query, "Всё убрано — в дневнике от этой записи ничего не осталось.")
        return
    await _show_saved(
        query, database, user_id, entries, weight, issued_at or database.now_epoch()
    )


async def handle_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = None
    chat_id = None
    update_id = None
    if isinstance(update, Update):
        update_id = update.update_id
        user_id = update.effective_user.id if update.effective_user else None
        chat_id = update.effective_chat.id if update.effective_chat else None
    error = context.error
    exc_info = None
    if error is not None:
        exc_info = (type(error), error, error.__traceback__)
    logger.error(
        "Unhandled update error update_id=%s user_id=%s chat_id=%s",
        update_id,
        user_id,
        chat_id,
        exc_info=exc_info,
    )
    if (
        isinstance(update, Update)
        and update.effective_message is not None
        and update.effective_message.is_accessible
    ):
        try:
            await update.effective_message.reply_text(
                "Не удалось ответить. Отправьте /start — покажу текущий шаг или меню, "
                "затем продолжайте."
            )
        except TelegramError:
            logger.warning(
                "Failed to send error response update_id=%s user_id=%s chat_id=%s",
                update_id,
                user_id,
                chat_id,
            )


def _health_sample_text(sample: dict | None) -> str:
    if sample is None:
        return "удалено / значение не указано"
    labels = {
        "calories": "Калории",
        "protein": "Белки",
        "fat": "Жиры",
        "carbs": "Углеводы",
        "weight": "Вес",
    }
    return f"{labels[sample['type']]}: {sample['value']:g} {sample['unit']}, {sample['date']}"


def _health_window_text(zone: str | None, status: dict) -> str:
    if zone is None or status.get("start_utc") is None:
        return ""
    first = local_date(status["start_utc"], zone)
    if status.get("end_utc") is None:
        return f"Период переноса: с {first} и далее."
    # end_utc is the local midnight after the last exported day.
    last = local_date(status["end_utc"] - 1, zone)
    return (
        f"Период переноса: с {first} по {last} включительно. "
        "Записи вне этого периода не переносятся."
    )


def _health_keyboard(url: str | None, connected: bool) -> InlineKeyboardMarkup:
    rows = []
    if url:
        # A key is shown once, so the panel always offers the way to a new one.
        rows.append(
            [
                InlineKeyboardButton(
                    "Заменить ключ" if connected else "Подключить Apple Health",
                    callback_data="health:rotate" if connected else "health:connect",
                )
            ]
        )
        rows.append(
            [
                InlineKeyboardButton(
                    "Пошаговая инструкция для iPhone",
                    url=urljoin(url, "/static/apple-health.html"),
                )
            ]
        )
    rows.append(
        [InlineKeyboardButton("Проверить подключение", callback_data="health:status")]
    )
    return InlineKeyboardMarkup(rows)


async def health_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _health_action(update, context, context.args or [])


async def health_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _require_private(update):
        return
    query = update.callback_query
    if query is None:
        return
    await _answer(query)
    if query.message is None or not query.message.is_accessible:
        return
    args = []
    if query.data in {"health:connect", "health:rotate"}:
        user_id, _ = _identity(update)
        status = await _call(HealthStore(_db(context).path).status, user_id)
        if not status["connected"]:
            args = ["connect"]
        elif query.data == "health:rotate":
            # An old button or a double tap must not invalidate an installed
            # key, so replacing a working one is confirmed on its own screen.
            await query.message.reply_text(
                "Новый ключ заменит текущий: команда на iPhone перестанет "
                "переносить данные, пока вы не вставите в неё новый ключ. "
                "Прогресс переноса и период сохранятся.",
                reply_markup=InlineKeyboardMarkup(
                    [
                        [
                            InlineKeyboardButton(
                                "Да, выдать новый ключ",
                                callback_data="health:rotate:yes",
                            )
                        ]
                    ]
                ),
            )
            return
    elif query.data == "health:rotate:yes":
        args = ["connect"]
    await _health_action(update, context, args)


async def _health_action(
    update: Update, context: ContextTypes.DEFAULT_TYPE, args: list[str]
) -> None:
    if not await _require_private(update) or update.effective_message is None:
        return
    user_id, _ = _identity(update)
    store = HealthStore(_db(context).path)
    url = context.application.bot_data.get("miniapp_url")
    guide = urljoin(url, "/static/apple-health.html") if url else None
    try:
        if args and args[0] == "connect" and len(args) <= 3:
            if not url:
                await update.effective_message.reply_text(
                    "Сначала настройте HTTPS-сервер Mini App и MINIAPP_URL по docs/miniapp.md."
                )
                return
            token = await _call(
                store.connect,
                user_id,
                args[1] if len(args) >= 2 else None,
                args[2] if len(args) == 3 else None,
            )
            zone = await _call(store.get_timezone, user_id)
            window = _health_window_text(zone, await _call(store.status, user_id))
            # Monospace makes the key one tap to copy in Telegram clients. Every
            # interpolated value is escaped: a stray "<" would make Telegram
            # reject the message, and the key it carries is shown only once.
            address = html.escape(urljoin(url, "/health/v1/"))
            await update.effective_message.reply_text(
                "Apple Health подключён. Осталось один раз поставить команду "
                "на iPhone.\n\n"
                "1. Адрес сервера — нажмите на него, чтобы скопировать:\n"
                f"<code>{address}</code>\n\n"
                "2. Персональный ключ — нажмите на него, чтобы скопировать:\n"
                f"<code>{html.escape(token)}</code>\n\n"
                "3. Откройте инструкцию: команда ставится по ссылке, ключ "
                f"вставляется в неё один раз.\n{html.escape(guide)}\n\n"
                "Ключ показывается один раз. Потеряли — нажмите «Заменить ключ» "
                "или отправьте /health connect: прогресс переноса и период "
                "сохранятся, а старый ключ перестанет работать.\n"
                "Не пересылайте ключ и не делитесь готовой командой: ключ лежит "
                "внутри неё. Запускайте её только на одном iPhone.\n\n"
                f"{html.escape(window)}\n"
                "Заменить ключ: /health connect\n"
                "Перенести всё начиная с даты: /health connect ГГГГ-ММ-ДД\n"
                "Перенести только период: /health connect ОТ ДО\n"
                "Отключить доступ: /health disconnect",
                reply_markup=_health_keyboard(url, True),
                disable_web_page_preview=True,
                parse_mode=ParseMode.HTML,
            )
            return
        if args == ["disconnect"]:
            await _call(store.disconnect, user_id)
            text = "Доступ Apple Health отключён. История переноса сохранена; записи в «Здоровье» остаются."
        elif len(args) == 2 and args[0] in {"saved", "retry"}:
            await _call(store.recover, user_id, args[0], args[1])
            text = "Состояние переноса обновлено. Можно запустить команду на iPhone."
        elif len(args) == 3 and args[0] == "corrected":
            await _call(store.corrected, user_id, args[1], args[2])
            text = "Ручное исправление отмечено. Отправьте /health для проверки остальных записей."
        elif not args:
            status = await _call(store.status, user_id)
            text = (
                "Apple Health: "
                + ("подключено" if status["connected"] else "не подключено")
                + "\n\nБот умеет переносить калории, БЖУ и вес в приложение "
                "«Здоровье» на iPhone. Для этого один раз ставится готовая "
                "команда для приложения «Команды», а потом вы запускаете её, "
                "когда нужно перенести новые записи.\n\n"
                + (
                    "Инструкция по установке — кнопкой ниже.\n"
                    if url and status["connected"]
                    else "Что делать:\n1. Нажмите «Подключить Apple Health» — бот "
                    "выдаст адрес сервера и ключ.\n2. Откройте инструкцию кнопкой "
                    "ниже и поставьте команду по ссылке.\n"
                    if url
                    else "Подключение пока недоступно: администратору нужно настроить сервер экспорта.\n"
                )
                + "\nПодключить или заменить ключ: /health connect\n"
                "Перенести всё начиная с даты: /health connect ГГГГ-ММ-ДД\n"
                "Перенести только период: /health connect ОТ ДО\n"
                "Отключить: /health disconnect"
            )
            if "confirmed" in status:
                text += f"\n\nПодтверждено показателей: {status['confirmed']}. Новых: {status['remaining']}."
                zone = await _call(store.get_timezone, user_id)
                window = _health_window_text(zone, status)
                if window:
                    text += f"\n{window}"
            if status.get("status") == "review":
                receipt = status["receipt"]
                text += (
                    "\n\nПеренос остановлен на этом показателе (время в UTC):\n"
                    + _health_sample_text(status["sample"])
                    + "\nСначала остановите команду на iPhone. Затем откройте "
                    "«Здоровье» → нужный показатель → «Показать все данные» "
                    "и посмотрите, есть ли эта запись.\nЕсли запись есть, "
                    "отправьте:\n"
                    + f"/health saved {receipt}"
                    + "\nТолько если записи нет:\n"
                    + f"/health retry {receipt}"
                )
            for issue in status.get("issues", [])[:3]:
                text += (
                    "\n\nЗапись изменилась после переноса (время в UTC):\nБыло: "
                    + _health_sample_text(issue["previous"])
                    + "\nСтало: "
                    + _health_sample_text(issue["current"])
                    + "\nВручную исправьте или удалите старую запись в «Здоровье», "
                    "затем подтвердите:\n"
                    + f"/health corrected {issue['id']} {issue['revision']}"
                )
            if status.get("issue_count", 0) > 3:
                text += f"\nВсего изменений: {status['issue_count']}. После исправления отправьте /health снова."
            if guide:
                text += f"\n\nИнструкция: {guide}"
        else:
            text = "Неизвестная команда. Отправьте /health для инструкции."
    except (ValidationError, StateConflict) as exc:
        text = str(exc)
    status = await _call(store.status, user_id)
    await update.effective_message.reply_text(
        text,
        reply_markup=_health_keyboard(url, status["connected"]),
        disable_web_page_preview=True,
    )


async def _user_link(context: ContextTypes.DEFAULT_TYPE, user_id: int) -> str:
    """HTML link to a user's profile, named from Telegram when it is reachable."""
    try:
        chat = await context.bot.get_chat(user_id)
    except TelegramError:
        chat = None
    parts = (getattr(chat, "first_name", None), getattr(chat, "last_name", None))
    name = " ".join(part for part in parts if part) or str(user_id)
    username = getattr(chat, "username", None)
    href = f"https://t.me/{username}" if username else f"tg://user?id={user_id}"
    link = f'<a href="{html.escape(href)}">{html.escape(name)}</a>'
    return f"{link} (@{html.escape(username)})" if username else link


async def users_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Admin-only list of everyone who has used the bot; hidden from others."""
    if update.effective_user is None or not _is_admin(
        context, update.effective_user.id
    ):
        await unknown_command(update, context)
        return
    if not await _require_private(update) or update.effective_message is None:
        return
    users = await _call(_db(context).list_users)
    lines = [f"Пользователей: {len(users)}"]
    for number, (user_id, created_at, entry_count) in enumerate(users, 1):
        joined = datetime.fromtimestamp(created_at, timezone.utc).date().isoformat()
        link = await _user_link(context, user_id)
        lines.append(
            f"{number}. {link} · <code>{user_id}</code> · с {joined} · записей: {entry_count}"
        )
    # Telegram caps a message at 4096 characters, so long lists go in parts.
    chunks: list[str] = []
    for line in lines:
        if chunks and len(chunks[-1]) + len(line) + 1 <= 4096:
            chunks[-1] += "\n" + line
        else:
            chunks.append(line)
    for chunk in chunks:
        await update.effective_message.reply_text(
            chunk, parse_mode=ParseMode.HTML, disable_web_page_preview=True
        )


def _entries_text(count: int) -> str:
    return f"{count} {plural(count, 'запись', 'записи', 'записей')}"


async def _send_export(turn: Turn, timezone_name: str) -> None:
    """Send the user's whole history, food and weight, as CSV files."""
    database = turn.database
    entries = await _call(database.export_entries, turn.user_id)
    weights = await _call(database.all_weights, turn.user_id)
    if not entries and not weights:
        await turn.message.reply_text(
            "Экспортировать пока нечего.", reply_markup=SETTINGS_KEYBOARD
        )
        return
    stamp = local_date(database.now_epoch(), timezone_name).isoformat()
    if entries:
        await turn.message.reply_document(
            document=food_csv(entries, timezone_name),
            filename=f"food-all-{stamp}.csv",
            caption=(
                f"Дневник питания: {_entries_text(len(entries))}. Время — "
                f"{timezone_name}."
            ),
        )
    if weights:
        await turn.message.reply_document(
            document=weight_csv(weights, timezone_name),
            filename=f"weight-all-{stamp}.csv",
            caption=(
                f"Вес: {len(weights)} "
                f"{plural(len(weights), 'измерение', 'измерения', 'измерений')}."
            ),
        )


async def _send_period_export(
    database: Database, user_id: int, message: Any, action: CallbackAction
) -> None:
    """Send the food entries of the day, week or month a screen was showing."""
    timezone_name = await _call(database.get_timezone, user_id)
    if timezone_name is None:
        await message.reply_text(SET_TIMEZONE_FIRST)
        return
    if action.period == "day" and action.day is not None:
        bounds = day_bounds(action.day, timezone_name)
        label = action.day.isoformat()
    elif action.period == "month" and action.month is not None:
        year_text, month_text = action.month.split("-")
        bounds = month_bounds(int(year_text), int(month_text), timezone_name)
        label = action.month
    else:
        bounds = period_bounds(Period.WEEK, timezone_name)
        last_day = bounds.end_local_date - timedelta(days=1)
        label = f"{bounds.start_local_date.isoformat()}_{last_day.isoformat()}"
    entries = await _call(
        database.export_entries, user_id, bounds.start_utc, bounds.end_utc
    )
    if not entries:
        await message.reply_text("За этот период записей нет.")
        return
    await message.reply_document(
        document=food_csv(entries, timezone_name),
        filename=f"food-{label}.csv",
        caption=f"{_entries_text(len(entries))}. Время — {timezone_name}.",
    )


async def miniapp_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _require_private(update):
        return
    url = context.application.bot_data.get("miniapp_url")
    if not url:
        await update.effective_message.reply_text("Mini App пока не настроен.")
        return
    await update.effective_message.reply_text(
        "Ваш дневник питания",
        reply_markup=InlineKeyboardMarkup(
            [[InlineKeyboardButton("Открыть дневник", web_app=WebAppInfo(url=url))]]
        ),
    )


def _reminder_confirmation(settings: NotificationSettings, now_utc: int) -> str:
    if settings.reminder_minute is None:
        return REMINDER_TURNED_OFF
    when = minute_text(settings.reminder_minute)
    zone = settings.timezone or "UTC"
    today = local_date(now_utc, zone)
    starts = (
        "завтра"
        if settings.reminder_sent_day is not None
        and settings.reminder_sent_day >= today
        else "сегодня"
    )
    return (
        f"Вечернее напоминание включено: в {when} ({zone}), первый раз — {starts}. "
        "Придёт, только если за день нет записей."
    )


async def _show_reminder_settings(
    database: Database, user_id: int, message: Any, prefix: str = ""
) -> None:
    settings = await _call(database.get_notification_settings, user_id)
    text = reminder_settings_text(settings)
    await message.reply_text(
        f"{prefix}\n\n{text}" if prefix else text,
        reply_markup=InlineKeyboardMarkup(reminder_settings_rows(settings)),
    )


async def _handle_notify_action(
    query: Any, database: Database, user_id: int, chat_id: int, kind: str
) -> None:
    """Reminder settings panel: show it, or apply one of its buttons."""
    timezone_name = await _call(database.get_timezone, user_id)
    if timezone_name is None:
        await _edit(query, "Сначала укажите часовой пояс.")
        await _start_with_prompt(
            database,
            user_id,
            chat_id,
            SessionState.WAIT_TIMEZONE,
            query.message,
            TIMEZONE_ONBOARDING_PROMPT,
            TIMEZONE_REQUIRED_MARKUP,
        )
        return
    if kind == "menu_reminders":
        await _show_reminder_settings(database, user_id, query.message)
        return
    if kind == "notify_reminder_time":
        await _start_with_prompt(
            database,
            user_id,
            chat_id,
            SessionState.WAIT_REMINDER_TIME,
            query.message,
            REMINDER_TIME_PROMPT,
            REMINDER_TIME_KEYBOARD,
        )
        return
    now = database.now_epoch()
    note = ""
    if kind == "notify_reminder_off":
        settings = await _call(database.set_reminder, user_id, None, now)
        note = REMINDER_TURNED_OFF
    elif kind in {"notify_weekly_on", "notify_weekly_off"}:
        enabled = kind == "notify_weekly_on"
        settings = await _call(database.set_weekly_summary, user_id, enabled, now)
        note = "Итоги недели выключены."
        if enabled and settings.summary_sent_week is not None:
            first = settings.summary_sent_week + timedelta(days=14)
            note = (
                f"Итоги недели включены. Первые придут в {weekday_text(first)}, в "
                f"{minute_text(WEEKLY_SUMMARY_MINUTE)}."
            )
    else:
        await _edit(query, ACTION_EXPIRED)
        return
    await _edit(
        query,
        f"{note}\n\n{reminder_settings_text(settings)}",
        reply_markup=InlineKeyboardMarkup(reminder_settings_rows(settings)),
    )


def _commands(miniapp: bool) -> list[BotCommand]:
    """What Telegram lists in the bot's command menu."""
    commands = [
        BotCommand("start", "Меню и текущий шаг"),
        BotCommand("add", "Записать еду: /add овсянка 370 60"),
        BotCommand("weight", "Записать вес"),
    ]
    if miniapp:
        commands.append(BotCommand("app", "Открыть приложение с дневником"))
    return commands + [
        BotCommand("health", "Перенос в Apple Health"),
        BotCommand("updatetimezone", "Сменить часовой пояс"),
        BotCommand("cancel", "Отменить текущий ввод"),
    ]


async def _register_commands(application: Application) -> None:
    """Publish the command menu; without it the bot works all the same."""
    commands = _commands(bool(application.bot_data.get("miniapp_url")))
    try:
        await application.bot.set_my_commands(commands)
    except Exception:
        logger.warning("Bot commands could not be registered", exc_info=True)
    admin_id = application.bot_data.get("admin_user_id")
    if admin_id is None:
        return
    try:
        # Refused until the admin has opened a chat with the bot.
        await application.bot.set_my_commands(
            [*commands, BotCommand("users", "Список пользователей")],
            scope=BotCommandScopeChat(admin_id),
        )
    except Exception:
        logger.warning("Admin commands could not be registered", exc_info=True)


async def _start_background_work(application: Application) -> None:
    """post_init hook. Reminders first: they must not wait for Telegram."""
    await start_notifier(application)
    await _register_commands(application)


async def _stop_background_work(application: Application) -> None:
    """post_stop hook: the bot can still send, so interrupted work can say so."""
    try:
        await _stop_photo_tasks(application)
    finally:
        await stop_notifier(application)


def build_application(
    settings: Settings, database: Optional[Database] = None
) -> Application:
    store = database or Database(settings.database_path)
    store.initialize()
    application = (
        ApplicationBuilder()
        .token(settings.bot_token)
        .connect_timeout(10.0)
        .read_timeout(30.0)
        .write_timeout(30.0)
        .pool_timeout(10.0)
        .concurrent_updates(False)
        .post_init(_start_background_work)
        .post_stop(_stop_background_work)
        .build()
    )
    application.bot_data["database"] = store
    application.bot_data["miniapp_url"] = settings.miniapp_url
    application.bot_data["photo_analyzer"] = build_analyzer(
        settings.anthropic_api_key,
        settings.photo_model,
        settings.photo_effort,
        settings.anthropic_workspace_id,
    )
    application.bot_data["admin_user_id"] = settings.admin_user_id
    application.bot_data["ai_user_ids"] = settings.ai_user_ids
    if settings.anthropic_api_key and not settings.ai_user_ids:
        logger.warning(
            "ANTHROPIC_API_KEY is set, but neither AI_USER_IDS nor ADMIN_USER_ID "
            "is: food recognition is off for everyone"
        )
    new_messages = filters.UpdateType.MESSAGE
    application.add_handler(
        CommandHandler("health", health_command, filters=new_messages)
    )
    application.add_handler(
        CommandHandler("app", miniapp_command, filters=new_messages)
    )
    application.add_handler(
        CommandHandler("users", users_command, filters=new_messages)
    )
    application.add_handler(CommandHandler("start", start, filters=new_messages))
    application.add_handler(CommandHandler("cancel", cancel, filters=new_messages))
    application.add_handler(
        CommandHandler("updatetimezone", update_timezone, filters=new_messages)
    )
    application.add_handler(CommandHandler("add", add_command, filters=new_messages))
    application.add_handler(
        CommandHandler("weight", weight_command, filters=new_messages)
    )
    application.add_handler(
        CallbackQueryHandler(
            health_callback, pattern=r"^health:(connect|status|rotate|rotate:yes)$"
        )
    )
    application.add_handler(
        CallbackQueryHandler(handle_photo_callback, pattern=r"^photo:")
    )
    application.add_handler(CallbackQueryHandler(handle_callback))
    application.add_handler(
        MessageHandler(new_messages & filters.TEXT & ~filters.COMMAND, handle_text)
    )
    application.add_handler(
        MessageHandler(new_messages & filters.COMMAND, unknown_command)
    )
    application.add_handler(
        MessageHandler(
            new_messages & (filters.PHOTO | filters.Document.IMAGE), handle_photo
        )
    )
    application.add_handler(
        MessageHandler(new_messages & ~filters.TEXT, handle_non_text)
    )
    application.add_error_handler(handle_error)
    return application
