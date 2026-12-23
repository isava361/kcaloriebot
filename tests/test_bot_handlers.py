from __future__ import annotations

import tempfile
import unittest
from itertools import count
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

from telegram import BotCommandScopeChat
from telegram.constants import ChatType
from telegram.error import BadRequest, NetworkError

from telegram import InlineKeyboardMarkup

from kcaloriebot.bot import (
    CANCEL_KEYBOARD,
    MAIN_KEYBOARD,
    _MENU_WORDS,
    _REPLY_KEYBOARD_LABELS,
    _show_entries,
    _start_background_work,
    add_command,
    handle_callback,
    handle_text,
    miniapp_command,
    start,
    unknown_command,
    update_timezone,
    users_command,
    weight_command,
)
from kcaloriebot.database import Database
from kcaloriebot.domain import Goals, SessionState
from kcaloriebot.notifications import stop_notifier
from kcaloriebot.render import (
    LEGACY_LABELS,
    QUICK_ADD_USAGE,
    PER_SERVING_KEYBOARD,
    REMINDER_TIME_KEYBOARD,
    SETTINGS_KEYBOARD,
    day_text,
    month_title,
)


def keyboard_callbacks(markup: InlineKeyboardMarkup) -> list[str]:
    return [button.callback_data for row in markup.inline_keyboard for button in row]


class FakeMessage:
    _ids = count(1)

    def __init__(
        self,
        text: str | None = None,
        accessible: bool = True,
        date: datetime | None = None,
        message_id: int | None = None,
    ):
        self.text = text
        self.is_accessible = accessible
        self.date = date
        self.message_id = next(self._ids) if message_id is None else message_id
        self.replies: list[tuple[str, Any]] = []
        self.documents: list[tuple[str, bytes, str | None]] = []

    async def reply_text(
        self, text: str, reply_markup: Any = None, **kwargs: Any
    ) -> None:
        self.replies.append((text, reply_markup))

    async def reply_document(
        self, document: bytes, filename: str, caption: str | None = None
    ) -> None:
        self.documents.append((filename, document, caption))


class FailingMessage(FakeMessage):
    async def reply_text(self, text: str, reply_markup: Any = None) -> None:
        raise NetworkError("simulated send failure")


class FakeQuery:
    def __init__(self, data: str, message: FakeMessage):
        self.data = data
        self.message = message
        self.answers: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
        self.edits: list[tuple[str, Any]] = []

    async def answer(self, *args: Any, **kwargs: Any) -> None:
        self.answers.append((args, kwargs))

    async def edit_message_text(self, text: str, reply_markup: Any = None) -> None:
        self.edits.append((text, reply_markup))


class TelegramLikeQuery(FakeQuery):
    """Refuses what Telegram refuses: an identical edit, or a stale answer."""

    def __init__(self, data: str, message: FakeMessage, stale: bool = False):
        super().__init__(data, message)
        self.stale = stale

    async def answer(self, *args: Any, **kwargs: Any) -> None:
        if self.stale:
            raise BadRequest(
                "Bad Request: query is too old and response timeout expired "
                "or query id is invalid"
            )
        await super().answer(*args, **kwargs)

    async def edit_message_text(self, text: str, reply_markup: Any = None) -> None:
        if self.edits and self.edits[-1] == (text, reply_markup):
            raise BadRequest(
                "Bad Request: message is not modified: specified new message "
                "content and reply markup are exactly the same"
            )
        await super().edit_message_text(text, reply_markup)


def make_update(
    text: str | None = None,
    *,
    user_id: int = 1,
    chat_id: int = 10,
    query: FakeQuery | None = None,
    date: datetime | None = None,
    chat_type: str = ChatType.PRIVATE,
) -> SimpleNamespace:
    message = query.message if query is not None else FakeMessage(text, date=date)
    return SimpleNamespace(
        effective_user=SimpleNamespace(id=user_id),
        effective_chat=SimpleNamespace(id=chat_id, type=chat_type),
        effective_message=message,
        callback_query=query,
    )


class BotHandlerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.database = Database(Path(self.temporary_directory.name) / "bot.db")
        self.database.initialize()
        self.context = SimpleNamespace(
            application=SimpleNamespace(bot_data={"database": self.database})
        )

    def tearDown(self) -> None:
        self.temporary_directory.cleanup()

    async def test_miniapp_button_is_private_and_uses_configured_url(self) -> None:
        self.context.application.bot_data["miniapp_url"] = "https://example.com/"
        update = make_update("/app")
        await miniapp_command(update, self.context)
        markup = update.effective_message.replies[-1][1]
        self.assertEqual(
            markup.inline_keyboard[0][0].web_app.url, "https://example.com/"
        )
        group = make_update("/app", chat_type=ChatType.GROUP)
        await miniapp_command(group, self.context)
        self.assertIsNone(group.effective_message.replies[-1][1])

    async def test_export_sends_own_diary_as_csv_in_local_time(self) -> None:
        self.database.ensure_user(1)
        self.database.set_timezone(1, "Europe/Moscow")
        empty = make_update("Экспорт данных")
        await handle_text(empty, self.context)
        self.assertIn(
            "Экспортировать пока нечего", empty.effective_message.replies[-1][0]
        )
        self.assertEqual(empty.effective_message.documents, [])

        # 2026-01-01 22:30 UTC is already 2 January in Moscow.
        late = int(datetime(2026, 1, 1, 22, 30, tzinfo=timezone.utc).timestamp())
        self.database.add_entry(1, late, "Борщ, домашний", 50, 300, 2, 1.5, None)
        self.database.add_weight(1, late, 80.25)
        self.database.ensure_user(2)
        self.database.add_entry(2, late, "someone else", 100, 100)

        update = make_update("Экспорт данных")
        await handle_text(update, self.context)
        food, weight = update.effective_message.documents
        self.assertRegex(food[0], r"^food-all-\d{4}-\d\d-\d\d\.csv$")
        self.assertEqual(
            food[1].decode("utf-8-sig").splitlines(),
            [
                "date,time,name,grams,servings,calories,protein,fat,carbs",
                '2026-01-02,01:30,"Борщ, домашний",300,,150,6,4.5,',
            ],
        )
        self.assertTrue(food[1].startswith(b"\xef\xbb\xbf"))
        self.assertEqual(
            weight[1].decode("utf-8-sig").splitlines(),
            ["date,time,weight_kg", "2026-01-02,01:30,80.25"],
        )

    async def test_diary_and_stats_screens_export_the_shown_period(self) -> None:
        self.database.ensure_user(1)
        self.database.set_timezone(1, "Europe/Moscow")
        now = self.database.now_epoch()
        self.database.add_entry(1, now, "today", 100, 100)
        self.database.add_entry(1, now - 3 * 86400, "three days ago", 100, 100)
        self.database.add_entry(1, now - 200 * 86400, "long ago", 100, 100)

        async def names(callback: str) -> list[str]:
            message = FakeMessage()
            await handle_callback(
                make_update(query=FakeQuery(callback, message)), self.context
            )
            (document,) = message.documents
            lines = document[1].decode("utf-8-sig").splitlines()[1:]
            return [line.split(",")[2] for line in lines]

        diary = make_update("Дневник")
        await handle_text(diary, self.context)
        (day_export,) = [
            data
            for data in keyboard_callbacks(diary.effective_message.replies[-1][1])
            if data.startswith("export:")
        ]
        self.assertRegex(day_export, r"^export:day:\d{4}-\d\d-\d\d$")
        self.assertEqual(await names(day_export), ["today"])

        week = make_update("За неделю")
        await handle_text(week, self.context)
        self.assertIn(
            "export:week", keyboard_callbacks(week.effective_message.replies[-1][1])
        )
        self.assertEqual(await names("export:week"), ["three days ago", "today"])

        month = make_update("За месяц")
        await handle_text(month, self.context)
        (month_export,) = [
            data
            for data in keyboard_callbacks(month.effective_message.replies[-1][1])
            if data.startswith("export:")
        ]
        self.assertRegex(month_export, r"^export:month:\d{4}-\d\d$")
        self.assertIn("today", await names(month_export))
        self.assertNotIn("long ago", await names(month_export))

        empty = FakeMessage()
        await handle_callback(
            make_update(query=FakeQuery("export:day:2021-01-01", empty)), self.context
        )
        self.assertEqual(empty.documents, [])
        self.assertIn("записей нет", empty.replies[-1][0])

    async def test_users_command_lists_users_only_for_admin(self) -> None:
        async def get_chat(user_id: int) -> SimpleNamespace:
            if user_id == 42:
                raise NetworkError("unreachable")
            return SimpleNamespace(first_name="Ann", last_name=None, username="ann")

        self.context.bot = SimpleNamespace(get_chat=get_chat)
        self.database.ensure_user(7, now_utc=100)
        self.database.ensure_user(42, now_utc=200)
        self.database.add_entry(7, 150, "oatmeal", 370, 60)

        stranger = make_update("/users", user_id=7)
        await users_command(stranger, self.context)
        self.assertIn("Неизвестная команда", stranger.effective_message.replies[-1][0])

        self.context.application.bot_data["admin_user_id"] = 100200300
        admin = make_update("/users", user_id=100200300)
        await users_command(admin, self.context)
        text = admin.effective_message.replies[-1][0]
        self.assertIn("Пользователей: 2", text)
        self.assertIn('<a href="https://t.me/ann">Ann</a> (@ann)', text)
        self.assertIn("записей: 1", text)
        self.assertIn('<a href="tg://user?id=42">42</a>', text)

    async def test_first_menu_text_starts_timezone_onboarding_without_consuming_text(
        self,
    ) -> None:
        update = make_update("Добавить еду")

        await handle_text(update, self.context)

        session = self.database.get_session(1, 10)
        self.assertEqual(SessionState.WAIT_TIMEZONE, session.state)
        self.assertIsNone(self.database.get_timezone(1))
        self.assertEqual(1, len(update.effective_message.replies))
        self.assertIn("часовой пояс", update.effective_message.replies[0][0])

    async def test_timezone_reply_completes_onboarding_atomically(self) -> None:
        first = make_update("Добавить еду")
        await handle_text(first, self.context)
        timezone_reply = make_update("Europe/Moscow")

        await handle_text(timezone_reply, self.context)

        self.assertEqual("Europe/Moscow", self.database.get_timezone(1))
        self.assertIsNone(self.database.get_session(1, 10))
        self.assertIs(MAIN_KEYBOARD, timezone_reply.effective_message.replies[-1][1])

    async def test_start_resumes_an_active_workflow(self) -> None:
        self.database.ensure_user(1, 1)
        self.database.set_timezone(1, "Europe/Moscow", 1)
        self.database.start_session(
            1,
            10,
            SessionState.WAIT_CALORIES,
            now_utc=self.database.now_epoch(),
        )
        update = make_update("/start")

        await start(update, self.context)

        self.assertEqual(
            SessionState.WAIT_CALORIES,
            self.database.get_session(1, 10).state,
        )
        self.assertIn("калории", update.effective_message.replies[-1][0])
        self.assertIs(PER_SERVING_KEYBOARD, update.effective_message.replies[-1][1])

    async def test_favorite_search_restores_main_reply_keyboard(self) -> None:
        self.database.ensure_user(1, 1)
        self.database.set_timezone(1, "Europe/Moscow", 1)
        self.database.add_favorite(1, "Rice", 250, 10, 20, 30, 2)
        self.database.start_session(
            1,
            10,
            SessionState.WAIT_FAVORITE_SEARCH,
            now_utc=self.database.now_epoch(),
        )
        update = make_update("rice")

        await handle_text(update, self.context)

        self.assertEqual(2, len(update.effective_message.replies))
        self.assertIs(MAIN_KEYBOARD, update.effective_message.replies[-1][1])
        self.assertIsNone(self.database.get_session(1, 10))

    async def test_large_empty_page_offset_falls_back_once(self) -> None:
        self.database.ensure_user(1, 1)
        self.database.set_timezone(1, "Europe/Moscow", 1)
        update = make_update("Дневник")

        await _show_entries(update, self.context, 10_000)

        self.assertEqual(1, len(update.effective_message.replies))
        self.assertIn("Записей за сегодня нет", update.effective_message.replies[0][0])

    async def test_inaccessible_callback_is_acknowledged_without_edit(self) -> None:
        query = FakeQuery("entry:view:1", FakeMessage(accessible=False))
        update = make_update(query=query)

        await handle_callback(update, self.context)

        self.assertEqual(1, len(query.answers))
        self.assertEqual([], query.edits)

    async def test_callback_without_effective_chat_is_acknowledged(self) -> None:
        query = FakeQuery("entry:view:1", FakeMessage())
        update = make_update(query=query)
        update.effective_chat = None

        await handle_callback(update, self.context)

        self.assertEqual(1, len(query.answers))
        self.assertEqual([], query.edits)

    async def test_complete_add_food_and_save_favorite_dialog(self) -> None:
        self.database.ensure_user(1, 1)
        self.database.set_timezone(1, "Europe/Moscow", 1)
        messages = ["Добавить еду", "Rice", "250", "40", "10", "20", "30"]

        final_update = None
        for text in messages:
            final_update = make_update(text)
            await handle_text(final_update, self.context)

        self.assertIsNone(self.database.get_session(1, 10))
        entries = self.database.page_entries(1, 0, 4_000_000_000)
        self.assertEqual(1, len(entries.items))
        entry = entries.items[0]
        self.assertEqual("Rice", entry.name)
        self.assertAlmostEqual(100.0, entry.nutrition.calories)
        self.assertAlmostEqual(12.0, entry.nutrition.carbs)

        receipt_text, receipt_markup = final_update.effective_message.replies[-1]
        self.assertIn("Записано: Rice", receipt_text)
        callbacks = keyboard_callbacks(receipt_markup)
        self.assertIn(f"entry:view:{entry.entry_id}:0", callbacks)
        self.assertIn(f"entry:fav:{entry.entry_id}", callbacks)

        save_query = FakeQuery(f"entry:fav:{entry.entry_id}", FakeMessage())
        await handle_callback(make_update(query=save_query), self.context)
        favorites = self.database.page_favorites(1)
        self.assertEqual(1, len(favorites.items))
        self.assertEqual(30.0, favorites.items[0].carbs_per_100g)

    async def test_add_unnamed_food_with_skipped_macros_returns_to_menu(self) -> None:
        self.database.ensure_user(1, 1)
        self.database.set_timezone(1, "Europe/Moscow", 1)
        final_update = None

        for text in (
            "Добавить еду",
            "Пропустить",
            "100",
            "25",
            "Пропустить",
            "Пропустить",
            "Пропустить",
        ):
            final_update = make_update(text)
            await handle_text(final_update, self.context)

        self.assertIsNone(self.database.get_session(1, 10))
        entry = self.database.page_entries(1, 0, 4_000_000_000).items[0]
        self.assertIsNone(entry.name)
        self.assertIsNone(entry.nutrition.protein)
        # The receipt keeps inline actions; the main keyboard is restored by
        # the preceding message. Unnamed entries get no Save-as-favorite row.
        self.assertIs(MAIN_KEYBOARD, final_update.effective_message.replies[-2][1])
        receipt_markup = final_update.effective_message.replies[-1][1]
        self.assertNotIn(
            f"entry:fav:{entry.entry_id}", keyboard_callbacks(receipt_markup)
        )

    async def test_invalid_food_value_keeps_the_same_step(self) -> None:
        self.database.ensure_user(1, 1)
        self.database.set_timezone(1, "Europe/Moscow", 1)
        await handle_text(make_update("Добавить еду"), self.context)
        await handle_text(make_update("Rice"), self.context)
        before = self.database.get_session(1, 10)
        invalid = make_update("nan")

        await handle_text(invalid, self.context)

        self.assertEqual(
            SessionState.WAIT_CALORIES,
            self.database.get_session(1, 10).state,
        )
        self.assertGreater(self.database.get_session(1, 10).revision, before.revision)
        self.assertIn(
            "такое число не подходит", invalid.effective_message.replies[-1][0]
        )

    async def test_favorite_use_and_amend_dialogs_switch_to_cancel_keyboard(
        self,
    ) -> None:
        self.database.ensure_user(1, 1)
        self.database.set_timezone(1, "Europe/Moscow", 1)
        favorite = self.database.add_favorite(1, "Rice", 250, 10, 20, 30, 2)
        use_query = FakeQuery(f"fav:use:{favorite.favorite_id}", FakeMessage())

        await handle_callback(make_update(query=use_query), self.context)

        self.assertEqual(
            SessionState.WAIT_FAVORITE_GRAMS,
            self.database.get_session(1, 10).state,
        )
        self.assertIs(CANCEL_KEYBOARD, use_query.message.replies[-1][1])
        grams = make_update("40")
        await handle_text(grams, self.context)
        self.assertIsNone(self.database.get_session(1, 10))
        self.assertIs(MAIN_KEYBOARD, grams.effective_message.replies[-2][1])
        self.assertIsInstance(
            grams.effective_message.replies[-1][1], InlineKeyboardMarkup
        )

        amend_query = FakeQuery(
            f"fav:field:{favorite.favorite_id}:protein", FakeMessage()
        )
        await handle_callback(make_update(query=amend_query), self.context)
        self.assertEqual(
            SessionState.WAIT_FAVORITE_AMENDMENT,
            self.database.get_session(1, 10).state,
        )
        self.assertIs(CANCEL_KEYBOARD, amend_query.message.replies[-1][1])
        amended = make_update("15")
        await handle_text(amended, self.context)
        self.assertEqual(
            15.0,
            self.database.get_favorite(1, favorite.favorite_id).protein_per_100g,
        )
        self.assertIs(MAIN_KEYBOARD, amended.effective_message.replies[-2][1])

    async def test_favorite_prompt_send_failure_remains_resumable(self) -> None:
        self.database.ensure_user(1, 1)
        self.database.set_timezone(1, "UTC", 1)
        favorite = self.database.add_favorite(1, "Rice", 250, 10, 20, 30, 2)
        query = FakeQuery(f"fav:use:{favorite.favorite_id}", FailingMessage())

        with self.assertRaises(NetworkError):
            await handle_callback(make_update(query=query), self.context)

        pending = self.database.get_session(1, 10)
        self.assertEqual(SessionState.WAIT_FAVORITE_GRAMS, pending.state)
        self.assertTrue(pending.prompt_pending)
        recovery = make_update("/start")
        await start(recovery, self.context)
        self.assertIn("в граммах", recovery.effective_message.replies[-1][0])
        self.assertFalse(self.database.get_session(1, 10).prompt_pending)

    async def test_retrying_callback_delivers_the_pending_prompt(self) -> None:
        self.database.ensure_user(1, 1)
        self.database.set_timezone(1, "UTC", 1)
        favorite = self.database.add_favorite(1, "Rice", 250, 10, 20, 30, 2)
        callback_data = f"fav:use:{favorite.favorite_id}"

        with self.assertRaises(NetworkError):
            await handle_callback(
                make_update(query=FakeQuery(callback_data, FailingMessage())),
                self.context,
            )
        retry = FakeQuery(callback_data, FakeMessage())
        await handle_callback(make_update(query=retry), self.context)

        self.assertIn("в граммах", retry.message.replies[-1][0])
        self.assertFalse(self.database.get_session(1, 10).prompt_pending)
        await handle_text(make_update("40"), self.context)
        self.assertIsNone(self.database.get_session(1, 10))

    async def test_timezone_command_delivers_an_active_pending_prompt(self) -> None:
        self.database.ensure_user(1, 1)
        self.database.set_timezone(1, "UTC", 1)
        self.database.start_session(
            1,
            10,
            SessionState.WAIT_GRAMS,
            now_utc=self.database.now_epoch(),
            draft_name="Rice",
            calories_per_100g=100,
            prompt_pending=True,
        )

        command = make_update("/updatetimezone")
        await update_timezone(command, self.context)

        self.assertIn("в граммах", command.effective_message.replies[-1][0])
        self.assertFalse(self.database.get_session(1, 10).prompt_pending)
        await handle_text(make_update("40"), self.context)
        self.assertEqual(
            SessionState.WAIT_PROTEIN,
            self.database.get_session(1, 10).state,
        )

    async def test_dismissed_confirmation_does_not_cancel_active_workflow(self) -> None:
        self.database.ensure_user(1, 1)
        self.database.set_timezone(1, "Europe/Moscow", 1)
        self.database.start_session(
            1,
            10,
            SessionState.WAIT_CALORIES,
            now_utc=self.database.now_epoch(),
            draft_name="Rice",
        )
        query = FakeQuery("dismiss", FakeMessage())

        await handle_callback(make_update(query=query), self.context)

        self.assertEqual(
            SessionState.WAIT_CALORIES,
            self.database.get_session(1, 10).state,
        )
        self.assertEqual("Ничего не изменено.", query.edits[-1][0])

    async def test_owned_favorite_and_entry_delete_confirmations(self) -> None:
        self.database.ensure_user(1, 1)
        self.database.set_timezone(1, "Europe/Moscow", 1)
        favorite = self.database.add_favorite(1, "Rice", 250, 10, 20, 30, 2)
        session = self.database.start_session(
            1,
            10,
            SessionState.WAIT_CARBS,
            now_utc=3,
            draft_name=None,
            calories_per_100g=100,
            serving_grams=100,
        )
        entry = self.database.complete_food_draft(session, 4)
        issued_at = self.database.now_epoch()

        favorite_query = FakeQuery(
            f"fav:delete-confirm:{favorite.favorite_id}:{issued_at}", FakeMessage()
        )
        await handle_callback(make_update(query=favorite_query), self.context)
        entry_query = FakeQuery(
            f"entry:delete-confirm:{entry.entry_id}:{issued_at}", FakeMessage()
        )
        await handle_callback(make_update(query=entry_query), self.context)

        self.assertIsNone(self.database.get_favorite(1, favorite.favorite_id))
        self.assertIsNone(self.database.get_entry(1, entry.entry_id))

    async def test_stale_favorite_callback_cannot_replace_active_food_draft(
        self,
    ) -> None:
        self.database.ensure_user(1, 1)
        self.database.set_timezone(1, "Europe/Moscow", 1)
        self.database.start_session(
            1,
            10,
            SessionState.WAIT_CALORIES,
            now_utc=self.database.now_epoch(),
            draft_name="Lunch",
        )
        favorite = self.database.add_favorite(1, "Rice", 250, 10, 20, 30, 2)
        query = FakeQuery(f"fav:use:{favorite.favorite_id}", FakeMessage())

        await handle_callback(make_update(query=query), self.context)

        session = self.database.get_session(1, 10)
        self.assertEqual(SessionState.WAIT_CALORIES, session.state)
        self.assertEqual("Lunch", session.draft_name)
        self.assertIn("Сначала завершите текущий ввод", query.message.replies[-1][0])

    async def test_final_food_message_uses_telegram_timestamp(self) -> None:
        self.database.ensure_user(1, 1)
        self.database.set_timezone(1, "UTC", 1)
        for text in (
            "Добавить еду",
            "Пропустить",
            "100",
            "25",
            "Пропустить",
            "Пропустить",
        ):
            await handle_text(make_update(text), self.context)
        sent_at = datetime(2024, 1, 1, 23, 59, tzinfo=timezone.utc)

        await handle_text(make_update("Пропустить", date=sent_at), self.context)

        entry = self.database.page_entries(1, 0, 4_000_000_000).items[0]
        self.assertEqual(int(sent_at.timestamp()), entry.eaten_at_utc)

    async def test_group_message_is_rejected_without_database_side_effects(
        self,
    ) -> None:
        update = make_update("Добавить еду", chat_type=ChatType.GROUP)

        await handle_text(update, self.context)

        self.assertIsNone(self.database.get_timezone(1))
        self.assertIsNone(self.database.get_session(1, 10))
        self.assertIn("личный чат", update.effective_message.replies[-1][0])

    async def test_start_recovers_step_after_prompt_send_failure(self) -> None:
        self.database.ensure_user(1, 1)
        self.database.set_timezone(1, "UTC", 1)
        self.database.start_session(
            1,
            10,
            SessionState.WAIT_CALORIES,
            now_utc=self.database.now_epoch(),
            draft_name="Rice",
        )
        failing_update = make_update("100")
        failing_update.effective_message = FailingMessage("100")

        with self.assertRaises(NetworkError):
            await handle_text(failing_update, self.context)

        self.assertEqual(
            SessionState.WAIT_GRAMS,
            self.database.get_session(1, 10).state,
        )
        recovery = make_update("/start")
        await start(recovery, self.context)
        self.assertIn("в граммах", recovery.effective_message.replies[-1][0])

    async def test_retry_after_prompt_failure_is_not_consumed_as_next_field(
        self,
    ) -> None:
        self.database.ensure_user(1, 1)
        self.database.set_timezone(1, "UTC", 1)
        self.database.start_session(
            1,
            10,
            SessionState.WAIT_CALORIES,
            now_utc=self.database.now_epoch(),
            draft_name="Rice",
        )
        failing_update = make_update("100")
        failing_update.effective_message = FailingMessage("100")
        with self.assertRaises(NetworkError):
            await handle_text(failing_update, self.context)

        retry = make_update("100")
        await handle_text(retry, self.context)

        session = self.database.get_session(1, 10)
        self.assertEqual(SessionState.WAIT_GRAMS, session.state)
        self.assertIsNone(session.serving_grams)
        self.assertFalse(session.prompt_pending)
        self.assertIn("Прошлый вопрос", retry.effective_message.replies[-1][0])

    async def test_unknown_command_delivers_a_pending_prompt(self) -> None:
        self.database.ensure_user(1, 1)
        self.database.set_timezone(1, "UTC", 1)
        self.database.start_session(
            1,
            10,
            SessionState.WAIT_GRAMS,
            now_utc=self.database.now_epoch(),
            draft_name="Rice",
            calories_per_100g=100,
            prompt_pending=True,
        )

        command = make_update("/unknown")
        await unknown_command(command, self.context)

        session = self.database.get_session(1, 10)
        self.assertFalse(session.prompt_pending)
        self.assertIn("в граммах", command.effective_message.replies[-1][0])

    async def test_duplicate_message_id_is_not_applied_to_next_field(self) -> None:
        self.database.ensure_user(1, 1)
        self.database.set_timezone(1, "UTC", 1)
        self.database.start_session(
            1,
            10,
            SessionState.WAIT_CALORIES,
            now_utc=self.database.now_epoch(),
            draft_name="Rice",
        )
        update = make_update("100")

        await handle_text(update, self.context)
        await handle_text(update, self.context)

        session = self.database.get_session(1, 10)
        self.assertEqual(SessionState.WAIT_GRAMS, session.state)
        self.assertIsNone(session.serving_grams)
        self.assertIn("уже обработано", update.effective_message.replies[-1][0])

    async def test_start_expires_week_old_session(self) -> None:
        self.database.ensure_user(1, 1)
        self.database.set_timezone(1, "UTC", 1)
        self.database.start_session(
            1, 10, SessionState.WAIT_CALORIES, now_utc=1, draft_name="Old"
        )
        update = make_update("/start")

        await start(update, self.context)

        self.assertIsNone(self.database.get_session(1, 10))
        self.assertIs(MAIN_KEYBOARD, update.effective_message.replies[-1][1])

    async def test_abandoned_draft_does_not_swallow_the_next_days_message(
        self,
    ) -> None:
        self.database.ensure_user(1, 1)
        self.database.set_timezone(1, "UTC", 1)
        now = self.database.now_epoch()
        # Tapped Add Food yesterday evening and never answered.
        self.database.start_session(
            1, 10, SessionState.WAIT_FOOD_NAME, now_utc=now - 16 * 3600
        )
        update = make_update("oatmeal 370 60")

        await handle_text(update, self.context)

        self.assertIsNone(self.database.get_session(1, 10))
        entries = self.database.page_entries(1, 0, 4_000_000_000).items
        self.assertEqual(["oatmeal"], [entry.name for entry in entries])
        self.assertIn("устарел", update.effective_message.replies[0][0])
        self.assertIs(MAIN_KEYBOARD, update.effective_message.replies[0][1])

    async def test_a_wizard_paused_for_a_while_still_takes_its_answer(self) -> None:
        self.database.ensure_user(1, 1)
        self.database.set_timezone(1, "UTC", 1)
        self.database.start_session(
            1,
            10,
            SessionState.WAIT_FOOD_NAME,
            now_utc=self.database.now_epoch() - 3600,
        )

        await handle_text(make_update("oatmeal 370 60"), self.context)

        session = self.database.get_session(1, 10)
        self.assertEqual(SessionState.WAIT_CALORIES, session.state)
        self.assertEqual("oatmeal 370 60", session.draft_name)

    async def test_onboarding_prompt_never_goes_stale(self) -> None:
        self.database.start_session(1, 10, SessionState.WAIT_TIMEZONE, now_utc=1)

        await handle_text(make_update("Europe/Moscow"), self.context)

        self.assertEqual("Europe/Moscow", self.database.get_timezone(1))

    async def test_navigation_buttons_work_during_an_open_prompt(self) -> None:
        self.database.ensure_user(1, 1)
        self.database.set_timezone(1, "UTC", 1)
        entry = self.database.add_entry(1, self.database.now_epoch(), "Rice", 100, 25)
        self.database.start_session(1, 10, SessionState.WAIT_CALORIES, draft_name="X")

        browse = FakeQuery("entry:list:0", FakeMessage())
        await handle_callback(make_update(query=browse), self.context)
        view = FakeQuery(f"entry:view:{entry.entry_id}:0", FakeMessage())
        await handle_callback(make_update(query=view), self.context)
        # Anything that would start another input still waits for this one.
        edit = FakeQuery(f"entry:grams:{entry.entry_id}", FakeMessage())
        await handle_callback(make_update(query=edit), self.context)

        self.assertIn("Записи за сегодня", browse.edits[-1][0])
        self.assertIn("Rice", view.edits[-1][0])
        self.assertEqual([], edit.edits)
        self.assertIn("Сначала завершите текущий ввод", edit.message.replies[-1][0])
        session = self.database.get_session(1, 10)
        self.assertEqual(SessionState.WAIT_CALORIES, session.state)
        self.assertEqual("X", session.draft_name)

    async def test_receipt_undo_deletes_the_committed_entry(self) -> None:
        self.database.ensure_user(1, 1)
        self.database.set_timezone(1, "UTC", 1)
        final_update = None
        for text in (
            "Добавить еду",
            "Rice",
            "100",
            "25",
            "Пропустить",
            "Пропустить",
            "Пропустить",
        ):
            final_update = make_update(text)
            await handle_text(final_update, self.context)

        self.assertIsNone(self.database.get_session(1, 10))
        entry = self.database.page_entries(1, 0, 4_000_000_000).items[0]
        receipt_markup = final_update.effective_message.replies[-1][1]
        undo_callback = next(
            callback
            for callback in keyboard_callbacks(receipt_markup)
            if callback.startswith("entry:undo:")
        )

        undo_query = FakeQuery(undo_callback, FakeMessage())
        await handle_callback(make_update(query=undo_query), self.context)

        self.assertIsNone(self.database.get_entry(1, entry.entry_id))
        self.assertIn("удалена", undo_query.edits[-1][0])

    async def test_repeated_taps_and_stale_queries_are_harmless(self) -> None:
        self.database.ensure_user(1, 1)
        self.database.set_timezone(1, "UTC", 1)
        entry = self.database.add_entry(1, self.database.now_epoch(), "Rice", 100, 25)
        message = FakeMessage()
        # Tapping the same button twice asks Telegram for an identical edit.
        view = TelegramLikeQuery(f"entry:view:{entry.entry_id}:0", message)
        await handle_callback(make_update(query=view), self.context)
        await handle_callback(make_update(query=view), self.context)
        self.assertEqual(1, len(view.edits))
        self.assertIn("Rice", view.edits[0][0])
        # A query Telegram no longer lets us answer still does its job.
        stale = TelegramLikeQuery("entry:list:0", message, stale=True)
        await handle_callback(make_update(query=stale), self.context)
        self.assertIn("Записи за сегодня", stale.edits[-1][0])
        # A double-tapped Undo leaves a true message and a way back.
        undo = TelegramLikeQuery(
            f"entry:undo:{entry.entry_id}:{self.database.now_epoch()}", message
        )
        await handle_callback(make_update(query=undo), self.context)
        await handle_callback(make_update(query=undo), self.context)
        self.assertIsNone(self.database.get_entry(1, entry.entry_id))
        self.assertEqual("Запись удалена.", undo.edits[0][0])
        self.assertEqual("Эта запись уже удалена.", undo.edits[-1][0])
        self.assertEqual(["entry:list:0"], keyboard_callbacks(undo.edits[-1][1]))
        favorite = self.database.add_favorite(1, "Rice", 250, 10, 20, 30, 2)
        delete = TelegramLikeQuery(
            f"fav:delete-confirm:{favorite.favorite_id}:{self.database.now_epoch()}",
            message,
        )
        await handle_callback(make_update(query=delete), self.context)
        await handle_callback(make_update(query=delete), self.context)
        self.assertIn("уже нет", delete.edits[-1][0])

    async def test_other_telegram_refusals_still_surface(self) -> None:
        self.database.ensure_user(1, 1)
        self.database.set_timezone(1, "UTC", 1)

        class GoneQuery(FakeQuery):
            async def edit_message_text(self, text: str, reply_markup: Any = None):
                raise BadRequest("Message to edit not found")

        query = GoneQuery("entry:list:0", FakeMessage())
        with self.assertRaises(BadRequest):
            await handle_callback(make_update(query=query), self.context)

        class RefusedQuery(FakeQuery):
            async def answer(self, *args: Any, **kwargs: Any) -> None:
                raise BadRequest("Message is too long")

        query = RefusedQuery("entry:list:0", FakeMessage())
        with self.assertRaises(BadRequest):
            await handle_callback(make_update(query=query), self.context)

    async def test_stats_label_partial_macronutrient_coverage(self) -> None:
        self.database.ensure_user(1, 1)
        self.database.set_timezone(1, "UTC", 1)
        now = self.database.now_epoch()
        first = self.database.start_session(
            1,
            20,
            SessionState.WAIT_CARBS,
            now_utc=now,
            calories_per_100g=100,
            serving_grams=100,
            protein_per_100g=10,
        )
        second = self.database.start_session(
            1,
            21,
            SessionState.WAIT_CARBS,
            now_utc=now,
            calories_per_100g=100,
            serving_grams=100,
        )
        self.database.complete_food_draft(first, now)
        self.database.complete_food_draft(second, now)
        update = make_update("Дневник")

        await handle_text(update, self.context)

        response = update.effective_message.replies[-1][0]
        self.assertIn("Белки: 10 г", response)
        self.assertIn("указаны в 1 из 2 записей", response)

    async def test_expired_delete_confirmation_is_non_destructive(self) -> None:
        self.database.ensure_user(1, 1)
        favorite = self.database.add_favorite(1, "Rice", 250, 10, 20, 30, 2)
        query = FakeQuery(f"fav:delete-confirm:{favorite.favorite_id}:1", FakeMessage())

        await handle_callback(make_update(query=query), self.context)

        self.assertIsNotNone(self.database.get_favorite(1, favorite.favorite_id))
        self.assertIn("устарело", query.edits[-1][0])


class NewFeatureTestCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.database = Database(Path(self.temporary_directory.name) / "bot.db")
        self.database.initialize()
        self.database.ensure_user(1, 1)
        self.database.set_timezone(1, "UTC", 1)
        self.context = SimpleNamespace(
            application=SimpleNamespace(bot_data={"database": self.database})
        )

    def tearDown(self) -> None:
        self.temporary_directory.cleanup()

    def entries(self):
        return self.database.page_entries(1, 0, 4_000_000_000).items


class NewFeatureTests(NewFeatureTestCase):
    async def test_quick_add_message_logs_entry_with_progress(self) -> None:
        update = make_update("Rice 250 40")

        await handle_text(update, self.context)

        entries = self.entries()
        self.assertEqual(1, len(entries))
        self.assertEqual("Rice", entries[0].name)
        self.assertAlmostEqual(100.0, entries[0].nutrition.calories)
        reply = update.effective_message.replies[-1]
        self.assertIn("Сегодня: 100", reply[0])
        self.assertIsInstance(reply[1], InlineKeyboardMarkup)
        callbacks = keyboard_callbacks(reply[1])
        self.assertIn(f"entry:fav:{entries[0].entry_id}", callbacks)
        self.assertTrue(any(c.startswith("entry:undo:") for c in callbacks))

    async def test_quick_add_reports_remaining_goal(self) -> None:
        self.database.set_daily_goal(1, 2000.0, 2)

        update = make_update("Rice 250 40")
        await handle_text(update, self.context)

        self.assertIn(
            "2000 ккал (осталось 1900)", update.effective_message.replies[-1][0]
        )

    async def test_quick_add_validation_error_is_reported(self) -> None:
        update = make_update("Rice 20000 40")

        await handle_text(update, self.context)

        self.assertEqual(0, len(self.entries()))
        self.assertIn("не больше", update.effective_message.replies[-1][0])

    async def test_non_food_text_falls_back_to_menu_hint(self) -> None:
        update = make_update("hello there")

        await handle_text(update, self.context)

        self.assertEqual(0, len(self.entries()))
        self.assertIn("клавиатуре", update.effective_message.replies[-1][0])

    async def test_add_command_logs_entry(self) -> None:
        update = make_update("/add Rice 250 40")

        await add_command(update, self.context)

        entries = self.entries()
        self.assertEqual(1, len(entries))
        self.assertEqual("Rice", entries[0].name)

    async def test_add_command_without_payload_shows_usage(self) -> None:
        update = make_update("/add")

        await add_command(update, self.context)

        self.assertEqual(0, len(self.entries()))
        self.assertIn("Например", update.effective_message.replies[-1][0])

    async def test_add_command_is_blocked_by_an_active_workflow(self) -> None:
        self.database.start_session(
            1,
            10,
            SessionState.WAIT_CALORIES,
            now_utc=self.database.now_epoch(),
            draft_name="Soup",
        )

        update = make_update("/add Rice 250 40")
        await add_command(update, self.context)

        self.assertEqual(0, len(self.entries()))
        self.assertIn(
            "Сначала завершите или отмените", update.effective_message.replies[-1][0]
        )

    async def test_add_food_matches_a_saved_favorite(self) -> None:
        favorite = self.database.add_favorite(1, "Rice", 250, 10, 20, 30, 2)
        await handle_text(make_update("Добавить еду"), self.context)

        name_update = make_update("rice")
        await handle_text(name_update, self.context)

        session = self.database.get_session(1, 10)
        self.assertEqual(SessionState.WAIT_FAVORITE_GRAMS, session.state)
        self.assertEqual(favorite.favorite_id, session.selected_favorite_id)
        self.assertIn(
            "Есть в избранном: Rice", name_update.effective_message.replies[-1][0]
        )

        await handle_text(make_update("40"), self.context)

        entries = self.entries()
        self.assertEqual(1, len(entries))
        self.assertAlmostEqual(100.0, entries[0].nutrition.calories)
        self.assertIsNone(self.database.get_session(1, 10))

    async def test_favorite_match_allows_manual_entry_override(self) -> None:
        self.database.add_favorite(1, "Rice", 250, 10, 20, 30, 2)
        await handle_text(make_update("Добавить еду"), self.context)
        await handle_text(make_update("Rice"), self.context)

        await handle_text(make_update("Ввести вручную"), self.context)

        session = self.database.get_session(1, 10)
        self.assertEqual(SessionState.WAIT_CALORIES, session.state)
        self.assertEqual("Rice", session.draft_name)
        self.assertIsNone(session.selected_favorite_id)

    async def test_daily_goal_menu_sets_and_removes_the_goal(self) -> None:
        await handle_text(make_update("Цель"), self.context)
        self.assertEqual(SessionState.WAIT_GOAL, self.database.get_session(1, 10).state)

        await handle_text(make_update("2000"), self.context)
        self.assertEqual(2000.0, self.database.get_daily_goal(1))
        self.assertIsNone(self.database.get_session(1, 10))

        await handle_text(make_update("Цель"), self.context)
        await handle_text(make_update("Убрать цели"), self.context)
        self.assertIsNone(self.database.get_daily_goal(1))

    async def test_food_today_shows_goal_progress(self) -> None:
        self.database.set_daily_goal(1, 2000.0, 2)
        self.database.add_entry(1, self.database.now_epoch(), "Rice", 250.0, 40.0)

        update = make_update("Дневник")
        await handle_text(update, self.context)

        self.assertIn(
            "цель 2000 (осталось 1900)", update.effective_message.replies[-1][0]
        )

    async def test_week_stats_show_whole_week_on_one_page(self) -> None:
        now = self.database.now_epoch()
        for day in range(7):
            self.database.add_entry(
                1, now - day * 86_400, "Rice", 250.0, 40.0, 10.0, 20.0, 30.0
            )

        update = make_update("За неделю")
        await handle_text(update, self.context)

        text, keyboard = update.effective_message.replies[-1]
        self.assertIn("Последние 7 дней", text)
        self.assertEqual(7, text.count("ккал"))
        self.assertIn("Б 4", text)
        day_callbacks = [
            callback
            for callback in keyboard_callbacks(keyboard)
            if callback.startswith("entry:list:")
        ]
        self.assertEqual(7, len(day_callbacks))

    async def test_month_stats_show_current_month_with_month_navigation(self) -> None:
        now = self.database.now_epoch()
        today = datetime.fromtimestamp(now, timezone.utc).date()
        self.database.add_entry(1, now, "Rice", 250.0, 40.0, 10.0, 20.0, 30.0)

        update = make_update("За месяц")
        await handle_text(update, self.context)

        text, keyboard = update.effective_message.replies[-1]
        self.assertIn(month_title(today), text)
        self.assertIn("ккал", text)
        previous = (today.replace(day=1) - timedelta(days=1)).replace(day=1)
        month_row = keyboard.inline_keyboard[-1]
        self.assertEqual(
            [f"stats:month:{previous:%Y-%m}:0"],
            [button.callback_data for button in month_row],
        )

    async def test_month_stats_switch_to_the_selected_month(self) -> None:
        now = self.database.now_epoch()
        today = datetime.fromtimestamp(now, timezone.utc).date()
        previous = (today.replace(day=1) - timedelta(days=1)).replace(day=1)

        query = FakeQuery(f"stats:month:{previous:%Y-%m}:0", FakeMessage())
        await handle_callback(make_update(query=query), self.context)

        text, keyboard = query.edits[-1]
        self.assertIn(month_title(previous), text)
        month_callbacks = [
            button.callback_data for button in keyboard.inline_keyboard[-1]
        ]
        self.assertIn(f"stats:month:{today:%Y-%m}:0", month_callbacks)

    async def test_food_today_shows_totals_and_day_navigation(self) -> None:
        now = self.database.now_epoch()
        today = datetime.fromtimestamp(now, timezone.utc).date()
        yesterday = today - timedelta(days=1)
        self.database.add_entry(1, now, "Rice", 250.0, 40.0, 10.0, 20.0, 30.0)
        self.database.add_entry(1, now - 86_400, "Soup", 100.0, 200.0)

        update = make_update("Дневник")
        await handle_text(update, self.context)

        text, keyboard = update.effective_message.replies[-1]
        self.assertIn("Итого за сегодня", text)
        self.assertIn("Записи за сегодня", text)
        last_row = [b.callback_data for b in keyboard.inline_keyboard[-1]]
        self.assertEqual([f"entry:list:{yesterday.isoformat()}:0"], last_row)

        query = FakeQuery(f"entry:list:{yesterday.isoformat()}:0", FakeMessage())
        await handle_callback(make_update(query=query), self.context)

        text, keyboard = query.edits[-1]
        self.assertIn("Итого за вчера", text)
        self.assertIn("Калории: 200 ккал", text)
        callbacks = keyboard_callbacks(keyboard)
        self.assertIn("entry:list:0", callbacks)

    async def test_stats_yesterday_callback_still_opens_yesterday(self) -> None:
        query = FakeQuery("stats:yesterday", FakeMessage())

        await handle_callback(make_update(query=query), self.context)

        self.assertIn("Записей за вчера нет", query.edits[-1][0])

    async def test_backdated_entry_is_editable_from_its_day_page(self) -> None:
        now = self.database.now_epoch()
        day_now = datetime.fromtimestamp(now, timezone.utc).date()
        day = day_now - timedelta(days=3)
        entry = self.database.add_entry(1, now - 3 * 86_400, "Soup", 100.0, 200.0)

        query = FakeQuery(f"entry:list:{day.isoformat()}:0", FakeMessage())
        await handle_callback(make_update(query=query), self.context)

        text, keyboard = query.edits[-1]
        self.assertIn(f"Записи за {day_text(day, day_now)}", text)
        view_callback = f"entry:view:{entry.entry_id}:0:{day.isoformat()}"
        self.assertIn(view_callback, keyboard_callbacks(keyboard))

        view_query = FakeQuery(view_callback, FakeMessage())
        await handle_callback(make_update(query=view_query), self.context)
        text, keyboard = view_query.edits[-1]
        self.assertIn("Soup", text)
        self.assertIn("Время:", text)
        callbacks = keyboard_callbacks(keyboard)
        self.assertTrue(
            any(c.startswith(f"entry:grams:{entry.entry_id}|") for c in callbacks)
        )
        self.assertIn(f"entry:name:{entry.entry_id}|0|{day.isoformat()}", callbacks)
        self.assertIn(
            f"entry:field:{entry.entry_id}:calories|0|{day.isoformat()}", callbacks
        )
        self.assertIn(f"entry:list:{day.isoformat()}:0", callbacks)

    async def test_week_stats_without_entries_report_empty_period(self) -> None:
        update = make_update("За неделю")

        await handle_text(update, self.context)

        self.assertIn(
            "Последние 7 дней: записей нет",
            update.effective_message.replies[-1][0],
        )

    async def test_recent_foods_flow_repeats_the_last_serving(self) -> None:
        source = self.database.add_entry(
            1, self.database.now_epoch(), "Rice", 250.0, 40.0, 10.0, 20.0, 30.0
        )

        menu_update = make_update("Недавнее")
        await handle_text(menu_update, self.context)
        self.assertIn("ещё раз", menu_update.effective_message.replies[-1][0])

        query = FakeQuery(f"recent:use:{source.entry_id}", FakeMessage())
        await handle_callback(make_update(query=query), self.context)
        self.assertEqual(
            SessionState.WAIT_RECENT_GRAMS, self.database.get_session(1, 10).state
        )

        await handle_text(make_update("Как в прошлый раз"), self.context)

        entries = self.entries()
        self.assertEqual(2, len(entries))
        self.assertAlmostEqual(40.0, entries[0].nutrition.grams)
        self.assertIsNone(self.database.get_session(1, 10))

    async def test_entry_grams_edit_recomputes_totals(self) -> None:
        entry = self.database.add_entry(
            1, self.database.now_epoch(), "Rice", 250.0, 40.0, 10.0, 20.0, 30.0
        )

        query = FakeQuery(f"entry:grams:{entry.entry_id}", FakeMessage())
        await handle_callback(make_update(query=query), self.context)
        self.assertEqual(
            SessionState.WAIT_ENTRY_GRAMS, self.database.get_session(1, 10).state
        )

        grams_update = make_update("80")
        await handle_text(grams_update, self.context)

        stored = self.database.get_entry(1, entry.entry_id)
        self.assertAlmostEqual(80.0, stored.nutrition.grams)
        self.assertAlmostEqual(200.0, stored.nutrition.calories)
        self.assertIn("изменено", grams_update.effective_message.replies[-2][0])

    async def test_serving_wizard_bypasses_per_100g_macro_limit(self) -> None:
        for text in ("Добавить еду", "Pizza", "На порцию", "900", "0.5", "40", "30"):
            await handle_text(make_update(text), self.context)
        final_update = make_update("120")

        await handle_text(final_update, self.context)

        self.assertIsNone(self.database.get_session(1, 10))
        entry = self.entries()[0]
        self.assertEqual("Pizza", entry.name)
        self.assertEqual(0.5, entry.nutrition.servings)
        self.assertIsNone(entry.nutrition.grams)
        self.assertAlmostEqual(450.0, entry.nutrition.calories)
        self.assertAlmostEqual(60.0, entry.nutrition.carbs)
        self.assertIn("0,5 порции", final_update.effective_message.replies[-1][0])

    async def test_favorite_conversion_and_fractional_serving_use(self) -> None:
        favorite = self.database.add_favorite(1, "Rice", 250, 10, 20, 30, 2)

        convert_query = FakeQuery(f"fav:serving:{favorite.favorite_id}", FakeMessage())
        await handle_callback(make_update(query=convert_query), self.context)
        self.assertEqual(
            SessionState.WAIT_FAVORITE_TO_SERVING,
            self.database.get_session(1, 10).state,
        )
        grams_update = make_update("50")
        await handle_text(grams_update, self.context)

        converted = self.database.get_favorite(1, favorite.favorite_id)
        self.assertEqual("serving", converted.unit)
        self.assertEqual(50.0, converted.serving_grams)
        self.assertAlmostEqual(125.0, converted.calories_per_100g)

        use_query = FakeQuery(f"fav:use:{favorite.favorite_id}", FakeMessage())
        await handle_callback(make_update(query=use_query), self.context)
        self.assertEqual(
            SessionState.WAIT_FAVORITE_SERVINGS,
            self.database.get_session(1, 10).state,
        )
        await handle_text(make_update("0.5"), self.context)

        entry = self.entries()[0]
        self.assertEqual(0.5, entry.nutrition.servings)
        self.assertAlmostEqual(25.0, entry.nutrition.grams)
        self.assertAlmostEqual(62.5, entry.nutrition.calories)
        self.assertIsNone(self.database.get_session(1, 10))

    async def add_serving_entry(self):
        """Log a per-serving food whose serving weight is unknown."""
        for text in (
            "Добавить еду",
            "Pizza",
            "На порцию",
            "900",
            "1",
            "Пропустить",
            "Пропустить",
        ):
            await handle_text(make_update(text), self.context)
        await handle_text(make_update("Пропустить"), self.context)
        return self.entries()[0]

    async def test_recent_foods_repeats_a_serving_entry(self) -> None:
        entry = await self.add_serving_entry()
        self.assertIsNone(entry.nutrition.grams)

        query = FakeQuery(f"recent:use:{entry.entry_id}", FakeMessage())
        await handle_callback(make_update(query=query), self.context)

        prompt = query.message.replies[-1][0]
        self.assertIn("количество порций", prompt)
        self.assertIn("1 порция", prompt)

        await handle_text(make_update("Как в прошлый раз"), self.context)

        entries = self.entries()
        self.assertEqual(2, len(entries))
        self.assertEqual(1.0, entries[0].nutrition.servings)
        self.assertAlmostEqual(900.0, entries[0].nutrition.calories)
        self.assertIsNone(self.database.get_session(1, 10))

    async def test_serving_entry_amount_is_edited_in_servings(self) -> None:
        entry = await self.add_serving_entry()

        query = FakeQuery(f"entry:grams:{entry.entry_id}", FakeMessage())
        await handle_callback(make_update(query=query), self.context)
        self.assertIn("количество порций", query.message.replies[-1][0])

        rejected = make_update("0")
        await handle_text(rejected, self.context)
        self.assertIn("Количество порций", rejected.effective_message.replies[-1][0])
        self.assertEqual(
            SessionState.WAIT_ENTRY_GRAMS, self.database.get_session(1, 10).state
        )

        await handle_text(make_update("2"), self.context)

        stored = self.database.get_entry(1, entry.entry_id)
        self.assertEqual(2.0, stored.nutrition.servings)
        self.assertAlmostEqual(1800.0, stored.nutrition.calories)

    async def test_entries_older_than_a_year_are_reachable_by_day(self) -> None:
        # Entries imported from the Go database can predate the one-year limit
        # that applies to backdating a new entry.
        now = self.database.now_epoch()
        old_epoch = now - 730 * 86_400
        old_day = datetime.fromtimestamp(old_epoch, timezone.utc).date()
        entry = self.database.add_entry(1, old_epoch, "Borscht", 100.0, 300.0)

        query = FakeQuery(f"entry:list:{old_day.isoformat()}:0", FakeMessage())
        await handle_callback(make_update(query=query), self.context)

        text, keyboard = query.edits[-1]
        self.assertIn(f"Итого за {day_text(old_day)}", text)
        self.assertIn("Borscht", str(keyboard))
        self.assertIn(
            f"entry:view:{entry.entry_id}:0:{old_day.isoformat()}",
            keyboard_callbacks(keyboard),
        )

    async def test_entry_calories_edit_rescales_totals(self) -> None:
        entry = self.database.add_entry(
            1, self.database.now_epoch(), "Rice", 250.0, 40.0, 10.0, 20.0, 30.0
        )

        query = FakeQuery(f"entry:field:{entry.entry_id}:calories", FakeMessage())
        await handle_callback(make_update(query=query), self.context)
        self.assertEqual(
            SessionState.WAIT_ENTRY_AMENDMENT, self.database.get_session(1, 10).state
        )
        self.assertIn("на 100 г", query.message.replies[-1][0])

        await handle_text(make_update("300"), self.context)

        stored = self.database.get_entry(1, entry.entry_id)
        self.assertAlmostEqual(120.0, stored.nutrition.calories)
        self.assertAlmostEqual(4.0, stored.nutrition.protein)
        self.assertIsNone(self.database.get_session(1, 10))

    async def test_entry_name_edit_renames_the_entry(self) -> None:
        entry = self.database.add_entry(1, self.database.now_epoch(), None, 250.0, 40.0)

        query = FakeQuery(f"entry:name:{entry.entry_id}", FakeMessage())
        await handle_callback(make_update(query=query), self.context)
        rename_update = make_update("Buckwheat")
        await handle_text(rename_update, self.context)

        stored = self.database.get_entry(1, entry.entry_id)
        self.assertEqual("Buckwheat", stored.name)
        self.assertIn(
            "Новое название: Buckwheat", rename_update.effective_message.replies[-2][0]
        )

    async def test_weight_command_logs_and_reports_average(self) -> None:
        update = make_update("/weight 82.5")

        await weight_command(update, self.context)

        stored = self.database.latest_weight(1)
        self.assertEqual(82.5, stored.weight_kg)
        reply = update.effective_message.replies[-1][0]
        self.assertIn("Записано: 82,5 кг", reply)
        self.assertIn("Среднее за 7 дней: 82,5 кг", reply)

    async def test_weight_menu_flow_records_measurement(self) -> None:
        await handle_text(make_update("Вес"), self.context)
        self.assertEqual(
            SessionState.WAIT_WEIGHT, self.database.get_session(1, 10).state
        )

        value_update = make_update("81,9")
        await handle_text(value_update, self.context)

        self.assertIsNone(self.database.get_session(1, 10))
        self.assertEqual(81.9, self.database.latest_weight(1).weight_kg)
        self.assertIn(
            "Среднее за 7 дней", value_update.effective_message.replies[-1][0]
        )

    async def test_weight_average_reports_week_over_week_delta(self) -> None:
        now = self.database.now_epoch()
        for days_ago, weight in ((10, 84.0), (9, 84.0), (3, 83.0), (1, 83.0)):
            self.database.add_weight(1, now - days_ago * 86_400, weight)

        update = make_update("/weight 83")
        await weight_command(update, self.context)

        reply = update.effective_message.replies[-1][0]
        self.assertIn("Среднее за 7 дней: 83,0 кг", reply)
        self.assertIn("-1,0 кг к прошлой неделе", reply)

    async def test_entry_time_edit_backdates_the_entry(self) -> None:
        entry = self.database.add_entry(
            1, self.database.now_epoch(), "Rice", 250.0, 40.0
        )
        yesterday = datetime.now(timezone.utc) - timedelta(days=1)
        text = yesterday.strftime("%Y-%m-%d") + " 12:00"
        expected = int(
            yesterday.replace(hour=12, minute=0, second=0, microsecond=0).timestamp()
        )

        query = FakeQuery(f"entry:time:{entry.entry_id}", FakeMessage())
        await handle_callback(make_update(query=query), self.context)
        await handle_text(make_update(text), self.context)

        stored = self.database.get_entry(1, entry.entry_id)
        self.assertEqual(expected, stored.eaten_at_utc)
        self.assertIsNone(self.database.get_session(1, 10))

    async def test_clock_only_time_edit_keeps_the_entrys_own_day(self) -> None:
        two_days_ago = datetime.now(timezone.utc) - timedelta(days=2)
        entry = self.database.add_entry(
            1, int(two_days_ago.timestamp()), "Rice", 250.0, 40.0
        )
        expected = int(
            two_days_ago.replace(
                hour=19, minute=30, second=0, microsecond=0
            ).timestamp()
        )

        query = FakeQuery(f"entry:time:{entry.entry_id}", FakeMessage())
        await handle_callback(make_update(query=query), self.context)
        self.assertIn("день записи не изменится", query.message.replies[-1][0])
        await handle_text(make_update("19:30"), self.context)

        self.assertEqual(
            expected, self.database.get_entry(1, entry.entry_id).eaten_at_utc
        )
        self.assertIsNone(self.database.get_session(1, 10))

    async def test_future_entry_time_keeps_the_session_for_retry(self) -> None:
        entry = self.database.add_entry(
            1, self.database.now_epoch(), "Rice", 250.0, 40.0
        )
        tomorrow = datetime.now(timezone.utc) + timedelta(days=1)

        query = FakeQuery(f"entry:time:{entry.entry_id}", FakeMessage())
        await handle_callback(make_update(query=query), self.context)
        rejected = make_update(tomorrow.strftime("%Y-%m-%d") + " 12:00")
        await handle_text(rejected, self.context)

        self.assertEqual(
            SessionState.WAIT_ENTRY_TIME, self.database.get_session(1, 10).state
        )
        self.assertIn("в будущем", rejected.effective_message.replies[-1][0])


class GoalsAndRemindersHandlerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.database = Database(Path(self.temporary_directory.name) / "bot.db")
        self.database.initialize()
        self.database.ensure_user(1, 1)
        self.database.set_timezone(1, "UTC", 1)
        self.context = SimpleNamespace(
            application=SimpleNamespace(bot_data={"database": self.database})
        )

    def tearDown(self) -> None:
        self.temporary_directory.cleanup()

    async def say(self, text: str) -> FakeMessage:
        update = make_update(text)
        await handle_text(update, self.context)
        return update.effective_message

    async def tap(self, data: str) -> FakeQuery:
        query = FakeQuery(data, FakeMessage())
        await handle_callback(make_update(query=query), self.context)
        return query

    async def test_goals_with_macros_in_one_message(self) -> None:
        prompt = await self.say("Цель")
        self.assertIn("2000 б150 ж70 у200", prompt.replies[-1][0])
        reply = await self.say("2000 p150 f70 c200")
        self.assertEqual(Goals(2000.0, 150.0, 70.0, 200.0), self.database.get_goals(1))
        self.assertEqual(
            "Цели сохранены: 2000 ккал б150 ж70 у200.", reply.replies[0][0]
        )
        self.assertIs(MAIN_KEYBOARD, reply.replies[0][1])
        self.assertIsNone(self.database.get_session(1, 10))

        prompt = await self.say("Цель")
        self.assertTrue(
            prompt.replies[-1][0].startswith("Ваши цели: 2000 ккал б150 ж70 у200.")
        )

    async def test_bare_number_still_sets_only_the_calorie_goal(self) -> None:
        self.database.set_goals(1, Goals(2000.0, 150.0, None, None), 2)
        await self.say("Цель")
        await self.say("1800")
        self.assertEqual(Goals(1800.0, 150.0, None, None), self.database.get_goals(1))
        await self.say("Цель")
        await self.say("p0 f60")
        self.assertEqual(Goals(1800.0, None, 60.0, None), self.database.get_goals(1))

    async def test_invalid_goal_message_keeps_the_prompt_open(self) -> None:
        await self.say("Цель")
        reply = await self.say("2000 x5")
        self.assertIn("2000 б150 ж70 у200", reply.replies[-1][0])
        self.assertEqual(SessionState.WAIT_GOAL, self.database.get_session(1, 10).state)
        self.assertEqual(Goals(), self.database.get_goals(1))
        await self.say("Убрать цели")
        self.assertIsNone(self.database.get_session(1, 10))

    async def test_remove_clears_every_goal(self) -> None:
        self.database.set_goals(1, Goals(2000.0, 150.0, 70.0, 200.0), 2)
        await self.say("Цель")
        reply = await self.say("Убрать цели")
        self.assertEqual("Целей больше нет.", reply.replies[0][0])
        self.assertEqual(Goals(), self.database.get_goals(1))

    async def test_receipt_reports_partial_macro_progress_honestly(self) -> None:
        self.database.set_goals(1, Goals(2000.0, 100.0, None, None), 2)
        await self.say("Rice 250 40 p10 f20 c30")
        reply = await self.say("Cake 400 100")
        text = reply.replies[-1][0]
        self.assertIn("Сегодня: 500 / 2000 ккал (осталось 1500).", text)
        self.assertIn("белки не меньше 4 / 100 г (указаны в 1 из 2 записей)", text)
        self.assertNotIn("осталось 96", text)

    async def test_receipt_reports_complete_macro_progress(self) -> None:
        self.database.set_goals(1, Goals(protein=100.0), 2)
        reply = await self.say("Rice 250 40 p10 f20 c30")
        self.assertIn(
            "БЖУ сегодня: белки 4 / 100 г (осталось 96).", reply.replies[-1][0]
        )

    async def test_diary_header_shows_macro_goals(self) -> None:
        self.database.set_goals(1, Goals(2000.0, 100.0, None, None), 2)
        now = self.database.now_epoch()
        self.database.add_entry(1, now, "Rice", 250.0, 40.0, 10.0, 20.0, 30.0)
        reply = await self.say("Дневник")
        self.assertIn("Белки: 4 г / цель 100 г (осталось 96)", reply.replies[-1][0])
        self.assertIn("цель 2000 (осталось 1900)", reply.replies[-1][0])

    async def test_settings_offers_reminders(self) -> None:
        reply = await self.say("Настройки")
        self.assertIs(SETTINGS_KEYBOARD, reply.replies[-1][1])
        labels = [button.text for row in SETTINGS_KEYBOARD.keyboard for button in row]
        self.assertIn("Напоминания", labels)
        panel = await self.say("Напоминания")
        text, markup = panel.replies[-1]
        self.assertIn("Вечернее напоминание: выключено.", text)
        self.assertIn("Итоги недели: выключены.", text)
        self.assertEqual(
            ["notify:reminder:time", "notify:weekly:on"], keyboard_callbacks(markup)
        )

    async def test_reminder_time_flow_sets_and_turns_off(self) -> None:
        query = await self.tap("notify:reminder:time")
        self.assertEqual(
            SessionState.WAIT_REMINDER_TIME, self.database.get_session(1, 10).state
        )
        self.assertIs(REMINDER_TIME_KEYBOARD, query.message.replies[-1][1])

        reply = await self.say("21:30")
        self.assertIn(
            "Вечернее напоминание включено: в 21:30 (UTC)", reply.replies[0][0]
        )
        self.assertIsNone(self.database.get_session(1, 10))
        self.assertEqual(
            21 * 60 + 30, self.database.get_notification_settings(1).reminder_minute
        )

        panel = await self.say("Напоминания")
        self.assertIn("напоминание: в 21:30 (UTC)", panel.replies[-1][0])
        self.assertIn("notify:reminder:off", keyboard_callbacks(panel.replies[-1][1]))

        query = await self.tap("notify:reminder:off")
        self.assertIn("Вечернее напоминание выключено.", query.edits[-1][0])
        self.assertIsNone(self.database.get_notification_settings(1).reminder_minute)

    async def test_reminder_time_rejects_invalid_and_off_disables(self) -> None:
        self.database.set_reminder(1, 20 * 60, 2)
        await self.tap("notify:reminder:time")
        reply = await self.say("25:00")
        self.assertIn("ЧЧ:ММ", reply.replies[-1][0])
        self.assertEqual(
            SessionState.WAIT_REMINDER_TIME, self.database.get_session(1, 10).state
        )
        reply = await self.say("Выключить")
        self.assertEqual("Вечернее напоминание выключено.", reply.replies[0][0])
        self.assertIsNone(self.database.get_notification_settings(1).reminder_minute)

    async def test_weekly_summary_toggle(self) -> None:
        query = await self.tap("notify:weekly:on")
        text, markup = query.edits[-1]
        self.assertIn("Итоги недели включены. Первые придут в пн, ", text)
        self.assertIn("Итоги недели: включены", text)
        self.assertIn("notify:weekly:off", keyboard_callbacks(markup))
        self.assertTrue(self.database.get_notification_settings(1).weekly_summary)

        query = await self.tap("notify:weekly:off")
        self.assertIn("Итоги недели выключены.", query.edits[-1][0])
        self.assertFalse(self.database.get_notification_settings(1).weekly_summary)

    async def test_reminder_buttons_open_the_panel(self) -> None:
        query = await self.tap("menu:reminders")
        self.assertIn("Напоминания", query.message.replies[-1][0])

    async def test_reminder_buttons_wait_for_an_active_input(self) -> None:
        await self.say("Цель")
        query = await self.tap("notify:weekly:on")
        self.assertIn("Сначала завершите текущий ввод", query.message.replies[-1][0])
        self.assertFalse(self.database.get_notification_settings(1).weekly_summary)


