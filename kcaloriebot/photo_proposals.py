"""Recognition results (from photos or a text description) waiting for the
owner to confirm them.

Proposals live only in memory: the feature has a single user, and a proposal
lost on restart is answered with a request to send the photo or text again.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Optional

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from .domain import (
    FoodEntry,
    NutritionTotals,
    WeightRecord,
    local_date,
    local_datetime,
    scale_per_100,
    scale_per_serving,
)
from .photo_ai import (
    GRAMS_ESTIMATE,
    NUTRITION_ESTIMATE,
    FoodGuess,
    OwnerFood,
    PhotoAnalysis,
    PhotoImage,
)
from .render import kg_text, named_day, number, short

# Long enough to confirm a meal photo later in the day; the caps bound the
# image bytes held for corrections (an album keeps all of its photos).
PROPOSAL_TTL_SECONDS = 24 * 60 * 60
MAX_PROPOSALS = 20
MAX_STORED_IMAGE_BYTES = 100 * 1024 * 1024
# Telegram shows a callback alert of at most 200 characters.
MAX_ALERT_CHARS = 200

OPEN = "open"
SAVED = "saved"
CANCELLED = "cancelled"

CORRECTION_HINT = (
    "Чтобы исправить, ответьте на это сообщение, например: «гречки было 150 г»."
)


@dataclass
class PhotoProposal:
    # The owner's photo message ID (the first one of an album), or his text
    # message ID for a description: unique in the chat and never reused, so a
    # button left over from before a restart cannot hit a newer proposal.
    key: int
    user_id: int
    chat_id: int
    # No images for a text description; ``caption`` is then the description.
    images: tuple[PhotoImage, ...]
    caption: Optional[str]
    # When it is logged: the time his words name, else when he sent it.
    eaten_at_utc: int
    analysis: PhotoAnalysis
    # The owner's foods the analysis was given; corrections reuse the same
    # list so its numbering stays valid.
    owner_foods: tuple[OwnerFood, ...] = ()
    # The owner's messages it answers (every photo of an album), so a reply to
    # any of them finds the proposal.
    photo_ids: frozenset[int] = frozenset()
    # The bot message currently showing this proposal.
    message: Any = None
    created_at: float = 0.0
    corrections: list[str] = field(default_factory=list)
    message_ids: set[int] = field(default_factory=set)
    state: str = OPEN
    # A correction is being analyzed; saving now would save the old numbers.
    busy: bool = False
    # Proposed from a text description rather than photos; it changes only
    # the wording of the bot's messages.
    from_text: bool = False
    # When he sent the photo or description; with the timezone it tells
    # whether the time of the meal is worth pointing out.
    sent_at_utc: Optional[int] = None
    timezone_name: Optional[str] = None

    def meal_time(self, now_utc: int) -> str:
        """The time it will be logged at, or "" when that is when he sent it."""
        if (
            self.timezone_name is None
            or self.sent_at_utc is None
            or self.eaten_at_utc // 60 == self.sent_at_utc // 60
        ):
            return ""
        local = local_datetime(self.eaten_at_utc, self.timezone_name)
        day = named_day(local.date(), local_date(now_utc, self.timezone_name))
        return f"{day}, {local:%H:%M}"

    def show_in(self, message: Any) -> None:
        self.message = message
        message_id = getattr(message, "message_id", None)
        if message_id is not None:
            self.message_ids.add(message_id)

    def close(self, state: str) -> None:
        """Finish with it for good; a save that may still fail only sets state."""
        self.state = state
        self.busy = False
        self.images = ()

    @property
    def image_bytes(self) -> int:
        return sum(len(image.data) for image in self.images)


class PhotoProposalStore:
    def __init__(
        self,
        clock: Callable[[], float] = time.monotonic,
        ttl_seconds: float = PROPOSAL_TTL_SECONDS,
        limit: int = MAX_PROPOSALS,
        max_image_bytes: int = MAX_STORED_IMAGE_BYTES,
    ) -> None:
        self._clock = clock
        self._ttl = ttl_seconds
        self._limit = limit
        self._max_image_bytes = max_image_bytes
        self._items: dict[int, PhotoProposal] = {}

    def add(self, proposal: PhotoProposal) -> None:
        proposal.created_at = self._clock()
        self._items.pop(proposal.key, None)
        self._items[proposal.key] = proposal
        self._prune()

    def get(self, key: int, user_id: int, chat_id: int) -> Optional[PhotoProposal]:
        self._prune()
        proposal = self._items.get(key)
        if proposal is None or (proposal.user_id, proposal.chat_id) != (
            user_id,
            chat_id,
        ):
            return None
        return proposal

    def find_by_message(
        self, user_id: int, chat_id: int, message_id: int
    ) -> Optional[PhotoProposal]:
        self._prune()
        return next(
            (
                proposal
                for proposal in self._items.values()
                # A reply to the photo itself counts as well as one to the proposal.
                if (
                    message_id == proposal.key
                    or message_id in proposal.photo_ids
                    or message_id in proposal.message_ids
                )
                and (proposal.user_id, proposal.chat_id) == (user_id, chat_id)
            ),
            None,
        )

    def is_current(self, proposal: PhotoProposal) -> bool:
        return self._items.get(proposal.key) is proposal and proposal.state == OPEN

    def _prune(self) -> None:
        cutoff = self._clock() - self._ttl
        for key in [k for k, p in self._items.items() if p.created_at < cutoff]:
            del self._items[key]
        while len(self._items) > self._limit or (
            len(self._items) > 1
            and sum(p.image_bytes for p in self._items.values()) > self._max_image_bytes
        ):
            del self._items[next(iter(self._items))]


def has_proposal_buttons(message: Any) -> bool:
    """True for a bot message that showed proposal buttons (even an old one)."""
    markup = getattr(message, "reply_markup", None)
    rows = getattr(markup, "inline_keyboard", None) or ()
    return any(
        str(getattr(button, "callback_data", "") or "").startswith(
            ("photo:save:", "photo:cancel:")
        )
        for row in rows
        for button in row
    )


def _grams(value: Optional[float]) -> str:
    return "—" if value is None else f"{value:.0f}"


def _macros(
    protein: Optional[float], fat: Optional[float], carbs: Optional[float]
) -> str:
    return f"Б {_grams(protein)} · Ж {_grams(fat)} · У {_grams(carbs)}"


def _estimate_note(food: FoodGuess) -> str:
    """Point out what was judged by eye: those are the numbers worth checking."""
    parts = []
    if food.grams_source == GRAMS_ESTIMATE and food.servings is None:
        if food.grams_range is not None:
            low, _, high = food.grams_range
            parts.append(f"вес {number(low)}–{number(high)} г")
        else:
            parts.append("вес")
    if food.nutrition_source == NUTRITION_ESTIMATE:
        parts.append("калорийность")
    return f" · на глаз: {' и '.join(parts)}" if parts else ""


def _amount(nutrition: NutritionTotals) -> str:
    if nutrition.servings is None:
        return f"{number(nutrition.grams or 0)} г"
    servings = f"{number(nutrition.servings)} порц."
    if nutrition.grams is None:
        return servings
    return f"{servings} ({number(nutrition.grams)} г)"


def _serving_totals(food: FoodGuess) -> NutritionTotals:
    assert food.servings is not None
    totals = scale_per_serving(
        food.calories_per_100g,
        food.servings,
        food.protein_per_100g,
        food.fat_per_100g,
        food.carbs_per_100g,
    )
    # ``grams`` is already the total weight eaten, not the weight of a serving.
    return NutritionTotals(
        totals.calories,
        food.grams,
        totals.protein,
        totals.fat,
        totals.carbs,
        totals.servings,
    )


def food_totals(food: FoodGuess) -> Optional[NutritionTotals]:
    """What is shown and logged for one food; None while its weight is unknown."""
    if food.servings is not None:
        return _serving_totals(food)
    if food.grams is None:
        return None
    return scale_per_100(
        food.calories_per_100g,
        food.grams,
        food.protein_per_100g,
        food.fat_per_100g,
        food.carbs_per_100g,
    )


def _food_line(food: FoodGuess) -> tuple[str, Optional[NutritionTotals]]:
    note = _estimate_note(food)
    totals = food_totals(food)
    if totals is None:
        return (
            f"• {food.name} — вес не указан · "
            f"{food.calories_per_100g:.0f} ккал на 100 г{note}",
            None,
        )
    line = f"• {food.name} — {_amount(totals)} · {totals.calories:.0f} ккал"
    if (totals.protein, totals.fat, totals.carbs) != (None, None, None):
        line += f" · {_macros(totals.protein, totals.fat, totals.carbs)}"
    return line + note, totals


def _sum(values: Iterable[Optional[float]]) -> Optional[float]:
    values = list(values)
    return None if any(value is None for value in values) else sum(values)


def _names(names: Iterable[str]) -> str:
    return ", ".join(f"«{short(name, 40)}»" for name in names)


def proposal_text(
    analysis: PhotoAnalysis, prefix: str = "", meal_time: str = ""
) -> str:
    lines = [prefix] if prefix else []
    if analysis.comment:
        lines.append(analysis.comment)
    if lines:
        lines.append("")
    foods = [_food_line(food) for food in analysis.foods]
    lines.extend(line for line, _ in foods)
    totals = [total for _, total in foods if total is not None]
    missing = analysis.missing_weight
    if totals:
        total_line = (
            f"Итого{' без продуктов без веса' if missing else ''}: "
            f"{sum(total.calories for total in totals):.0f} ккал"
        )
        macros = tuple(
            _sum(getattr(total, name) for total in totals)
            for name in ("protein", "fat", "carbs")
        )
        if macros != (None, None, None):
            total_line += f" · {_macros(*macros)}"
        lines.append(total_line)
    if analysis.weight_kg is not None:
        lines.append(f"Вес на весах: {kg_text(analysis.weight_kg)}")
    if meal_time:
        lines.append(f"Время: {meal_time}")
    if missing:
        lines.extend(
            [
                "",
                f"Сколько грамм съели: {_names(missing)}? Без веса не записать — "
                "ответьте на это сообщение, например «120 г».",
            ]
        )
    if analysis.question:
        lines.extend(
            [
                "",
                f"Вопрос: {analysis.question}",
                "Можно ответить на это сообщение — или записать как есть.",
            ]
        )
    lines.extend(["", f"Записать в дневник? {CORRECTION_HINT}"])
    return "\n".join(lines)


def missing_weight_alert(names: Iterable[str]) -> str:
    """Why «Записать» did nothing; fits Telegram's callback alert."""
    head = "Не указан вес: "
    tail = (
        ". Ответьте на предложение, сколько грамм съели, или попросите убрать продукт."
    )
    return head + short(_names(names), MAX_ALERT_CHARS - len(head) - len(tail)) + tail


