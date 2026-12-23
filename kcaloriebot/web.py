"""Optional Mini App server: install with pip install -e '.[miniapp]'."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import hmac
import json
import logging
import re
import time
from dataclasses import asdict
from datetime import date
from pathlib import Path
from urllib.parse import parse_qsl

from aiohttp import web

from .analysis_jobs import (
    MAX_BODY_BYTES,
    AnalysisBusy,
    AnalysisJob,
    AnalysisJobs,
    AnalysisRequest,
    clean_text,
    job_data,
    parse_request,
)
from .chat_files import (
    ChatUnavailable,
    ExportBusy,
    Exporter,
    SendFailed,
    SendFile,
    TelegramFiles,
)
from .config import Settings, load_settings
from .database import Database
from .food_search import (
    FoodSearch,
    OpenFoodFacts,
    SearchBusy,
    SearchUnavailable,
    normalize_barcode,
)
from .goal_plan import ACTIVITY_FACTORS, SEXES, TARGETS, BodyProfile
from .health import HealthStore, HealthUnauthorized
from .domain import (
    EARLIEST_DIARY_DATE,
    GOAL_NUTRIENTS,
    MAX_DAILY_GOAL_KCAL,
    MAX_ENTRY_AGE_SECONDS,
    MAX_MACRO_GOAL_G,
    Goals,
    NotFound,
    StateConflict,
    ValidationError,
    check_goals,
    day_bounds,
    local_date,
    local_datetime,
    minute_text,
    normalize_food_name,
    normalize_search_query,
    parse_daily_goal,
    parse_reminder_time,
)
from .photo_ai import (
    MAX_OWNER_FAVORITES,
    MAX_OWNER_RECENT,
    OwnerFood,
    PhotoAnalyzer,
    build_analyzer,
    owner_foods_from,
)
from .web_store import (
    INVALID_INPUT,
    WebStore,
    entry_data,
    favorite_data,
    has_russian,
    int_param,
    number,
)

DATABASE = web.AppKey("database", Database)
SETTINGS = web.AppKey("settings", Settings)
ASSETS = web.AppKey("assets", dict)
FOOD_SEARCH = web.AppKey("food_search", object)
ANALYSES = web.AppKey("analyses", object)
EXPORTER = web.AppKey("exporter", Exporter)
STATIC = Path(__file__).with_name("static")
# Every flat file of these types in STATIC is public; nothing else is served.
STATIC_TYPES = {
    ".html": "text/html",
    ".js": "text/javascript",
    ".css": "text/css",
    ".svg": "image/svg+xml",
    ".wasm": "application/wasm",
    ".txt": "text/plain",
}
# Offered in the settings; any other IANA name is accepted as well. Current names
# only: Ubuntu ships the old ones, such as Europe/Kiev, in a separate package.
COMMON_TIMEZONES = (
    "Europe/Kaliningrad",
    "Europe/Moscow",
    "Europe/Samara",
    "Asia/Yekaterinburg",
    "Asia/Omsk",
    "Asia/Novosibirsk",
    "Asia/Krasnoyarsk",
    "Asia/Irkutsk",
    "Asia/Yakutsk",
    "Asia/Vladivostok",
    "Asia/Magadan",
    "Asia/Kamchatka",
    "Europe/Minsk",
    "Europe/Kyiv",
    "Europe/Chisinau",
    "Asia/Tbilisi",
    "Asia/Yerevan",
    "Asia/Baku",
    "Asia/Almaty",
    "Asia/Tashkent",
    "Asia/Bishkek",
    "Asia/Dushanbe",
    "Asia/Ashgabat",
    "Europe/Riga",
    "Europe/Warsaw",
    "Europe/Berlin",
    "Europe/Paris",
    "Europe/Madrid",
    "Europe/Rome",
    "Europe/Belgrade",
    "Europe/Athens",
    "Europe/London",
    "Europe/Lisbon",
    "Europe/Istanbul",
    "Asia/Jerusalem",
    "Asia/Dubai",
    "Asia/Kolkata",
    "Asia/Bangkok",
    "Asia/Ho_Chi_Minh",
    "Asia/Makassar",
    "Asia/Shanghai",
    "Asia/Tokyo",
    "Asia/Seoul",
    "Australia/Sydney",
    "America/New_York",
    "America/Chicago",
    "America/Denver",
    "America/Los_Angeles",
    "America/Sao_Paulo",
    "UTC",
)
LOGGER = logging.getLogger(__name__)


class ApiError(Exception):
    """A final answer with its own status and Russian text."""

    def __init__(self, status: int, text: str):
        super().__init__(text)
        self.status, self.text = status, text


def authenticate(raw: str, token: str, now: int | None = None) -> int:
    """Validate Telegram initData before trusting its user ID (one-hour expiry)."""
    try:
        if not raw or len(raw) > 16384:
            raise ValueError
        pairs = parse_qsl(raw, keep_blank_values=True, strict_parsing=True)
        data = dict(pairs)
        if len(data) != len(pairs):
            raise ValueError
        supplied = data.pop("hash")
        check = "\n".join(f"{key}={value}" for key, value in sorted(data.items()))
        secret = hmac.digest(b"WebAppData", token.encode(), hashlib.sha256)
        expected = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, supplied):
            raise ValueError
        age = (int(time.time()) if now is None else now) - int(data["auth_date"])
        if not -30 <= age <= 3600:
            raise ValueError
        user_id = json.loads(data["user"])["id"]
        if type(user_id) is not int or not 0 < user_id < 2**63:
            raise ValueError
        return user_id
    except (ValueError, KeyError, TypeError, OverflowError):
        raise web.HTTPUnauthorized(
            text=json.dumps({"error": "Откройте приложение заново из Telegram."}),
            content_type="application/json",
        ) from None


@web.middleware
async def boundary(request: web.Request, handler):
    try:
        if request.path.startswith("/api/"):
            raw = request.headers.get("Authorization", "")
            if not raw.startswith("tma "):
                raw = ""
            request["user_id"] = authenticate(raw[4:], request.app[SETTINGS].bot_token)
        response = await handler(request)
    except HealthUnauthorized:
        response = web.json_response(
            {
                "error": "Ключ Apple Health недействителен. Подключитесь через /health connect."
            },
            status=401,
        )
    except web.HTTPException as exc:
        response = web.json_response(
            {"error": "Откройте приложение заново из Telegram."}
            if exc.status == 401
            else {"error": "Запрос не поддерживается."},
            status=exc.status,
        )
    except ApiError as exc:
        response = web.json_response({"error": exc.text}, status=exc.status)
    except NotFound as exc:
        message = str(exc) if has_russian(str(exc)) else "Запись не найдена."
        response = web.json_response({"error": message}, status=404)
    except AnalysisBusy:
        response = web.json_response(
            {"error": "Уже идёт распознавание. Дождитесь результата и повторите."},
            status=429,
        )
    except ExportBusy:
        response = web.json_response(
            {
                "error": "Файлы уже отправляются или недавно отправлены. "
                "Попробуйте через несколько минут."
            },
            status=429,
        )
    except ChatUnavailable:
        response = web.json_response(
            {
                "error": "Бот не может вам написать. Откройте чат с ботом, "
                "нажмите «Запустить» и повторите."
            },
            status=409,
        )
    except SendFailed as exc:
        LOGGER.warning("Export was not delivered: %s", exc)
        response = web.json_response(
            {"error": "Telegram не принял файлы. Попробуйте позже."}, status=503
        )
    except SearchBusy:
        response = web.json_response(
            {"error": "Слишком много поисковых запросов. Попробуйте через минуту."},
            status=429,
        )
    except SearchUnavailable as exc:
        LOGGER.warning("Food search failed: %s", exc)
        # 503 with a JSON body is final for the client; it does not retry.
        response = web.json_response(
            {"error": "База продуктов сейчас не отвечает. Попробуйте позже."},
            status=503,
        )
    except StateConflict as exc:
        response = web.json_response({"error": str(exc)}, status=409)
    except ValidationError as exc:
        message = str(exc)
        if not has_russian(message):
            if "future" in message:
                message = "Дата и время не могут быть в будущем."
            elif "year in the past" in message:
                message = (
                    "Можно добавить или перенести запись не более чем на год назад."
                )
            elif "Weight" in message:
                message = "Укажите вес от 1 до 500 кг."
            else:
                message = "Проверьте формат и допустимые значения полей."
        response = web.json_response({"error": message}, status=400)
    except Exception:
        # Request input is validated explicitly and fails as ValidationError,
        # so anything else here, a ValueError or KeyError included, is a bug.
        # Do not log headers or request contents: initData is a credential.
        # A traceback carries frames and source lines, not locals, so it stays
        # on the right side of that rule and names the handler that failed.
        LOGGER.error("Mini App request failed", exc_info=True)
        response = web.json_response(
            {"error": "Не удалось выполнить запрос. Попробуйте ещё раз."}, status=500
        )
    if request.path.startswith(("/api/", "/health/v1/")) or response.status >= 400:
        response.headers["Cache-Control"] = "no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "no-referrer"
    # A shipped WebAssembly file (a barcode decoder) cannot run without this
    # permission; it allows compiling WebAssembly only, not evaluating strings.
    shipped = any(name.endswith(".wasm") for name in request.app[ASSETS])
    wasm = " 'wasm-unsafe-eval'" if shipped else ""
    response.headers["Content-Security-Policy"] = (
        f"default-src 'self'; script-src 'self' https://telegram.org{wasm}; "
        "style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; "
        "media-src 'self' blob:; "
        "connect-src 'self'; object-src 'none'; base-uri 'none'; form-action 'self'"
    )
    return response


def _strict_json(text: str):
    """Standard JSON only: no NaN or Infinity, no integer SQLite cannot hold."""

    def constant(name: str):
        raise ValueError(name)

    def integer(digits: str) -> int:
        value = int(digits)
        if not -(2**63) <= value < 2**63:
            raise ValueError(digits)
        return value

    data = json.loads(text, parse_constant=constant, parse_int=integer)
    # A lone surrogate such as "\ud800" is valid JSON but not text SQLite can
    # store; encoding raises UnicodeEncodeError, a ValueError, for it here.
    json.dumps(data, ensure_ascii=False).encode()
    return data


async def payload(request: web.Request, empty_as_object: bool = False) -> dict:
    # Apple Shortcuts sends no body at all for a JSON request body with no
    # fields, which is what a parameterless export request looks like there.
    # With no body it may send no content type either, so an empty body is read
    # before the header is judged; anything else still has to declare itself.
    if empty_as_object and not (await request.read()).strip():
        return {}
    if request.content_type != "application/json":
        raise ValidationError(INVALID_INPUT)
    try:
        data = await request.json(loads=_strict_json)
    except ValueError:
        # Malformed JSON or text encoding: the body is the client's.
        raise ValidationError(INVALID_INPUT) from None
    if not isinstance(data, dict):
        raise ValidationError(INVALID_INPUT)
    return data


def snapshot(store: Database, user_id: int, query) -> dict:
    zone = store.get_timezone(user_id)
    if zone is None:
        return {"needs_timezone": True, "user_id": user_id}
    today = local_date(store.now_epoch(), zone)
    try:
        day = date.fromisoformat(query.get("day", today.isoformat()))
    except ValueError:
        day = None
    if day is None or not EARLIEST_DIARY_DATE <= day <= today:
        raise ValidationError(INVALID_INPUT)
    bounds = day_bounds(day, zone)
    offset = int_param(query, "offset")
    page = store.page_entries(user_id, bounds.start_utc, bounds.end_utc, offset, 30)
    return {
        "needs_timezone": False,
        "user_id": user_id,
        "server_now": store.now_epoch(),
        "timezone": zone,
        "today": today.isoformat(),
        "day": day.isoformat(),
        "local_now": local_datetime(store.now_epoch(), zone).strftime("%Y-%m-%dT%H:%M"),
        "earliest_day": EARLIEST_DIARY_DATE.isoformat(),
        "earliest_entry_time": local_datetime(
            store.now_epoch() - MAX_ENTRY_AGE_SECONDS, zone
        ).strftime("%Y-%m-%dT%H:%M"),
        "goal": store.get_daily_goal(user_id),
        "goals": asdict(store.get_goals(user_id)),
        "stats": asdict(store.stats(user_id, bounds.start_utc, bounds.end_utc)),
        "entries": {
            **asdict(page),
            "items": [entry_data(entry) for entry in page.items],
        },
    }


async def diary(request: web.Request) -> web.Response:
    result = await asyncio.to_thread(
        snapshot, request.app[DATABASE], request["user_id"], dict(request.query)
    )
    result["food_search"] = request.app[FOOD_SEARCH] is not None
    result["ai"] = may_use_ai(request)
    return web.json_response(result)


def may_use_ai(request: web.Request) -> bool:
    return (
        request.app[ANALYSES] is not None
        and request["user_id"] in request.app[SETTINGS].ai_user_ids
    )


async def settings_view(request: web.Request) -> web.Response:
    store, user_id = request.app[DATABASE], request["user_id"]

    def read() -> dict:
        store.ensure_user(user_id)
        current = store.get_notification_settings(user_id)
        zones = list(COMMON_TIMEZONES)
        if current.timezone is not None and current.timezone not in zones:
            zones.insert(0, current.timezone)
        return {
            "timezone": current.timezone,
            "timezones": zones,
            "reminder": None
            if current.reminder_minute is None
            else minute_text(current.reminder_minute),
            "weekly_summary": current.weekly_summary,
        }

    return web.json_response(
        {
            **await asyncio.to_thread(read),
            "ai": may_use_ai(request),
            "food_search": request.app[FOOD_SEARCH] is not None,
        }
    )


async def profile(request: web.Request) -> web.Response:
    data = await payload(request)
    store, user_id = request.app[DATABASE], request["user_id"]
    if set(data) == {"timezone"} and isinstance(data["timezone"], str):
        await asyncio.to_thread(store.set_timezone, user_id, data["timezone"])
    elif set(data) == {"goal"}:
        goal = data["goal"]
        if goal is not None:
            goal = parse_daily_goal(str(number(data, "goal")))
        await asyncio.to_thread(store.ensure_user, user_id)
        await asyncio.to_thread(store.set_daily_goal, user_id, goal)
    elif set(data) == {"goals"} and isinstance(data["goals"], dict):
        goals = goals_from_json(data["goals"])
        await asyncio.to_thread(store.ensure_user, user_id)
        await asyncio.to_thread(store.set_goals, user_id, goals)
    elif set(data) == {"reminder"}:
        minute = reminder_from_json(data["reminder"])
        await asyncio.to_thread(require_timezone, store, user_id)
        await asyncio.to_thread(store.set_reminder, user_id, minute)
    elif set(data) == {"weekly_summary"} and type(data["weekly_summary"]) is bool:
        await asyncio.to_thread(require_timezone, store, user_id)
        await asyncio.to_thread(
            store.set_weekly_summary, user_id, data["weekly_summary"]
        )
    elif set(data) == {"body"}:
        body = None if data["body"] is None else body_from_json(data["body"])
        await asyncio.to_thread(store.ensure_user, user_id)
        await asyncio.to_thread(store.set_body_profile, user_id, body)
    else:
        raise ValidationError(INVALID_INPUT)
    return web.json_response({"ok": True})


def require_timezone(store: Database, user_id: int) -> str:
    """Local times mean nothing before the user has chosen a timezone."""
    zone = store.get_timezone(user_id)
    if zone is None:
        raise ValidationError("Сначала укажите часовой пояс.")
    return zone


def reminder_from_json(value) -> int | None:
    if value is None:
        return None
    hint = "Укажите время напоминания, например 21:00."
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{2}:[0-9]{2}", value):
        raise ValidationError(hint)
    try:
        return parse_reminder_time(value)
    except ValidationError:
        raise ValidationError(hint) from None


def body_from_json(data) -> BodyProfile:
    if not isinstance(data, dict) or set(data) != {
        "sex",
        "birth_year",
        "height_cm",
        "activity",
        "target",
        "rate_kg_week",
    }:
        raise ValidationError(INVALID_INPUT)
    for key, allowed in (
        ("sex", SEXES),
        ("activity", tuple(ACTIVITY_FACTORS)),
        ("target", TARGETS),
    ):
        if data[key] not in allowed:
            raise ValidationError(INVALID_INPUT)
    year = date.today().year
    if type(data["birth_year"]) is not int or not (
        year - 120 <= data["birth_year"] <= year
    ):
        raise ValidationError("Проверьте год рождения.")
    height = number(data, "height_cm")
    if not 100 <= height <= 250:
        raise ValidationError("Рост — от 100 до 250 см.")
    rate = number(data, "rate_kg_week")
    if not 0 <= rate <= 1:
        raise ValidationError("Темп — от 0 до 1 кг в неделю.")
    return BodyProfile(
        data["sex"],
        data["birth_year"],
        height,
        data["activity"],
        data["target"],
        rate,
    )


def goals_from_json(data: dict) -> Goals:
    """All four goals from the Mini App goal form; null removes a goal."""
    if set(data) != set(GOAL_NUTRIENTS):
        raise ValidationError(INVALID_INPUT)
    values = {key: number(data, key, True) for key in GOAL_NUTRIENTS}
    if values["calories"] is not None and not (
        0 < values["calories"] <= MAX_DAILY_GOAL_KCAL
    ):
        raise ValidationError("Цель по калориям — больше 0 и не более 50 000 ккал.")
    for key in ("protein", "fat", "carbs"):
        if values[key] is not None and not 0 < values[key] <= MAX_MACRO_GOAL_G:
            raise ValidationError("Цель по БЖУ — больше 0 и не более 2000 г.")
    return check_goals(Goals(**values))


async def favorites(request: web.Request) -> web.Response:
    query = request.query.get("q", "").strip()
    if len(query) > 200:
        raise ValidationError("Поисковый запрос слишком длинный.")
    offset = int_param(request.query, "offset")
    recipes = await asyncio.to_thread(
        request.app[DATABASE].favorite_recipes, request["user_id"]
    )

    def listed(items) -> list[dict]:
        return [favorite_data(item, recipes.get(item.favorite_id)) for item in items]

    if query:
        items = await asyncio.to_thread(
            request.app[DATABASE].search_favorites,
            request["user_id"],
            query,
            31,
            offset,
        )
        return web.json_response(
            {
                "items": listed(items[:30]),
                "offset": offset,
                "has_previous": offset > 0,
                "has_next": len(items) > 30,
            }
        )
    result = await asyncio.to_thread(
        request.app[DATABASE].page_favorites,
        request["user_id"],
        offset,
        30,
    )
    return web.json_response({**asdict(result), "items": listed(result.items)})


async def create_favorite(request: web.Request) -> web.Response:
    data = await payload(request)
    if set(data) - {"name", "unit", "calories", "protein", "fat", "carbs"}:
        raise ValidationError(INVALID_INPUT)
    if data.get("unit", "100g") not in ("100g", "serving") or not isinstance(
        data.get("name"), str
    ):
        raise ValidationError(INVALID_INPUT)
    result, created = await asyncio.to_thread(
        request.app[DATABASE].save_favorite,
        request["user_id"],
        normalize_food_name(data["name"]),
        data.get("unit", "100g"),
        number(data, "calories"),
        number(data, "protein", True),
        number(data, "fat", True),
        number(data, "carbs", True),
    )
    return web.json_response(
        await saved_favorite(request, result), status=201 if created else 200
    )


async def saved_favorite(request: web.Request, favorite) -> dict:
    recipes = await asyncio.to_thread(
        request.app[DATABASE].favorite_recipes, request["user_id"]
    )
    return favorite_data(favorite, recipes.get(favorite.favorite_id))


async def edit_favorite(request: web.Request) -> web.Response:
    return await mutate(request, "favorite.update")


async def delete_favorite(request: web.Request) -> web.Response:
    return await mutate(request, "favorite.delete")


async def own_foods(request: web.Request) -> web.Response:
    query = " ".join(request.query.get("q", "").split())
    if len(query) > 200:
        raise ValidationError("Поисковый запрос слишком длинный.")
    return web.json_response(
        await asyncio.to_thread(
            WebStore(request.app[DATABASE].path).find_foods, request["user_id"], query
        )
    )


async def search_foods(request: web.Request) -> web.Response:
    search = request.app[FOOD_SEARCH]
    if search is None:
        raise web.HTTPNotFound()
    query = normalize_search_query(request.query.get("q", ""))
    if len(query) < 2:
        raise ValidationError("Введите хотя бы два символа.")
    page = int_param(request.query, "page", 1)
    if not 1 <= page <= 10:
        raise ValidationError(INVALID_INPUT)
    return web.json_response(await search.search(request["user_id"], query, page))


async def product_by_barcode(request: web.Request) -> web.Response:
    search = request.app[FOOD_SEARCH]
    if search is None:
        raise web.HTTPNotFound()
    code = normalize_barcode(request.match_info["barcode"])
    if code is None:
        raise ValidationError("Штрихкод — это от 8 до 14 цифр.")
    item = await search.lookup(request["user_id"], code)
    if item is None:
        raise ApiError(
            404, "В базе нет этого продукта или его калорийности. Введите их вручную."
        )
    return web.json_response(item)


async def recent(request: web.Request) -> web.Response:
    items = await asyncio.to_thread(
        request.app[DATABASE].recent_entry_templates, request["user_id"], 20
    )
    return web.json_response({"items": [entry_data(item) for item in items]})


async def mutate(request: web.Request, action: str, status: int = 200) -> web.Response:
    data = await payload(request)
    for key in ("entry_id", "weight_id", "recipe_id", "favorite_id"):
        if key in request.match_info:
            data[key] = int_param(request.match_info, key)
    result = await asyncio.to_thread(
        WebStore(request.app[DATABASE].path).mutate,
        request["user_id"],
        request.headers.get("Idempotency-Key", ""),
        action,
        data,
    )
    return web.json_response(result, status=status)


async def recipes(request: web.Request) -> web.Response:
    result = await asyncio.to_thread(
        WebStore(request.app[DATABASE].path).recipes, request["user_id"]
    )
    return web.json_response(result)


async def add_recipe(request: web.Request) -> web.Response:
    return await mutate(request, "recipe.create", 201)


async def edit_recipe(request: web.Request) -> web.Response:
    return await mutate(request, "recipe.update")


async def delete_recipe(request: web.Request) -> web.Response:
    return await mutate(request, "recipe.delete")


async def ingredients(request: web.Request) -> web.Response:
    query = normalize_search_query(request.query.get("q", ""))
    result = await asyncio.to_thread(
        WebStore(request.app[DATABASE].path).ingredient_suggestions,
        request["user_id"],
        query,
    )
    return web.json_response(result)


async def add_entry(request: web.Request) -> web.Response:
    return await mutate(request, "entry.create", 201)


async def add_entries(request: web.Request) -> web.Response:
    return await mutate(request, "entry.batch", 201)


async def copy_entries(request: web.Request) -> web.Response:
    return await mutate(request, "entry.copy", 201)


def operation_key(request: web.Request) -> str:
    key = request.headers.get("Idempotency-Key", "")
    if not re.fullmatch(r"[A-Za-z0-9_-]{16,128}", key):
        raise ValidationError("Нужен корректный Idempotency-Key.")
    return key


def analyses(request: web.Request) -> AnalysisJobs:
    """The analysis jobs, for a user who may spend the key owner's money."""
    if not may_use_ai(request):
        raise ApiError(403, "Распознавание еды для вас не включено.")
    return request.app[ANALYSES]