class LegacyKeyboardTests(unittest.IsolatedAsyncioTestCase):
    """English buttons still on screen do what their Russian versions do."""

    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.database = Database(Path(self.temporary_directory.name) / "bot.db")
        self.database.initialize()
        self.database.set_timezone(1, "UTC", 1)
        self.context = SimpleNamespace(
            application=SimpleNamespace(bot_data={"database": self.database})
        )

    def tearDown(self) -> None:
        self.temporary_directory.cleanup()

    async def say(self, *texts: str) -> FakeMessage:
        for text in texts:
            update = make_update(text)
            await handle_text(update, self.context)
        return update.effective_message

    def entries(self):
        return self.database.page_entries(1, 0, 4_000_000_000).items

    async def test_menu_buttons_answer_like_the_current_ones(self) -> None:
        self.database.add_entry(1, self.database.now_epoch(), "Rice", 250.0, 40.0)
        for old, label in LEGACY_LABELS.items():
            with self.subTest(label=old):
                answers = []
                for text in (old, label):
                    message = await self.say(text)
                    session = self.database.get_session(1, 10)
                    answers.append(
                        (message.replies, session and session.state, message.documents)
                    )
                    self.database.clear_session(1, 10)
                self.assertEqual(answers[1], answers[0])
        self.assertEqual(1, len(self.entries()))

    async def test_wizard_and_input_buttons(self) -> None:
        await self.say("Add food", "Skip", "Per Serving", "900", "1")
        await self.say("Skip", "Skip", "Skip")
        (entry,) = self.entries()
        self.assertEqual(
            (None, 1.0, 900.0),
            (entry.name, entry.nutrition.servings, entry.nutrition.calories),
        )

        query = FakeQuery(f"recent:use:{entry.entry_id}", FakeMessage())
        await handle_callback(make_update(query=query), self.context)
        await self.say("Same as last time")
        self.assertEqual(2, len(self.entries()))

        self.database.add_favorite(1, "Rice", 250, 10, 20, 30, 2)
        await self.say("Add food", "Rice", "Enter Manually")
        self.assertEqual(
            SessionState.WAIT_CALORIES, self.database.get_session(1, 10).state
        )
        await self.say("Cancel")
        self.assertIsNone(self.database.get_session(1, 10))

        self.database.set_goals(1, Goals(2000.0, 150.0, None, None), 2)
        await self.say("Daily goal", "Remove")
        self.assertEqual(Goals(), self.database.get_goals(1))

        self.database.set_reminder(1, 20 * 60, 2)
        query = FakeQuery("notify:reminder:time", FakeMessage())
        await handle_callback(make_update(query=query), self.context)
        await self.say("Off")
        self.assertIsNone(self.database.get_notification_settings(1).reminder_minute)

    async def test_favorite_decision_of_an_old_session(self) -> None:
        for answer, saved in (("No", 0), ("Yes", 1)):
            with self.subTest(answer=answer):
                self.database.start_session(
                    1,
                    10,
                    SessionState.WAIT_SAVE_FAVORITE,
                    draft_name="Rice",
                    calories_per_100g=250,
                    serving_grams=40,
                )
                await self.say(answer)
                self.assertIsNone(self.database.get_session(1, 10))
                self.assertEqual(saved, len(self.database.page_favorites(1).items))

    async def test_a_button_is_never_saved_as_a_food_name(self) -> None:
        for label in ("Weight", "Вес", "Off", "Главное меню"):
            with self.subTest(label=label):
                message = await self.say("Добавить еду", label)
                self.assertIn("это кнопка", message.replies[-1][0])
                session = self.database.get_session(1, 10)
                self.assertEqual(SessionState.WAIT_FOOD_NAME, session.state)
                self.database.clear_session(1, 10)
        entry = self.database.add_entry(1, self.database.now_epoch(), "Rice", 250, 40)
        query = FakeQuery(f"entry:name:{entry.entry_id}", FakeMessage())
        await handle_callback(make_update(query=query), self.context)
        await self.say("Diary")
        self.assertEqual("Rice", self.database.get_entry(1, entry.entry_id).name)
        await self.say("Дневниковый торт")
        self.assertEqual(
            "Дневниковый торт", self.database.get_entry(1, entry.entry_id).name
        )

    async def test_text_that_only_resembles_a_label_is_a_name(self) -> None:
        await self.say("Добавить еду", "diary")
        self.assertEqual("diary", self.database.get_session(1, 10).draft_name)

    async def test_labels_are_neither_corrections_nor_meals(self) -> None:
        for old, label in LEGACY_LABELS.items():
            self.assertLessEqual({old, label}, _REPLY_KEYBOARD_LABELS)
            self.assertLessEqual({old.casefold(), label.casefold()}, _MENU_WORDS)
        # Natural answers to a proposal's question must stay corrections.
        self.assertTrue(_REPLY_KEYBOARD_LABELS.isdisjoint({"Да", "Нет"}))


