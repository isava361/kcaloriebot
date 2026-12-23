"""Product search and barcode lookup in Open Food Facts for the Mini App.

Open Food Facts allows 10 search and 15 product requests per minute per IP, and
every user's request leaves from this server's address. Results are cached and
upstream calls are rate limited here, well below that, so one busy user cannot
get the server banned for everyone.
"""

from __future__ import annotations

import asyncio
import math
import re
import time
from collections import OrderedDict, deque
from typing import Awaitable, Callable

SEARCH_URL = "https://search.openfoodfacts.org/search"
# Version 2 of the API still returns the "nutriments" that search returns;
# later ones restructure nutrition and change often.
PRODUCT_URL = "https://world.openfoodfacts.org/api/v2/product/{}.json"
USER_AGENT = "kcaloriebot/1.0 (+https://github.com/isava361/kcaloriebot)"
PAGE_SIZE = 30
MAX_PAGE = 10
FIELDS = "code,product_name,product_name_ru,brands,nutriments"
# Pure fat is about 900 kcal per 100 g; anything above is a data entry error.
MAX_KCAL_PER_100G = 950.0
KJ_PER_KCAL = 4.184

Fetch = Callable[[str, int], Awaitable[dict]]
# Returns the product as a search hit, or None when the code is unknown.
FetchProduct = Callable[[str], Awaitable["dict | None"]]


class SearchBusy(Exception):
    """The local limit on upstream requests is exhausted; retry later."""


class SearchUnavailable(Exception):
    """Open Food Facts failed, timed out or returned something unusable."""


def _number(value) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, str):
        try:
            value = float(value.replace(",", "."))
        except ValueError:
            return None
    if not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return float(value)


def _text(value) -> str:
    if isinstance(value, list):
        value = next(
            (item for item in value if isinstance(item, str) and item.strip()), ""
        )
    return " ".join(value.split()) if isinstance(value, str) else ""


def product(hit: dict) -> dict | None:
    """Normalize one hit to per-100 g values, or None when it is unusable."""
    if not isinstance(hit, dict):
        return None
    name = _text(hit.get("product_name_ru")) or _text(hit.get("product_name"))
    nutriments = hit.get("nutriments")
    if not name or not isinstance(nutriments, dict):
        return None
    calories = _number(nutriments.get("energy-kcal_100g"))
    if calories is None:
        kj = _number(nutriments.get("energy-kj_100g"))
        if kj is None:
            kj = _number(nutriments.get("energy_100g"))
        calories = None if kj is None else kj / KJ_PER_KCAL
    if calories is None or not 0 <= calories <= MAX_KCAL_PER_100G:
        return None
    macros = {}
    for key, source in (
        ("protein", "proteins_100g"),
        ("fat", "fat_100g"),
        ("carbs", "carbohydrates_100g"),
    ):
        value = _number(nutriments.get(source))
        if value is not None and not 0 <= value <= 100:
            return None
        macros[key] = None if value is None else round(value, 1)
    if sum(value or 0.0 for value in macros.values()) > 100.000001:
        return None
    brand = _text(hit.get("brands"))
    full_name = name
    if brand and brand.casefold() not in name.casefold():
        full_name = f"{name} ({brand})"
    if len(full_name) > 200:
        full_name = name[:200].rstrip()
    code = hit.get("code")
    return {
        "source": "openfoodfacts",
        "code": code if isinstance(code, str) else None,
        "name": full_name,
        "title": name[:200],
        "brand": brand[:200] or None,
        "calories": round(calories, 1),
        **macros,
    }


def normalize_barcode(text: str) -> str | None:
    """The code as Open Food Facts stores it, or None when it is not one.

    A scanner may report a UPC-A code as 12 digits or as EAN-13 with a leading
    zero, so zeros are first removed and then padded the way Open Food Facts
    does. The check digit is not verified: products are sold, and stored there,
    with wrong ones, and an unknown code is reported as such anyway.
    """
    if not re.fullmatch(r"[0-9]{8,14}", text):
        return None
    digits = text.lstrip("0")
    if not digits:
        return None
    if len(digits) <= 8:
        return digits.zfill(8)
    return digits.zfill(13)


def products(payload: dict) -> list[dict]:
    hits = payload.get("hits") if isinstance(payload, dict) else None
    if not isinstance(hits, list):
        raise SearchUnavailable("Unexpected search response")
    result, seen = [], set()
    for hit in hits:
        item = product(hit)
        if item is None:
            continue
        # The same product is often entered several times with one barcode or
        # with none; identical name and energy read as duplicates to a user.
        key = (item["name"].casefold(), item["calories"])
        if key in seen:
            continue
        seen.add(key)
        result.append(item)
    return result


class RateLimit:
    def __init__(self, limit: int, period: float, clock: Callable[[], float]):
        self.limit, self.period, self.clock = limit, period, clock
        self.calls: deque[float] = deque()

    def available(self) -> bool:
        now = self.clock()
        while self.calls and self.calls[0] <= now - self.period:
            self.calls.popleft()
        return len(self.calls) < self.limit

    def take(self) -> None:
        self.calls.append(self.clock())