async def large_body(request: web.Request, limit: int) -> bytes:
    """Read a body over the server's usual limit, never holding more than
    ``limit`` bytes of it."""
    too_large = ApiError(413, "Фото слишком большие. Отправьте меньше фото.")
    if request.content_type != "application/json":
        raise ValidationError(INVALID_INPUT)
    if request.content_length is not None and request.content_length > limit:
        raise too_large
    chunks, size = [], 0
    async for chunk in request.content.iter_any():
        size += len(chunk)
        if size > limit:
            raise too_large
        chunks.append(chunk)
    return b"".join(chunks)


def analysis_input(
    store: Database, user_id: int, body: bytes
) -> tuple[AnalysisRequest, str, tuple[OwnerFood, ...]]:
    try:
        data = _strict_json(body.decode())
    except ValueError:
        raise ValidationError(INVALID_INPUT) from None
    if not isinstance(data, dict):
        raise ValidationError(INVALID_INPUT)
    zone = require_timezone(store, user_id)
    parsed = parse_request(data, zone, store.now_epoch())
    try:
        foods = owner_foods_from(
            store.page_favorites(user_id, 0, MAX_OWNER_FAVORITES).items,
            store.recent_entry_templates(user_id, MAX_OWNER_RECENT),
        )
    except Exception:
        # The analysis only loses a hint.
        LOGGER.warning("Owner foods could not be loaded", exc_info=True)
        foods = ()
    return parsed, zone, foods