class DoubtfulQuickAddTests(NewFeatureTestCase):
    async def test_hint_without_claude_and_nothing_logged(self) -> None:
        update = make_update("творог 5 200 г")
        await handle_text(update, self.context)
        self.assertEqual(0, len(self.entries()))
        ((text, markup),) = update.effective_message.replies
        self.assertIn("творог 121 ккал 200 г", text)
        self.assertIs(MAIN_KEYBOARD, markup)

    async def test_claude_gets_the_text_when_the_user_has_it(self) -> None:
        with patch(
            "kcaloriebot.bot._propose_from_words", AsyncMock(return_value=True)
        ) as propose:
            update = make_update("творог 5 200 г")
            await handle_text(update, self.context)
        self.assertEqual("творог 5 200 г", propose.await_args.args[2])
        self.assertEqual([], update.effective_message.replies)
        self.assertEqual(0, len(self.entries()))

    async def test_add_command_explains_instead_of_logging(self) -> None:
        update = make_update("/add творог 5 200 г")
        await add_command(update, self.context)
        self.assertEqual(0, len(self.entries()))
        self.assertIn("творог 121 ккал", update.effective_message.replies[-1][0])
        update = make_update("/add творог")
        await add_command(update, self.context)
        self.assertEqual(QUICK_ADD_USAGE, update.effective_message.replies[-1][0])

    async def test_explicit_low_calories_and_zero_are_logged(self) -> None:
        for text in ("чай 5 ккал 200 г", "кола zero 0 330"):
            await handle_text(make_update(text), self.context)
        self.assertEqual(
            {10.0, 0.0}, {entry.nutrition.calories for entry in self.entries()}
        )