def proposal_keyboard(key: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("Записать", callback_data=f"photo:save:{key}"),
                InlineKeyboardButton("Отмена", callback_data=f"photo:cancel:{key}"),
            ]
        ]
    )


def saved_text(
    entries: Iterable[FoodEntry], weight: Optional[WeightRecord], progress: str
) -> str:
    entries = list(entries)
    lines = []
    if entries:
        total = sum(entry.nutrition.calories for entry in entries)
        lines.append(f"Записано в дневник — {total:.0f} ккал:")
        lines.extend(
            f"• {entry.name or 'Еда'} — {_amount(entry.nutrition)} · "
            f"{entry.nutrition.calories:.0f} ккал"
            for entry in entries
        )
    if weight is not None:
        lines.append(f"Вес записан: {kg_text(weight.weight_kg)}")
    if progress:
        lines.append(progress)
    return "\n".join(lines)


def saved_keyboard(
    entries: Iterable[FoodEntry], weight: Optional[WeightRecord], issued_at: int
) -> InlineKeyboardMarkup:
    """Open each saved item (to edit it) or remove it.

    «Убрать» deletes one item and keeps the summary with the rest; the rows
    themselves record what the summary holds (see saved_items), so this keeps
    working after a restart has dropped the in-memory proposal.
    """
    rows = [
        [
            InlineKeyboardButton(
                f"{short(entry.name or 'Еда', 24)} · {entry.nutrition.calories:.0f} ккал",
                callback_data=f"entry:view:{entry.entry_id}:0",
            ),
            InlineKeyboardButton(
                "Убрать",
                callback_data=f"photo:drop:{entry.entry_id}:{issued_at}",
            ),
        ]
        for entry in entries
    ]
    if weight is not None:
        rows.append(
            [
                InlineKeyboardButton(
                    f"Вес {kg_text(weight.weight_kg)}",
                    callback_data=f"weight:view:{weight.weight_id}",
                ),
                InlineKeyboardButton(
                    "Убрать", callback_data=f"photo:unweigh:{weight.weight_id}"
                ),
            ]
        )
    return InlineKeyboardMarkup(rows)


def saved_items(message: Any) -> tuple[list[int], Optional[int], Optional[int]]:
    """What a saved summary lists, read back from its «Убрать» buttons.

    Returns the entry ids in order, the weight id, and the time the summary
    was issued (None when it lists no entries).
    """
    markup = getattr(message, "reply_markup", None)
    entry_ids: list[int] = []
    weight_id: Optional[int] = None
    issued_at: Optional[int] = None
    for row in getattr(markup, "inline_keyboard", None) or ():
        for button in row:
            parts = str(getattr(button, "callback_data", "") or "").split(":")
            if parts[:2] == ["photo", "drop"] and len(parts) == 4:
                if parts[2].isdigit() and parts[3].isdigit():
                    entry_ids.append(int(parts[2]))
                    issued_at = int(parts[3])
            elif parts[:2] == ["photo", "unweigh"] and len(parts) == 3:
                if parts[2].isdigit():
                    weight_id = int(parts[2])
    return entry_ids, weight_id, issued_at