async def start_analysis(request: web.Request) -> web.Response:
    jobs, user_id, key = analyses(request), request["user_id"], operation_key(request)
    with jobs.receiving(user_id, key):
        body = await large_body(request, MAX_BODY_BYTES)
        # Decoding megabytes of photos would stall every other request.
        parsed, zone, foods = await asyncio.to_thread(
            analysis_input, request.app[DATABASE], user_id, body
        )
        del body
    job_id = jobs.create(user_id, key, parsed, zone, foods)
    return web.json_response({"id": job_id}, status=202)


def owned_job(request: web.Request) -> AnalysisJob:
    job = analyses(request).get(request["user_id"], request.match_info["job_id"])
    if job is None:
        raise NotFound("Результат распознавания устарел. Отправьте запрос ещё раз.")
    return job


async def get_analysis(request: web.Request) -> web.Response:
    return web.json_response(
        job_data(owned_job(request), request.app[DATABASE].now_epoch())
    )


async def correct_analysis(request: web.Request) -> web.Response:
    owned_job(request)
    key, data = operation_key(request), await payload(request)
    if set(data) != {"text"}:
        raise ValidationError(INVALID_INPUT)
    text = clean_text(data["text"])
    if not text:
        raise ValidationError("Напишите, что исправить.")
    # Looked up again: the job may have been deleted while the body arrived.
    job = owned_job(request)
    analyses(request).correct(request["user_id"], key, job, text)
    return web.json_response({"id": job.job_id}, status=202)


