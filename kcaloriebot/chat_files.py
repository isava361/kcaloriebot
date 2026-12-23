"""Send the diary as CSV files to the user's own chat with the bot.

A Mini App cannot save files on every Telegram client, so the web server hands
them over through the Bot API, like the bot's own /export.
"""

from __future__ import annotations

import asyncio
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Awaitable, Callable

from .database import Database
from .domain import ValidationError, local_date
from .export import food_csv, weight_csv

API_URL = "https://api.telegram.org/bot{}/sendDocument"


@dataclass(frozen=True)
class ChatFile:
    kind: str
    filename: str
    data: bytes
    caption: str


# Sends one file to a chat, or raises ChatUnavailable or SendFailed.
SendFile = Callable[[int, ChatFile], Awaitable[None]]


class ChatUnavailable(Exception):
    """The bot may not write to the user: blocked, or never started."""


class SendFailed(Exception):
    """Telegram failed or did not answer. Never carries the request URL."""


class ExportBusy(Exception):
    """The user asked for too many exports in a short time."""


class TelegramFiles:
    """Bot API sender with its own aiohttp session, opened on first use."""

    def __init__(self, token: str, url: str = API_URL):
        self._url = url.format(token)
        self.session = None

    async def __call__(self, chat_id: int, file: ChatFile) -> None:
        from aiohttp import ClientError, ClientSession, ClientTimeout, FormData

        if self.session is None:
            self.session = ClientSession(timeout=ClientTimeout(total=60))
        form = FormData()
        form.add_field("chat_id", str(chat_id))
        form.add_field("caption", file.caption)
        form.add_field(
            "document", file.data, filename=file.filename, content_type="text/csv"
        )
        try:
            async with self.session.post(self._url, data=form) as response:
                status = response.status
                answer = await response.json(content_type=None)
        except (ClientError, asyncio.TimeoutError, OSError, ValueError) as exc:
            # The exception can hold the URL and with it the bot token, so
            # neither its text nor the exception itself may travel further.
            failure = type(exc).__name__
        else:
            if status == 200 and isinstance(answer, dict) and answer.get("ok") is True:
                return
            text = answer.get("description") if isinstance(answer, dict) else None
            if status == 403 or (
                status == 400 and "chat not found" in str(text).casefold()
            ):
                raise ChatUnavailable
            failure = f"HTTP {status}"
        raise SendFailed(failure)

    async def close(self) -> None:
        if self.session is not None:
            await self.session.close()
            self.session = None


def export_files(database: Database, user_id: int) -> list[ChatFile]:
    """The user's whole history as the files to send; empty when there is none."""
    zone = database.get_timezone(user_id)
    if zone is None:
        raise ValidationError("Сначала укажите часовой пояс.")
    entries = database.export_entries(user_id)
    weights = database.all_weights(user_id)
    stamp = local_date(database.now_epoch(), zone).isoformat()
    files = []
    if entries:
        files.append(
            ChatFile(
                "food",
                f"food-all-{stamp}.csv",
                food_csv(entries, zone),
                f"Дневник питания, записей: {len(entries)}. Часовой пояс: {zone}.",
            )
        )
    if weights:
        files.append(
            ChatFile(
                "weight",
                f"weight-all-{stamp}.csv",
                weight_csv(weights, zone),
                f"Вес, измерений: {len(weights)}.",
            )
        )
    return files


class Exporter:
    """Runs exports: rate limited per user, and once per request key."""

    def __init__(
        self,
        database: Database,
        send: SendFile,
        *,
        clock: Callable[[], float] = time.monotonic,
        limit: int = 3,
        period: float = 600.0,
    ):
        self.database, self.send, self.clock = database, send, clock
        self.limit, self.period = limit, period
        self.runs: OrderedDict[tuple[int, str], tuple[float, asyncio.Task]] = (
            OrderedDict()
        )

    async def run(self, user_id: int, key: str) -> list[str]:
        """Send the files; a retry with the same key waits for the first try
        instead of sending them again."""
        now = self.clock()
        for old in [
            old
            for old, (started, task) in self.runs.items()
            if started <= now - self.period and task.done()
        ]:
            del self.runs[old]
        found = self.runs.get((user_id, key))
        if found is None:
            mine = [
                task for (owner, _), (_, task) in self.runs.items() if owner == user_id
            ]
            if len(mine) >= self.limit or not all(task.done() for task in mine):
                raise ExportBusy
            task = asyncio.create_task(self._export(user_id))
            self.runs[user_id, key] = (now, task)
        else:
            task = found[1]
        # The page may give up and retry while the files are still being sent.
        return await asyncio.shield(task)

    async def _export(self, user_id: int) -> list[str]:
        files = await asyncio.to_thread(export_files, self.database, user_id)
        for file in files:
            await self.send(user_id, file)
        return [file.kind for file in files]

    async def close(self) -> None:
        tasks = [task for _, task in self.runs.values()]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