class FoodSearch:
    def __init__(
        self,
        fetch: Fetch,
        *,
        clock: Callable[[], float] = time.monotonic,
        cache_seconds: float = 24 * 3600,
        cache_size: int = 500,
        server_per_minute: int = 8,
        user_per_minute: int = 4,
        fetch_product: FetchProduct | None = None,
        server_products_per_minute: int = 12,
        user_products_per_minute: int = 8,
    ):
        self.fetch, self.clock = fetch, clock
        self.fetch_product = fetch_product
        self.cache_seconds, self.cache_size = cache_seconds, cache_size
        self.cache: OrderedDict[tuple[str, int], tuple[float, dict]] = OrderedDict()
        self.server_limit = RateLimit(server_per_minute, 60.0, clock)
        self.user_per_minute = user_per_minute
        self.user_limits: dict[int, RateLimit] = {}
        self.server_product_limit = RateLimit(server_products_per_minute, 60.0, clock)
        self.user_products_per_minute = user_products_per_minute
        self.user_product_limits: dict[int, RateLimit] = {}

    def _cached(self, key: tuple[str, int]) -> dict | None:
        found = self.cache.get(key)
        if found is None:
            return None
        if found[0] <= self.clock():
            del self.cache[key]
            return None
        self.cache.move_to_end(key)
        return found[1]

    def _store(self, key: tuple[str, int], seconds: float, result: dict) -> None:
        self.cache[key] = (self.clock() + seconds, result)
        while len(self.cache) > self.cache_size:
            self.cache.popitem(last=False)

    def _user_limit(
        self, limits: dict[int, RateLimit], user_id: int, per_minute: int
    ) -> RateLimit:
        if len(limits) > 1000:
            # available() drops expired calls, so idle users end up empty.
            for key in [
                key
                for key, limit in limits.items()
                if limit.available() and not limit.calls
            ]:
                del limits[key]
        return limits.setdefault(user_id, RateLimit(per_minute, 60.0, self.clock))

    async def search(self, user_id: int, query: str, page: int = 1) -> dict:
        key = (query.casefold(), page)
        cached = self._cached(key)
        if cached is not None:
            return cached
        user_limit = self._user_limit(self.user_limits, user_id, self.user_per_minute)
        if not user_limit.available() or not self.server_limit.available():
            raise SearchBusy
        user_limit.take()
        self.server_limit.take()
        try:
            payload = await self.fetch(query, page)
        except SearchUnavailable:
            raise
        except (asyncio.TimeoutError, OSError, ValueError) as exc:
            raise SearchUnavailable(type(exc).__name__) from exc
        page_count = (
            _number(payload.get("page_count")) if isinstance(payload, dict) else None
        )
        result = {
            "items": products(payload),
            "page": page,
            "has_next": page < min(MAX_PAGE, int(page_count or 0)),
        }
        self._store(key, self.cache_seconds, result)
        return result

    async def lookup(self, user_id: int, code: str) -> dict | None:
        """The product with this normalized barcode, or None when it is unknown
        or has no usable nutrition."""
        # Search pages start at 1, so page 0 cannot collide with a search.
        key = (code, 0)
        cached = self._cached(key)
        if cached is not None:
            return cached["item"]
        if self.fetch_product is None:
            raise SearchUnavailable("No product lookup")
        user_limit = self._user_limit(
            self.user_product_limits, user_id, self.user_products_per_minute
        )
        if not user_limit.available() or not self.server_product_limit.available():
            raise SearchBusy
        user_limit.take()
        self.server_product_limit.take()
        try:
            hit = await self.fetch_product(code)
        except SearchUnavailable:
            raise
        except (asyncio.TimeoutError, OSError, ValueError) as exc:
            raise SearchUnavailable(type(exc).__name__) from exc
        if isinstance(hit, dict) and isinstance(hit.get("brands"), str):
            # Search lists the brands; here they are one comma-separated text.
            hit = {**hit, "brands": hit["brands"].split(",")}
        item = None if hit is None else product(hit)
        # Someone may add a missing product soon, so remember that for less.
        seconds = self.cache_seconds if item else min(self.cache_seconds, 3600.0)
        self._store(key, seconds, {"item": item})
        return item


class OpenFoodFacts:
    """Fetcher with its own aiohttp session, opened on first use."""

    def __init__(self):
        self.session = None

    async def _get(self, url: str, params: dict, missing: bool = False) -> dict | None:
        """The JSON answer; with ``missing``, None for HTTP 404."""
        from aiohttp import ClientError, ClientSession, ClientTimeout

        if self.session is None:
            self.session = ClientSession(
                headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
                timeout=ClientTimeout(total=8),
            )
        try:
            async with self.session.get(url, params=params) as response:
                if missing and response.status == 404:
                    return None
                if response.status != 200:
                    raise SearchUnavailable(f"HTTP {response.status}")
                return await response.json(content_type=None)
        except ClientError as exc:
            raise SearchUnavailable(type(exc).__name__) from exc

    async def __call__(self, query: str, page: int) -> dict:
        return await self._get(
            SEARCH_URL,
            {
                "q": query,
                "langs": "ru,en",
                "page": str(page),
                "page_size": str(PAGE_SIZE),
                "fields": FIELDS,
            },
        )

    async def product(self, code: str) -> dict | None:
        """``code`` must be digits only (see normalize_barcode)."""
        payload = await self._get(
            PRODUCT_URL.format(code), {"fields": FIELDS}, missing=True
        )
        if payload is None:
            return None
        if not isinstance(payload, dict):
            raise SearchUnavailable("Unexpected product response")
        if payload.get("status") == 0:
            return None
        hit = payload.get("product")
        if not isinstance(hit, dict):
            raise SearchUnavailable("Unexpected product response")
        return {"code": code, **hit}

    async def close(self) -> None:
        if self.session is not None:
            await self.session.close()
            self.session = None