async def delete_analysis(request: web.Request) -> web.Response:
    analyses(request).forget(owned_job(request))
    return web.json_response({"ok": True})


async def export(request: web.Request) -> web.Response:
    if await payload(request, empty_as_object=True):
        raise ValidationError(INVALID_INPUT)
    sent = await request.app[EXPORTER].run(request["user_id"], operation_key(request))
    return web.json_response({"sent": sent})


async def suggested_goals(request: web.Request) -> web.Response:
    return web.json_response(
        await asyncio.to_thread(
            WebStore(request.app[DATABASE].path).goal_plan, request["user_id"]
        )
    )


async def statistics(request: web.Request) -> web.Response:
    result = await asyncio.to_thread(
        WebStore(request.app[DATABASE].path).statistics,
        request["user_id"],
        dict(request.query),
    )
    return web.json_response(result)


async def weights(request: web.Request) -> web.Response:
    result = await asyncio.to_thread(
        WebStore(request.app[DATABASE].path).weight_snapshot,
        request["user_id"],
        dict(request.query),
    )
    return web.json_response(result)


async def add_weight(request: web.Request) -> web.Response:
    return await mutate(request, "weight.create", 201)


async def edit_weight(request: web.Request) -> web.Response:
    return await mutate(request, "weight.update")