class OtherDayReceiptTests(NewFeatureTestCase):
    async def test_receipt_names_the_day_unless_it_is_today(self) -> None:
        now = datetime.now(timezone.utc)
        self.database.add_entry(1, int(now.timestamp()), "Today", 100, 700)
        for days_ago, named in ((1, "вчера, "), (3, "")):
            with self.subTest(days_ago=days_ago):
                sent = now - timedelta(days=days_ago)
                self.database.add_entry(1, int(sent.timestamp()), "Soup", 100, 200)
                update = make_update("Rice 250 40", date=sent)
                await handle_text(update, self.context)
                text = update.effective_message.replies[-1][0]
                day = day_text(sent.date(), now.date())
                self.assertIn(
                    f"День: {named}{day}. Итого за этот день: 300 ккал.", text
                )
                self.assertNotIn("Сегодня", text)
        update = make_update("Rice 250 40", date=now)
        await handle_text(update, self.context)
        self.assertIn("Сегодня: 800 ккал.", update.effective_message.replies[-1][0])


class CommandMenuTests(NewFeatureTestCase):
    async def start(self, bot: Any, **bot_data: Any) -> SimpleNamespace:
        application = SimpleNamespace(
            bot=bot, bot_data={"database": self.database, **bot_data}
        )
        await _start_background_work(application)
        self.assertIn("notifier_task", application.bot_data)
        await stop_notifier(application)
        return application

    async def test_commands_and_admin_scope(self) -> None:
        bot = SimpleNamespace(set_my_commands=AsyncMock())
        await self.start(bot)
        (call,) = bot.set_my_commands.await_args_list
        everyone = [command.command for command in call.args[0]]
        self.assertEqual(
            ["start", "add", "weight", "health", "updatetimezone", "cancel"], everyone
        )
        self.assertEqual({}, call.kwargs)
        for command in call.args[0]:
            self.assertRegex(command.description, "[А-Яа-я]")

        bot.set_my_commands.reset_mock()
        await self.start(bot, miniapp_url="https://example.com/", admin_user_id=77)
        default, admin = bot.set_my_commands.await_args_list
        names = [command.command for command in default.args[0]]
        self.assertIn("app", names)
        self.assertNotIn("users", names)
        self.assertEqual(
            [*names, "users"], [command.command for command in admin.args[0]]
        )
        self.assertEqual(BotCommandScopeChat(77), admin.kwargs["scope"])

    async def test_telegram_failure_is_logged_and_startup_goes_on(self) -> None:
        bot = SimpleNamespace(
            set_my_commands=AsyncMock(side_effect=NetworkError("down"))
        )
        with self.assertLogs("kcaloriebot.bot", "WARNING") as logs:
            await self.start(bot, admin_user_id=77)
        self.assertEqual(2, bot.set_my_commands.await_count)
        self.assertEqual(2, len(logs.records))


if __name__ == "__main__":
    unittest.main()
