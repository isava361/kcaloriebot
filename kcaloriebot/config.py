from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping, Optional
from urllib.parse import urlsplit


PHOTO_EFFORTS = ("low", "medium", "high", "xhigh", "max")


class ConfigError(ValueError):
    """Raised when required runtime configuration is missing or invalid."""


@dataclass(frozen=True, repr=False)
class Settings:
    bot_token: str
    database_path: Path
    log_level: int
    miniapp_url: Optional[str] = None
    food_search: bool = True
    anthropic_api_key: Optional[str] = None
    anthropic_workspace_id: Optional[str] = None
    photo_model: str = "claude-haiku-5-5"
    photo_effort: str = "high"
    # The account that may run admin commands, and everyone whose photos and
    # descriptions may be sent to Claude (at the key owner's expense).
    admin_user_id: Optional[int] = None
    ai_user_ids: frozenset[int] = frozenset()

    def __repr__(self) -> str:
        return (
            "Settings(bot_token='<redacted>', "
            f"database_path={self.database_path!r}, log_level={self.log_level!r})"
        )


def _user_ids(name: str, raw: str) -> tuple[int, ...]:
    """Telegram user IDs separated by commas or spaces, in the order given."""
    ids = []
    for part in raw.replace(",", " ").split():
        if not (part.isascii() and part.isdigit() and 0 < int(part) < 2**63):
            raise ConfigError(f"{name} must contain numeric Telegram user IDs.")
        ids.append(int(part))
    return tuple(ids)


def load_settings(environ: Optional[Mapping[str, str]] = None) -> Settings:
    values = os.environ if environ is None else environ
    token = values.get("BOT_TOKEN", "").strip()
    if not token:
        raise ConfigError("BOT_TOKEN is required and cannot be blank.")

    project_root = Path(__file__).resolve().parent.parent
    configured_path = values.get("DATABASE_PATH", "").strip()
    database_path = (
        Path(configured_path).expanduser().resolve()
        if configured_path
        else project_root / "data" / "kcaloriebot.db"
    )

    level_name = values.get("LOG_LEVEL", "INFO").strip().upper()
    log_level = getattr(logging, level_name, None)
    if not isinstance(log_level, int):
        raise ConfigError(f"Invalid LOG_LEVEL: {level_name}")
    miniapp_url = values.get("MINIAPP_URL", "").strip() or None
    if miniapp_url:
        try:
            parsed = urlsplit(miniapp_url)
            valid = (
                parsed.scheme == "https"
                and parsed.hostname
                and not parsed.username
                and not parsed.password
                and not parsed.fragment
            )
        except ValueError:
            valid = False
        if not valid:
            raise ConfigError("MINIAPP_URL must be a public HTTPS URL.")
    food_search = values.get("FOOD_SEARCH", "").strip().lower() or "openfoodfacts"
    if food_search not in ("openfoodfacts", "off"):
        raise ConfigError("FOOD_SEARCH must be 'openfoodfacts' or 'off'.")
    photo_model = values.get("PHOTO_MODEL", "").strip() or "claude-haiku-5-5"
    photo_effort = values.get("PHOTO_EFFORT", "").strip().lower() or "high"
    if photo_effort not in PHOTO_EFFORTS:
        raise ConfigError(f"PHOTO_EFFORT must be one of: {', '.join(PHOTO_EFFORTS)}.")
    admins = _user_ids("ADMIN_USER_ID", values.get("ADMIN_USER_ID", ""))
    if len(admins) > 1:
        raise ConfigError("ADMIN_USER_ID must be a single Telegram user ID.")
    # Without its own list, Claude is available to the administrator only.
    ai_users = _user_ids("AI_USER_IDS", values.get("AI_USER_IDS", "")) or admins
    return Settings(
        bot_token=token,
        database_path=database_path,
        log_level=log_level,
        miniapp_url=miniapp_url,
        food_search=food_search == "openfoodfacts",
        anthropic_api_key=values.get("ANTHROPIC_API_KEY", "").strip() or None,
        anthropic_workspace_id=values.get("ANTHROPIC_WORKSPACE_ID", "").strip() or None,
        photo_model=photo_model,
        photo_effort=photo_effort,
        admin_user_id=admins[0] if admins else None,
        ai_user_ids=frozenset(ai_users),
    )