async def delete_weight(request: web.Request) -> web.Response:
    return await mutate(request, "weight.delete")


async def edit_entry(request: web.Request) -> web.Response:
    return await mutate(request, "entry.update")


async def restore_entry(request: web.Request) -> web.Response:
    return await mutate(request, "entry.restore")


async def delete_entry(request: web.Request) -> web.Response:
    return await mutate(request, "entry.delete")


async def get_entry(request: web.Request) -> web.Response:
    entry = await asyncio.to_thread(
        request.app[DATABASE].get_entry,
        request["user_id"],
        int_param(request.match_info, "entry_id"),
    )
    if entry is None:
        raise NotFound
    return web.json_response(entry_data(entry))


async def save_favorite(request: web.Request) -> web.Response:
    result, _created = await asyncio.to_thread(
        request.app[DATABASE].add_favorite_from_entry,
        request["user_id"],
        int_param(request.match_info, "entry_id"),
    )
    return web.json_response(await saved_favorite(request, result), status=201)


async def static_file(request: web.Request) -> web.Response:
    name = request.match_info.get("name", "index.html")
    if name not in request.app[ASSETS]:
        raise web.HTTPNotFound()
    body, etag = request.app[ASSETS][name]
    headers = {"ETag": etag, "Cache-Control": "no-cache"}
    validators = request.headers.get("If-None-Match", "").split(",")
    if any(value.strip().removeprefix("W/") in (etag, "*") for value in validators):
        return web.Response(status=304, headers=headers)
    content_type = STATIC_TYPES[Path(name).suffix]
    return web.Response(
        body=body,
        content_type=content_type,
        charset="utf-8" if content_type.startswith("text/") else None,
        headers=headers,
    )


