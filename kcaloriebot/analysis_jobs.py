"""Background food analyses for the Mini App.

An analysis takes from seconds to minutes, longer than a reverse proxy keeps a
request open, so the page starts a job and polls it. Jobs, photos included,
live only in this process's memory: nothing is written to disk, and a restart
forgets them.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import json
import logging
import secrets
import time
import traceback
from collections import OrderedDict
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable, Iterator, Optional, Sequence

from .domain import StateConflict, ValidationError, local_date, local_datetime
from .photo_ai import (
    GRAMS_ESTIMATE,
    MAX_IMAGE_BYTES,
    MAX_IMAGES_PER_REQUEST,
    MAX_REQUEST_IMAGE_BYTES,
    FoodGuess,
    OwnerFood,
    PhotoAnalysis,
    PhotoAnalyzer,
    PhotoImage,
    PhotoUnavailable,
)
from .web_store import INVALID_INPUT, entry_time

LOGGER = logging.getLogger(__name__)

MAX_TEXT_CHARS = 500
MAX_CORRECTIONS = 20
# Base64 adds a third; the rest is the text and the JSON around the photos.
MAX_BODY_BYTES = (MAX_REQUEST_IMAGE_BYTES + 2) // 3 * 4 + 65536

PENDING, READY, FAILED = "pending", "ready", "failed"
FAILED_TEXT = "Не удалось распознать еду. Попробуйте ещё раз или добавьте её вручную."
CORRECTION_FAILED_TEXT = (
    "Не удалось применить исправление. Прежний результат сохранён — "
    "попробуйте ещё раз или исправьте вручную."
)


class AnalysisBusy(Exception):
    """Too many analyses are running, or their photos fill the memory limit."""


@dataclass(frozen=True)
class AnalysisRequest:
    text: Optional[str]
    images: tuple[PhotoImage, ...]
    # The diary time chosen on the page, local "YYYY-MM-DDTHH:MM".
    eaten_at: Optional[str]
    # Identifies the content, so a retried request is told from a changed one.
    digest: str


@dataclass(eq=False)
class AnalysisJob:
    job_id: str
    user_id: int
    request: AnalysisRequest
    timezone: str
    # Corrections reuse the same list, so its numbering stays valid.
    owner_foods: tuple[OwnerFood, ...]
    updated_at: float
    status: str = PENDING
    error: Optional[str] = None
    # The latest good result; a failed correction leaves it in place.
    analysis: Optional[PhotoAnalysis] = None
    corrections: list[str] = field(default_factory=list)
    task: Optional[asyncio.Task] = None

    @property
    def size(self) -> int:
        return sum(len(image.data) for image in self.request.images)


def media_type(data: bytes) -> Optional[str]:
    """The image type by its signature; the declared one is only a claim."""
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def clean_text(value: Any) -> str:
    if not isinstance(value, str):
        raise ValidationError(INVALID_INPUT)
    text = value.strip()
    if len(text) > MAX_TEXT_CHARS:
        raise ValidationError(f"Описание длиннее {MAX_TEXT_CHARS} символов.")
    return text


def _image(item: Any, number: int) -> PhotoImage:
    if (
        not isinstance(item, dict)
        or set(item) != {"media_type", "data"}
        or not all(isinstance(value, str) for value in item.values())
    ):
        raise ValidationError(INVALID_INPUT)
    too_large = f"Фото {number} больше {MAX_IMAGE_BYTES // 2**20} МБ."
    # Checked before decoding, which would copy an oversized photo first.
    if len(item["data"]) > (MAX_IMAGE_BYTES + 2) // 3 * 4:
        raise ValidationError(too_large)
    try:
        data = base64.b64decode(item["data"], validate=True)
    except (binascii.Error, ValueError):
        raise ValidationError(f"Фото {number} повреждено.") from None
    if len(data) > MAX_IMAGE_BYTES:
        raise ValidationError(too_large)
    kind = media_type(data)
    if kind is None:
        raise ValidationError(f"Фото {number}: подходят только JPEG, PNG, WebP и GIF.")
    return PhotoImage(data, kind)


def parse_request(data: dict, zone: str, now: int) -> AnalysisRequest:
    """Validate the body of POST /api/analysis; decoding takes a while, so call
    it outside the event loop."""
    if set(data) - {"text", "images", "eaten_at"}:
        raise ValidationError(INVALID_INPUT)
    text = None if data.get("text") is None else clean_text(data["text"]) or None
    raw = data.get("images")
    if raw is None:
        raw = []
    if not isinstance(raw, list):
        raise ValidationError(INVALID_INPUT)
    if len(raw) > MAX_IMAGES_PER_REQUEST:
        raise ValidationError(f"Не больше {MAX_IMAGES_PER_REQUEST} фото за один раз.")
    images = tuple(_image(item, number) for number, item in enumerate(raw, 1))
    if sum(len(image.data) for image in images) > MAX_REQUEST_IMAGE_BYTES:
        raise ValidationError(
            f"Фото вместе больше {MAX_REQUEST_IMAGE_BYTES // 2**20} МБ. "
            "Отправьте меньше фото."
        )
    if not images and text is None:
        raise ValidationError("Добавьте фото или опишите, что вы съели.")
    eaten_at = data.get("eaten_at")
    if eaten_at is not None:
        entry_time(eaten_at, zone, now)
    digest = request_digest(
        "create",
        text,
        eaten_at,
        [hashlib.sha256(image.data).hexdigest() for image in images],
    )
    return AnalysisRequest(text, images, eaten_at, digest)


def request_digest(*parts: Any) -> str:
    return hashlib.sha256(json.dumps(parts).encode()).hexdigest()


def meal_time(
    said: Optional[str], chosen: Optional[str], zone: str, now: int
) -> Optional[str]:
    """When the meal was eaten: by the user's words, else as chosen on the page.

    The words are read relative to the present. "На завтрак" written while an
    earlier day is open means that day's breakfast, so a time of day without
    another day moves to the open one; "вчера" keeps its own day.
    """
    if said is not None:
        if chosen is not None:
            today = local_date(now, zone).isoformat()
            chosen_day = chosen[:10]
            if said[:10] == today != chosen_day:
                said = chosen_day + said[10:]
        try:
            entry_time(said, zone, now)
        except ValidationError:
            said = None
    return said if said is not None else chosen


def _food(food: FoodGuess) -> dict:
    serving = food.servings is not None
    # ``grams`` is the total weight eaten, already adjusted when judged by eye.
    return {
        "name": food.name,
        "unit": "serving" if serving else "100g",
        "values": {
            "calories": food.calories_per_100g,
            "protein": food.protein_per_100g,
            "fat": food.fat_per_100g,
            "carbs": food.carbs_per_100g,
        },
        "amount": food.servings if serving else food.grams,
        "serving_grams": food.grams / food.servings
        if serving and food.grams is not None
        else None,
        "nutrition_source": food.nutrition_source,
        "weight_estimated": not serving and food.grams_source == GRAMS_ESTIMATE,
        "grams_range": None if food.grams_range is None else list(food.grams_range),
    }


def job_data(job: AnalysisJob, now: int) -> dict:
    result = None
    if job.analysis is not None:
        result = {
            "foods": [_food(food) for food in job.analysis.foods],
            "weight_kg": job.analysis.weight_kg,
            "comment": job.analysis.comment,
            "question": job.analysis.question,
            "eaten_at": meal_time(
                job.analysis.eaten_at, job.request.eaten_at, job.timezone, now
            ),
        }
    return {"status": job.status, "error": job.error, "result": result}


class AnalysisJobs:
    """Every job of this process; each is visible to its owner only."""

    def __init__(
        self,
        analyzer: PhotoAnalyzer,
        *,
        clock: Callable[[], float] = time.monotonic,
        now_epoch: Callable[[], int] = lambda: int(time.time()),
        ttl_seconds: float = 3600.0,
        timeout_seconds: float = 600.0,
        running_per_user: int = 2,
        running_total: int = 6,
        stored_per_user: int = 10,
        stored_total: int = 50,
        max_bytes: int = 100 * 1024 * 1024,
    ) -> None:
        self.analyzer = analyzer
        self.clock, self.now_epoch = clock, now_epoch
        self.ttl, self.timeout = ttl_seconds, timeout_seconds
        self.running_per_user, self.running_total = running_per_user, running_total
        self.stored_per_user, self.stored_total = stored_per_user, stored_total
        self.max_bytes = max_bytes
        # Least recently changed first.
        self.jobs: OrderedDict[str, AnalysisJob] = OrderedDict()
        # Request keys outlive a deleted job: its late retry must not be paid.
        self.keys: OrderedDict[tuple[int, str], tuple[str, str, float]] = OrderedDict()
        self.uploads: dict[int, int] = {}

    # --- limits ------------------------------------------------------------

    def _running(self, user_id: Optional[int] = None) -> int:
        """Analyses in progress and bodies being received, which become ones."""
        jobs = sum(
            job.status == PENDING and user_id in (None, job.user_id)
            for job in self.jobs.values()
        )
        if user_id is None:
            return jobs + sum(self.uploads.values())
        return jobs + self.uploads.get(user_id, 0)

    def _check_running(self, user_id: int) -> None:
        if (
            self._running(user_id) >= self.running_per_user
            or self._running() >= self.running_total
        ):
            raise AnalysisBusy

    @contextmanager
    def receiving(self, user_id: int, key: str) -> Iterator[None]:
        """Hold a place while a large body is read into memory."""
        self.prune()
        # The retry of a request that is already running needs no new place,
        # but its body still has to be compared with the first one.
        if (user_id, key) not in self.keys:
            self._check_running(user_id)
        elif self.uploads.get(user_id, 0) >= self.running_per_user:
            raise AnalysisBusy
        self.uploads[user_id] = self.uploads.get(user_id, 0) + 1
        try:
            yield
        finally:
            self.uploads[user_id] -= 1
            if not self.uploads[user_id]:
                del self.uploads[user_id]

    def prune(self) -> None:
        now = self.clock()
        for job_id, job in list(self.jobs.items()):
            if job.status != PENDING and job.updated_at <= now - self.ttl:
                del self.jobs[job_id]
        for key, (_digest, job_id, created) in list(self.keys.items()):
            if created <= now - self.ttl and job_id not in self.jobs:
                del self.keys[key]

    def _make_room(self, user_id: int, size: int) -> None:
        """Forget the oldest finished jobs until one more of ``size`` fits."""

        def drop(owner: Optional[int]) -> bool:
            for job_id, job in self.jobs.items():
                if job.status != PENDING and owner in (None, job.user_id):
                    del self.jobs[job_id]
                    return True
            return False

        while sum(job.user_id == user_id for job in self.jobs.values()) >= (
            self.stored_per_user
        ):
            if not drop(user_id):
                raise AnalysisBusy
        while (
            len(self.jobs) >= self.stored_total
            or sum(job.size for job in self.jobs.values()) + size > self.max_bytes
        ):
            if not drop(None):
                raise AnalysisBusy

    # --- operations --------------------------------------------------------

    def replayed(self, user_id: int, key: str, digest: str) -> Optional[str]:
        """The job an earlier request with this key started, if any."""
        found = self.keys.get((user_id, key))
        if found is None:
            return None
        if found[0] != digest:
            raise StateConflict("Этот ключ уже использован для другого запроса.")
        return found[1]

    def create(
        self,
        user_id: int,
        key: str,
        request: AnalysisRequest,
        timezone: str,
        owner_foods: Sequence[OwnerFood] = (),
    ) -> str:
        """Start an analysis, or return the one this key already started.

        There is no await here, so of two concurrent retries only the first
        starts anything.
        """
        self.prune()
        existing = self.replayed(user_id, key, request.digest)
        if existing is not None:
            return existing
        self._check_running(user_id)
        job = AnalysisJob(
            secrets.token_urlsafe(18),
            user_id,
            request,
            timezone,
            tuple(owner_foods),
            self.clock(),
        )
        self._make_room(user_id, job.size)
        self.jobs[job.job_id] = job
        self._remember(user_id, key, request.digest, job.job_id)
        self._start(job, ())
        return job.job_id

    def get(self, user_id: int, job_id: str) -> Optional[AnalysisJob]:
        self.prune()
        job = self.jobs.get(job_id)
        return job if job is not None and job.user_id == user_id else None

    def correct(self, user_id: int, key: str, job: AnalysisJob, text: str) -> None:
        """Analyze again with the user's reply; the job is pending meanwhile."""
        digest = request_digest("correct", job.job_id, text)
        if self.replayed(user_id, key, digest) is not None:
            return
        if job.status == PENDING:
            raise StateConflict("Дождитесь окончания распознавания.")
        if job.analysis is None:
            raise StateConflict("Исправлять нечего: отправьте описание или фото снова.")
        if len(job.corrections) >= MAX_CORRECTIONS:
            raise ValidationError(
                "Слишком много исправлений. Поправьте значения вручную."
            )
        self._check_running(user_id)
        self._remember(user_id, key, digest, job.job_id)
        self._start(job, (*job.corrections, text))

    def forget(self, job: AnalysisJob) -> None:
        self.jobs.pop(job.job_id, None)
        if job.task is not None:
            job.task.cancel()

    async def close(self) -> None:
        """Cancel everything on shutdown."""
        tasks = [job.task for job in self.jobs.values() if job.task is not None]
        self.jobs.clear()
        self.keys.clear()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    def _remember(self, user_id: int, key: str, digest: str, job_id: str) -> None:
        self.keys[user_id, key] = (digest, job_id, self.clock())

    def _start(self, job: AnalysisJob, corrections: tuple[str, ...]) -> None:
        job.status, job.error = PENDING, None
        job.updated_at = self.clock()
        self.jobs.move_to_end(job.job_id)
        job.task = asyncio.create_task(self._run(job, corrections))

    async def _run(self, job: AnalysisJob, corrections: tuple[str, ...]) -> None:
        analysis = None
        try:
            analysis = await asyncio.wait_for(
                self.analyzer.analyze(
                    job.request.images,
                    job.request.text,
                    owner_foods=job.owner_foods,
                    previous=job.analysis if corrections else None,
                    corrections=corrections,
                    local_now=self._local_now(job),
                ),
                self.timeout,
            )
        except (PhotoUnavailable, asyncio.TimeoutError) as exc:
            LOGGER.warning("Food analysis failed: %s", type(exc).__name__)
        except Exception as exc:
            # A bug. Its message could quote what the user sent, so only the
            # type and the place are logged.
            LOGGER.error(
                "Food analysis failed: %s\n%s",
                type(exc).__name__,
                "".join(traceback.format_tb(exc.__traceback__)),
            )
        if analysis is not None:
            job.analysis = analysis
            job.corrections = list(corrections)
            job.status = READY
        elif job.analysis is not None:
            # A failed correction: the earlier result is still good to save, so
            # the job stays ready and only says that nothing was changed.
            job.status, job.error = READY, CORRECTION_FAILED_TEXT
        else:
            job.status, job.error = FAILED, FAILED_TEXT
        job.updated_at = self.clock()
        if job.job_id in self.jobs:
            self.jobs.move_to_end(job.job_id)
            # Photos must not stay in memory just because nobody asks again.
            asyncio.get_running_loop().call_later(self.ttl + 1, self.prune)

    def _local_now(self, job: AnalysisJob) -> datetime:
        return local_datetime(self.now_epoch(), job.timezone)