async def health_request(request: web.Request) -> web.Response:
    authorization = request.headers.get("Authorization", "")
    if not authorization.startswith("Bearer "):
        raise HealthUnauthorized
    data = (
        await payload(request, empty_as_object=True) if request.method == "POST" else {}
    )
    if request.query:
        raise ValidationError("Передавайте ключ только в заголовке Authorization.")
    result = await asyncio.to_thread(
        HealthStore(request.app[DATABASE].path).request,
        authorization[7:],
        request.match_info["action"],
        data,
    )
    return web.json_response(result)


def build_web_app(
    settings: Settings,
    database: Database | None = None,
    food_search: FoodSearch | None = None,
    analyzer: PhotoAnalyzer | None = None,
    send_file: SendFile | None = None,
) -> web.Application:
    # A recipe of 40 ingredients with long names is the largest request body;
    # only the analysis route, which carries photos, reads a larger one.
    app = web.Application(middlewares=[boundary], client_max_size=65536)
    store = database or Database(settings.database_path)
    store.initialize()
    app[DATABASE], app[SETTINGS] = store, settings
    if settings.food_search and food_search is None:
        fetcher = OpenFoodFacts()
        food_search = FoodSearch(fetcher, fetch_product=fetcher.product)

        async def close_fetcher(_app: web.Application) -> None:
            await fetcher.close()

        app.on_cleanup.append(close_fetcher)
    app[FOOD_SEARCH] = food_search if settings.food_search else None
    if analyzer is None:
        analyzer = build_analyzer(
            settings.anthropic_api_key,
            settings.photo_model,
            settings.photo_effort,
            settings.anthropic_workspace_id,
        )
    app[ANALYSES] = None if analyzer is None else AnalysisJobs(analyzer)
    sender = None
    if send_file is None:
        send_file = sender = TelegramFiles(settings.bot_token)
    app[EXPORTER] = Exporter(store, send_file)

    async def stop_tasks(_app: web.Application) -> None:
        if app[ANALYSES] is not None:
            await app[ANALYSES].close()
        await app[EXPORTER].close()
        if sender is not None:
            await sender.close()

    app.on_shutdown.append(stop_tasks)
    # Restart on deployment: each process serves one consistent asset snapshot.
    app[ASSETS] = {}
    for path in STATIC.iterdir():
        if path.suffix in STATIC_TYPES and path.is_file():
            body = path.read_bytes()
            etag = '"' + hashlib.sha256(body).hexdigest() + '"'
            app[ASSETS][path.name] = (body, etag)
    app.add_routes(
        [
            web.get("/", static_file),
            web.get("/static/{name}", static_file),
            web.get("/health/v1/{action:status}", health_request),
            web.post("/health/v1/{action:next|ack}", health_request),
            web.get("/api/diary", diary),
            web.put("/api/profile", profile),
            web.get("/api/favorites", favorites),
            web.post("/api/favorites", create_favorite),
            web.patch("/api/favorites/{favorite_id}", edit_favorite),
            web.delete("/api/favorites/{favorite_id}", delete_favorite),
            web.get("/api/foods", own_foods),
            web.get("/api/products/{barcode}", product_by_barcode),
            web.post("/api/analysis", start_analysis),
            web.get("/api/analysis/{job_id}", get_analysis),
            web.post("/api/analysis/{job_id}/correct", correct_analysis),
            web.delete("/api/analysis/{job_id}", delete_analysis),
            web.get("/api/settings", settings_view),
            web.get("/api/goal-plan", suggested_goals),
            web.post("/api/export", export),
            web.get("/api/food-search", search_foods),
            web.get("/api/recent", recent),
            web.get("/api/recipes", recipes),
            web.post("/api/recipes", add_recipe),
            web.put("/api/recipes/{recipe_id}", edit_recipe),
            web.delete("/api/recipes/{recipe_id}", delete_recipe),
            web.get("/api/ingredients", ingredients),
            web.get("/api/statistics", statistics),
            web.get("/api/weights", weights),
            web.post("/api/weights", add_weight),
            web.patch("/api/weights/{weight_id}", edit_weight),
            web.delete("/api/weights/{weight_id}", delete_weight),
            web.post("/api/entries", add_entry),
            web.post("/api/entries/batch", add_entries),
            web.post("/api/entries/copy", copy_entries),
            web.get("/api/entries/{entry_id}", get_entry),
            web.patch("/api/entries/{entry_id}", edit_entry),
            web.delete("/api/entries/{entry_id}", delete_entry),
            web.post("/api/entries/{entry_id}/restore", restore_entry),
            web.post("/api/entries/{entry_id}/favorite", save_favorite),
        ]
    )
    return app


def main() -> None:
    parser = argparse.ArgumentParser(description="KCalorieBot Mini App HTTP server")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    args = parser.parse_args()
    settings = load_settings()
    # LOG_LEVEL is for this application only: other libraries may log request
    # URLs at INFO, and those of the Bot API contain the token.
    logging.basicConfig(
        level=logging.WARNING,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    logging.getLogger("kcaloriebot").setLevel(settings.log_level)
    web.run_app(
        build_web_app(settings), host=args.host, port=args.port, access_log=None
    )


if __name__ == "__main__":
    main()
