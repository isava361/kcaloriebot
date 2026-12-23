from __future__ import annotations

import sqlite3
import time
from dataclasses import astuple, replace
from datetime import date
from pathlib import Path
from typing import Iterable, Optional

from .domain import (
    UNIT_100G,
    UNIT_SERVING,
    DayStats,
    FavoriteFood,
    FoodEntry,
    Goals,
    NotFound,
    NotificationSettings,
    NutritionTotals,
    Page,
    Session,
    SessionState,
    StateConflict,
    Stats,
    ValidationError,
    WeightRecord,
    canonical_timezone,
    check_calories_per_serving,
    check_daily_goal,
    check_goals,
    check_macro,
    check_macro_per_serving,
    check_calories_per_100g,
    check_serving_grams,
    check_weight_kg,
    day_bounds,
    latest_summary_week,
    local_date,
    normalize_food_name,
    per_unit_from_totals,
    reminder_due_day,
    summary_due_week,
    scale_per_100,
    scale_per_serving,
    stored_date,
    validate_macro_sum,
)
from .goal_plan import BodyProfile


SCHEMA_VERSION = 12

# The favorite_foods and sessions nutrition columns keep their historical
# *_per_100g names; for unit = 'serving' rows they hold per-serving values.
_FAVORITES_DDL = """
CREATE TABLE {name} (
    favorite_id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
    name TEXT NOT NULL CHECK (length(trim(name)) BETWEEN 1 AND 200),
    name_key TEXT NOT NULL,
    unit TEXT NOT NULL DEFAULT '100g' CHECK (unit IN ('100g', 'serving')),
    serving_grams REAL NULL
        CHECK (serving_grams IS NULL OR (serving_grams > 0 AND serving_grams < 1e308)),
    calories_per_100g REAL NOT NULL
        CHECK (calories_per_100g >= 0 AND calories_per_100g < 1e308),
    protein_per_100g REAL NULL
        CHECK (protein_per_100g IS NULL OR (protein_per_100g >= 0 AND protein_per_100g < 1e308)),
    fat_per_100g REAL NULL
        CHECK (fat_per_100g IS NULL OR (fat_per_100g >= 0 AND fat_per_100g < 1e308)),
    carbs_per_100g REAL NULL
        CHECK (carbs_per_100g IS NULL OR (carbs_per_100g >= 0 AND carbs_per_100g < 1e308)),
    created_at_utc INTEGER NOT NULL,
    updated_at_utc INTEGER NOT NULL,
    CHECK (
        unit = 'serving' OR (
            coalesce(protein_per_100g, 0) <= 100 AND
            coalesce(fat_per_100g, 0) <= 100 AND
            coalesce(carbs_per_100g, 0) <= 100 AND
            coalesce(protein_per_100g, 0) +
            coalesce(fat_per_100g, 0) +
            coalesce(carbs_per_100g, 0) <= 100.000001
        )
    ),
    UNIQUE (user_id, favorite_id)
);
"""

_ENTRIES_DDL = """
CREATE TABLE {name} (
    entry_id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
    eaten_at_utc INTEGER NOT NULL CHECK (typeof(eaten_at_utc) = 'integer'),
    name TEXT NULL CHECK (name IS NULL OR length(trim(name)) BETWEEN 1 AND 200),
    grams REAL NULL CHECK (grams IS NULL OR (grams > 0 AND grams < 1e308)),
    servings REAL NULL CHECK (servings IS NULL OR (servings > 0 AND servings < 1e308)),
    calories REAL NOT NULL CHECK (calories >= 0 AND calories < 1e308),
    protein REAL NULL CHECK (protein IS NULL OR (protein >= 0 AND protein < 1e308)),
    fat REAL NULL CHECK (fat IS NULL OR (fat >= 0 AND fat < 1e308)),
    carbs REAL NULL CHECK (carbs IS NULL OR (carbs >= 0 AND carbs < 1e308)),
    CHECK (grams IS NOT NULL OR servings IS NOT NULL)
);
"""

_SESSIONS_DDL = """
CREATE TABLE {name} (
    user_id INTEGER NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
    chat_id INTEGER NOT NULL,
    state TEXT NOT NULL,
    draft_name TEXT NULL CHECK (draft_name IS NULL OR length(trim(draft_name)) BETWEEN 1 AND 200),
    draft_unit TEXT NOT NULL DEFAULT '100g' CHECK (draft_unit IN ('100g', 'serving')),
    draft_servings REAL NULL
        CHECK (draft_servings IS NULL OR (draft_servings > 0 AND draft_servings < 1e308)),
    calories_per_100g REAL NULL
        CHECK (calories_per_100g IS NULL OR (calories_per_100g >= 0 AND calories_per_100g < 1e308)),
    serving_grams REAL NULL
        CHECK (serving_grams IS NULL OR (serving_grams > 0 AND serving_grams < 1e308)),
    protein_per_100g REAL NULL
        CHECK (protein_per_100g IS NULL OR (protein_per_100g >= 0 AND protein_per_100g < 1e308)),
    fat_per_100g REAL NULL
        CHECK (fat_per_100g IS NULL OR (fat_per_100g >= 0 AND fat_per_100g < 1e308)),
    carbs_per_100g REAL NULL
        CHECK (carbs_per_100g IS NULL OR (carbs_per_100g >= 0 AND carbs_per_100g < 1e308)),
    selected_favorite_id INTEGER NULL,
    selected_nutrient TEXT NULL
        CHECK (selected_nutrient IS NULL OR selected_nutrient IN ('calories', 'protein', 'fat', 'carbs')),
    selected_entry_id INTEGER NULL,
    prompt_pending INTEGER NOT NULL DEFAULT 0 CHECK (prompt_pending IN (0, 1)),
    last_message_id INTEGER NULL,
    revision INTEGER NOT NULL DEFAULT 0,
    updated_at_utc INTEGER NOT NULL,
    PRIMARY KEY (user_id, chat_id),
    FOREIGN KEY (user_id, selected_favorite_id)
        REFERENCES favorite_foods(user_id, favorite_id) ON DELETE CASCADE
);
"""

_WEIGHTS_DDL = """
CREATE TABLE {name} (
    weight_id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
    measured_at_utc INTEGER NOT NULL CHECK (typeof(measured_at_utc) = 'integer'),
    weight_kg REAL NOT NULL CHECK (weight_kg > 0 AND weight_kg <= 1000)
);
"""

_INDEXES_SQL = """
CREATE INDEX food_entries_user_time_idx
    ON food_entries(user_id, eaten_at_utc DESC, entry_id DESC);
CREATE INDEX favorites_user_id_idx
    ON favorite_foods(user_id, favorite_id DESC);
CREATE INDEX favorites_user_name_idx
    ON favorite_foods(user_id, name_key, favorite_id DESC);
CREATE INDEX sessions_updated_idx ON sessions(updated_at_utc);
CREATE INDEX weights_user_time_idx
    ON weights(user_id, measured_at_utc DESC, weight_id DESC);
"""

# Migration scripts carry no BEGIN/COMMIT: Database.initialize runs each one
# inside the write transaction in which it re-checked the schema version.
SCHEMA = (
    """
CREATE TABLE users (
    user_id INTEGER PRIMARY KEY,
    timezone TEXT NULL CHECK (timezone IS NULL OR length(timezone) BETWEEN 1 AND 128),
    daily_calorie_goal REAL NULL CHECK (daily_calorie_goal IS NULL OR (daily_calorie_goal > 0 AND daily_calorie_goal <= 50000)),
    created_at_utc INTEGER NOT NULL,
    updated_at_utc INTEGER NOT NULL
);
"""
    + _FAVORITES_DDL.format(name="favorite_foods")
    + _ENTRIES_DDL.format(name="food_entries")
    + _SESSIONS_DDL.format(name="sessions")
    + _WEIGHTS_DDL.format(name="weights")
    + _INDEXES_SQL
    + """
PRAGMA user_version = 4;
"""
)

# v3 -> v4 rebuilds tables whose CHECK constraints changed. It runs with
# foreign keys off; new tables are created under a suffix, filled, and swapped
# in so foreign-key clauses in other tables keep referencing the right names.
_MIGRATE_V3_TO_V4 = (
    _ENTRIES_DDL.format(name="food_entries_v4")
    + """
INSERT INTO food_entries_v4(
    entry_id, user_id, eaten_at_utc, name, grams, servings,
    calories, protein, fat, carbs
)
SELECT entry_id, user_id, eaten_at_utc, name, grams, NULL,
       calories, protein, fat, carbs
FROM food_entries;
DROP TABLE food_entries;
ALTER TABLE food_entries_v4 RENAME TO food_entries;
"""
    + _FAVORITES_DDL.format(name="favorite_foods_v4")
    + """
INSERT INTO favorite_foods_v4(
    favorite_id, user_id, name, name_key, unit, serving_grams,
    calories_per_100g, protein_per_100g, fat_per_100g, carbs_per_100g,
    created_at_utc, updated_at_utc
)
SELECT favorite_id, user_id, name, name_key, '100g', NULL,
       calories_per_100g, protein_per_100g, fat_per_100g, carbs_per_100g,
       created_at_utc, updated_at_utc
FROM favorite_foods;
DROP TABLE favorite_foods;
ALTER TABLE favorite_foods_v4 RENAME TO favorite_foods;
"""
    + _SESSIONS_DDL.format(name="sessions_v4")
    + """
INSERT INTO sessions_v4(
    user_id, chat_id, state, draft_name, draft_unit, draft_servings,
    calories_per_100g, serving_grams, protein_per_100g, fat_per_100g,
    carbs_per_100g, selected_favorite_id, selected_nutrient, selected_entry_id,
    prompt_pending, last_message_id, revision, updated_at_utc
)
SELECT user_id, chat_id, state, draft_name, '100g', NULL,
       calories_per_100g, serving_grams, protein_per_100g, fat_per_100g,
       carbs_per_100g, selected_favorite_id, selected_nutrient, selected_entry_id,
       prompt_pending, last_message_id, revision, updated_at_utc
FROM sessions;
DROP TABLE sessions;
ALTER TABLE sessions_v4 RENAME TO sessions;
"""
    + _WEIGHTS_DDL.format(name="weights")
    + _INDEXES_SQL
    + """
PRAGMA user_version = 4;
"""
)


# Recipes are edited in the Mini App. Each one publishes its per-100g values of
# the cooked dish to a linked favorite, so the chat bot can log portions too;
# deleting that favorite in the bot only unlinks it until the recipe is saved.
# Ingredient values are per 100g, weighed raw.
_MIGRATE_V8_TO_V9 = """
CREATE TABLE IF NOT EXISTS recipes (
    recipe_id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
    name TEXT NOT NULL CHECK (length(trim(name)) BETWEEN 1 AND 200),
    name_key TEXT NOT NULL,
    cooked_grams REAL NULL
        CHECK (cooked_grams IS NULL OR (cooked_grams > 0 AND cooked_grams < 1e308)),
    favorite_id INTEGER NULL
        REFERENCES favorite_foods(favorite_id) ON DELETE SET NULL,
    created_at_utc INTEGER NOT NULL,
    updated_at_utc INTEGER NOT NULL,
    UNIQUE (user_id, name_key)
);
CREATE TABLE IF NOT EXISTS recipe_ingredients (
    recipe_id INTEGER NOT NULL REFERENCES recipes(recipe_id) ON DELETE CASCADE,
    position INTEGER NOT NULL CHECK (position >= 0),
    name TEXT NOT NULL CHECK (length(trim(name)) BETWEEN 1 AND 200),
    name_key TEXT NOT NULL,
    grams REAL NOT NULL CHECK (grams > 0 AND grams < 1e308),
    calories_per_100g REAL NOT NULL
        CHECK (calories_per_100g >= 0 AND calories_per_100g < 1e308),
    protein_per_100g REAL NULL
        CHECK (protein_per_100g IS NULL OR (protein_per_100g >= 0 AND protein_per_100g <= 100)),
    fat_per_100g REAL NULL
        CHECK (fat_per_100g IS NULL OR (fat_per_100g >= 0 AND fat_per_100g <= 100)),
    carbs_per_100g REAL NULL
        CHECK (carbs_per_100g IS NULL OR (carbs_per_100g >= 0 AND carbs_per_100g <= 100)),
    PRIMARY KEY (recipe_id, position)
);
CREATE INDEX IF NOT EXISTS recipes_user_updated_idx
    ON recipes(user_id, updated_at_utc DESC, recipe_id DESC);
CREATE INDEX IF NOT EXISTS recipes_favorite_idx ON recipes(favorite_id);
PRAGMA user_version = 9;
"""

# One favorite per name and owner, so saving a name twice (a double tap, the
# bot and the Mini App at once) updates instead of duplicating. The v9 -> v10
# migration first resolves existing duplicates; see
# Database._enforce_unique_favorite_names.
_FAVORITES_UNIQUE_NAME_SQL = """
CREATE UNIQUE INDEX IF NOT EXISTS favorites_user_name_key_idx
    ON favorite_foods(user_id, name_key)
"""


_FAVORITE_VALUE_COLUMNS = (
    "unit",
    "serving_grams",
    "calories_per_100g",
    "protein_per_100g",
    "fat_per_100g",
    "carbs_per_100g",
)


def _execute_script(connection: sqlite3.Connection, script: str) -> None:
    """Run a multi-statement script inside the caller's transaction.

    executescript() would COMMIT the open transaction first, releasing the
    write lock under which the schema version was checked.
    """
    statement = ""
    for line in script.splitlines(keepends=True):
        statement += line
        if sqlite3.complete_statement(statement):
            connection.execute(statement)
            statement = ""
    if statement.strip():
        raise ValueError("Incomplete SQL statement in a schema script")


# --- v10 -> v11: macro goals, evening reminder and weekly summary -----------
# Macro goals sit next to the calorie goal. reminder_minute is the local time
# of day (minutes after midnight) of the evening reminder, NULL when off.
# reminder_sent_day / summary_sent_week record the last local day / week
# (ISO date of its Monday) that was handled, so "already sent" survives
# restarts and is decided from the database rather than process memory.
# Columns that already exist are skipped (like v7 -> v8), so re-running the
# chain over a database whose user_version was lowered stays idempotent.
_V11_USER_COLUMNS = {
    "protein_goal": "REAL NULL CHECK (protein_goal IS NULL "
    "OR (protein_goal > 0 AND protein_goal <= 2000))",
    "fat_goal": "REAL NULL CHECK (fat_goal IS NULL "
    "OR (fat_goal > 0 AND fat_goal <= 2000))",
    "carbs_goal": "REAL NULL CHECK (carbs_goal IS NULL "
    "OR (carbs_goal > 0 AND carbs_goal <= 2000))",
    "reminder_minute": "INTEGER NULL CHECK (reminder_minute IS NULL "
    "OR reminder_minute BETWEEN 0 AND 1439)",
    "reminder_sent_day": "TEXT NULL",
    "weekly_summary": "INTEGER NOT NULL DEFAULT 0 CHECK (weekly_summary IN (0, 1))",
    "summary_sent_week": "TEXT NULL",
}


def _upgrade_v10_to_v11(connection: sqlite3.Connection) -> None:
    """Runs inside the caller's write transaction, like every migration step."""
    existing = {row[1] for row in connection.execute("PRAGMA table_info(users)")}
    for column, definition in _V11_USER_COLUMNS.items():
        if column not in existing:
            connection.execute(f"ALTER TABLE users ADD COLUMN {column} {definition}")
    connection.execute("PRAGMA user_version = 11")


# --- end v10 -> v11 --------------------------------------------------------


# --- v11 -> v12: body profile for the goal calculator ----------------------
# What the Mini App needs to suggest a calorie goal: either all six are set or
# none is (set_body_profile writes them together). The weight itself comes from
# the weight log. Existing columns are skipped, as in v10 -> v11.
_V12_USER_COLUMNS = {
    "body_sex": "TEXT NULL CHECK (body_sex IS NULL OR body_sex IN ('male', 'female'))",
    "body_birth_year": "INTEGER NULL CHECK (body_birth_year IS NULL "
    "OR body_birth_year BETWEEN 1900 AND 2200)",
    "body_height_cm": "REAL NULL CHECK (body_height_cm IS NULL "
    "OR (body_height_cm >= 50 AND body_height_cm <= 300))",
    "body_activity": "TEXT NULL CHECK (body_activity IS NULL OR body_activity IN "
    "('sedentary', 'light', 'moderate', 'high', 'very_high'))",
    "body_target": "TEXT NULL CHECK (body_target IS NULL "
    "OR body_target IN ('lose', 'keep', 'gain'))",
    "body_rate_kg_week": "REAL NULL CHECK (body_rate_kg_week IS NULL "
    "OR (body_rate_kg_week >= 0 AND body_rate_kg_week <= 1))",
}


def _upgrade_v11_to_v12(connection: sqlite3.Connection) -> None:
    """Runs inside the caller's write transaction, like every migration step."""
    existing = {row[1] for row in connection.execute("PRAGMA table_info(users)")}
    for column, definition in _V12_USER_COLUMNS.items():
        if column not in existing:
            connection.execute(f"ALTER TABLE users ADD COLUMN {column} {definition}")
    connection.execute("PRAGMA user_version = 12")


# --- end v11 -> v12 --------------------------------------------------------


def name_filter(query: str, column: str) -> tuple[str, list[str]]:
    """SQL matching every word fragment of query in a casefolded name column,
    in any order; SQL wildcards in the query stay literal."""
    terms = tuple(dict.fromkeys(query.casefold().split())) or ("",)
    patterns = [
        "%" + term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        for term in terms
    ]
    conditions = " AND ".join(f"{column} LIKE ? ESCAPE '\\'" for _ in terms)
    return conditions, patterns


class _ClosingConnection(sqlite3.Connection):
    def __exit__(self, exc_type: object, exc_value: object, traceback: object) -> bool:
        try:
            return bool(super().__exit__(exc_type, exc_value, traceback))
        finally:
            self.close()


class Database:
    def __init__(self, path: Path | str):
        self.path = Path(path)

    def initialize(self) -> None:
        """Create or migrate the schema; safe to run from several processes.

        The bot and the Mini App server may start together. Every step takes
        the write lock and re-reads the version under it, so a process that
        lost the race finds the step done and moves on instead of repeating
        DDL that already ran.
        """
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as connection:
            self._enable_wal(connection)
            connection.execute("PRAGMA synchronous = NORMAL")
            while self._migrate_step(connection):
                pass

    @staticmethod
    def _enable_wal(connection: sqlite3.Connection) -> None:
        # Leaving rollback-journal mode needs a moment of exclusive access,
        # and SQLite reports a busy database here at once instead of waiting
        # through busy_timeout; so wait for the other process by hand.
        deadline = time.monotonic() + 5.0
        while True:
            try:
                connection.execute("PRAGMA journal_mode = WAL")
                return
            except sqlite3.OperationalError as exc:
                if "locked" not in str(exc) or time.monotonic() > deadline:
                    raise
                time.sleep(0.05)

    @staticmethod
    def _user_version(connection: sqlite3.Connection) -> int:
        return int(connection.execute("PRAGMA user_version").fetchone()[0])

    def _migrate_step(self, connection: sqlite3.Connection) -> bool:
        """Apply the next migration step; False once the schema is current."""
        expected = self._user_version(connection)
        if expected == SCHEMA_VERSION:
            return False
        # Table rebuilds need foreign keys off, and legacy rename semantics so
        # swapping the new tables in does not rewrite other tables' foreign-key
        # clauses. Both pragmas must be set outside a transaction.
        rebuild = expected == 3
        if rebuild:
            connection.execute("PRAGMA foreign_keys = OFF")
            connection.execute("PRAGMA legacy_alter_table = ON")
        try:
            connection.execute("BEGIN IMMEDIATE")
            try:
                version = self._user_version(connection)
                # Another process may have migrated while this one waited for
                # the lock; then there is nothing to do but look again.
                if version == expected:
                    self._apply_migration(connection, version)
                connection.commit()
            except BaseException:
                connection.rollback()
                raise
        finally:
            if rebuild:
                connection.execute("PRAGMA legacy_alter_table = OFF")
                connection.execute("PRAGMA foreign_keys = ON")
        return True

    @classmethod
    def _apply_migration(cls, connection: sqlite3.Connection, version: int) -> None:
        """Move the schema one step on, inside the caller's write transaction."""
        if version == 0:
            tables = connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
            ).fetchall()
            if tables:
                raise RuntimeError(
                    "The database has an unsupported legacy schema. "
                    "Back it up and use a new DATABASE_PATH for the Python version."
                )
            _execute_script(connection, SCHEMA)
        elif version in (1, 2):
            cls._upgrade_v1_v2_to_v3(connection)
        elif version == 3:
            _execute_script(connection, _MIGRATE_V3_TO_V4)
            # Checked before COMMIT: a failed check must leave the database at
            # version 3 for the backup restore, not as an accepted version 4.
            if connection.execute("PRAGMA foreign_key_check").fetchall():
                raise RuntimeError(
                    "Schema migration produced foreign key violations; "
                    "restore the pre-update backup."
                )
        elif version == 4:
            _execute_script(
                connection,
                """
                ALTER TABLE sessions ADD COLUMN return_day TEXT NULL;
                ALTER TABLE sessions ADD COLUMN return_offset INTEGER NOT NULL DEFAULT 0;
                ALTER TABLE sessions ADD COLUMN selected_weight_id INTEGER NULL;
                ALTER TABLE sessions ADD COLUMN prompt_text TEXT NULL;
                PRAGMA user_version = 5;
                """,
            )
        elif version == 5:
            _execute_script(
                connection,
                """
                    CREATE TABLE IF NOT EXISTS web_operations (
                        user_id INTEGER NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
                        operation_key TEXT NOT NULL,
                        request_hash TEXT NOT NULL,
                        response_json TEXT NOT NULL,
                        created_at_utc INTEGER NOT NULL,
                        PRIMARY KEY (user_id, operation_key)
                    );
                    CREATE TABLE IF NOT EXISTS web_deleted_entries (
                        user_id INTEGER NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
                        entry_id INTEGER NOT NULL,
                        entry_json TEXT NOT NULL,
                        deleted_at_utc INTEGER NOT NULL,
                        PRIMARY KEY (user_id, entry_id)
                    );
                    PRAGMA user_version = 6;
                """,
            )
        elif version == 6:
            _execute_script(
                connection,
                """
                    CREATE TABLE IF NOT EXISTS health_connections (
                        user_id INTEGER PRIMARY KEY REFERENCES users(user_id) ON DELETE CASCADE,
                        token_hash TEXT UNIQUE,
                        start_utc INTEGER NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS health_samples (
                        user_id INTEGER NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
                        sample_id TEXT NOT NULL,
                        payload_json TEXT NOT NULL,
                        receipt TEXT NOT NULL UNIQUE,
                        state TEXT NOT NULL CHECK (state IN ('pending', 'confirmed')),
                        PRIMARY KEY (user_id, sample_id)
                    );
                    CREATE UNIQUE INDEX IF NOT EXISTS health_one_pending
                        ON health_samples(user_id) WHERE state = 'pending';
                    PRAGMA user_version = 7;
                """,
            )
        elif version == 7:
            health_columns = {
                row[1]
                for row in connection.execute("PRAGMA table_info(health_connections)")
            }
            if "end_utc" not in health_columns:
                connection.execute(
                    "ALTER TABLE health_connections ADD COLUMN end_utc INTEGER NULL"
                )
            connection.execute("PRAGMA user_version = 8")
        elif version == 8:
            _execute_script(connection, _MIGRATE_V8_TO_V9)
        elif version == 9:
            cls._enforce_unique_favorite_names(connection)
            connection.execute("PRAGMA user_version = 10")
        elif version == 10:
            _upgrade_v10_to_v11(connection)
        elif version == 11:
            _upgrade_v11_to_v12(connection)
        else:
            raise RuntimeError(
                f"Unsupported database schema version {version}; expected {SCHEMA_VERSION}."
            )

    @staticmethod
    def _upgrade_v1_v2_to_v3(connection: sqlite3.Connection) -> None:
        session_columns = {
            row[1] for row in connection.execute("PRAGMA table_info(sessions)")
        }
        if "prompt_pending" not in session_columns:
            connection.execute(
                "ALTER TABLE sessions ADD COLUMN prompt_pending INTEGER "
                "NOT NULL DEFAULT 0 CHECK (prompt_pending IN (0, 1))"
            )
        if "last_message_id" not in session_columns:
            connection.execute(
                "ALTER TABLE sessions ADD COLUMN last_message_id INTEGER NULL"
            )
        if "selected_entry_id" not in session_columns:
            connection.execute(
                "ALTER TABLE sessions ADD COLUMN selected_entry_id INTEGER NULL"
            )
        user_columns = {
            row[1] for row in connection.execute("PRAGMA table_info(users)")
        }
        if "daily_calorie_goal" not in user_columns:
            connection.execute(
                "ALTER TABLE users ADD COLUMN daily_calorie_goal REAL "
                "NULL CHECK (daily_calorie_goal IS NULL OR "
                "(daily_calorie_goal > 0 AND daily_calorie_goal <= 50000))"
            )
        connection.execute("PRAGMA user_version = 3")

    @classmethod
    def _enforce_unique_favorite_names(cls, connection: sqlite3.Connection) -> int:
        """Resolve favorites that share an owner and name, then forbid them.

        Per name, the favorite a recipe publishes to survives, else the newest
        one: the row the bot already found by that name and updated on save.
        Each other row with the very same values as a row kept so far is
        merged into it (the sessions and recipes that pointed at it move
        over), which loses nothing. A row with values of its own is kept under
        a free numbered name, "Rice (2)", where the owner sees it and decides.
        Returns how many rows were merged away.
        """
        merged = 0
        groups = connection.execute(
            """
            SELECT user_id, name_key FROM favorite_foods
            GROUP BY user_id, name_key HAVING count(*) > 1
            """
        ).fetchall()
        for user_id, name_key in groups:
            survivor, *duplicates = connection.execute(
                """
                SELECT * FROM favorite_foods AS f
                WHERE user_id = ? AND name_key = ?
                ORDER BY EXISTS (
                    SELECT 1 FROM recipes AS r WHERE r.favorite_id = f.favorite_id
                ) DESC, favorite_id DESC
                """,
                (user_id, name_key),
            ).fetchall()
            kept = [survivor]
            for duplicate in duplicates:
                same = next(
                    (
                        row
                        for row in kept
                        if all(
                            row[column] == duplicate[column]
                            for column in _FAVORITE_VALUE_COLUMNS
                        )
                    ),
                    None,
                )
                if same is not None:
                    cls._merge_favorite(
                        connection,
                        user_id,
                        duplicate["favorite_id"],
                        same["favorite_id"],
                    )
                    merged += 1
                else:
                    name = cls._free_favorite_name(
                        connection, user_id, duplicate["name"]
                    )
                    connection.execute(
                        "UPDATE favorite_foods SET name = ?, name_key = ? WHERE favorite_id = ?",
                        (name, name.casefold(), duplicate["favorite_id"]),
                    )
                    kept.append(duplicate)
        connection.execute(_FAVORITES_UNIQUE_NAME_SQL)
        return merged

    @staticmethod
    def _free_favorite_name(
        connection: sqlite3.Connection, user_id: int, name: str
    ) -> str:
        number = 2
        while True:
            suffix = f" ({number})"
            candidate = name[: 200 - len(suffix)].rstrip() + suffix
            taken = connection.execute(
                "SELECT 1 FROM favorite_foods WHERE user_id = ? AND name_key = ?",
                (user_id, candidate.casefold()),
            ).fetchone()
            if taken is None:
                return candidate
            number += 1

    @staticmethod
    def _merge_favorite(
        connection: sqlite3.Connection,
        user_id: int,
        duplicate_id: int,
        survivor_id: int,
    ) -> None:
        """Delete a favorite after pointing what referenced it at survivor_id.

        Bot sessions follow it; the revision bump makes a handler that still
        holds the old session see a changed workflow rather than write the
        deleted id back. A recipe follows it unless the survivor already
        belongs to another recipe; then the foreign key unlinks the recipe,
        as deleting a recipe's favorite in the bot does.
        """
        connection.execute(
            """
            UPDATE sessions SET selected_favorite_id = ?, revision = revision + 1
            WHERE user_id = ? AND selected_favorite_id = ?
            """,
            (survivor_id, user_id, duplicate_id),
        )
        connection.execute(
            """
            UPDATE recipes SET favorite_id = ?
            WHERE favorite_id = ?
              AND NOT EXISTS (SELECT 1 FROM recipes WHERE favorite_id = ?)
            """,
            (survivor_id, duplicate_id, survivor_id),
        )
        connection.execute(
            "DELETE FROM favorite_foods WHERE user_id = ? AND favorite_id = ?",
            (user_id, duplicate_id),
        )

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(
            self.path,
            timeout=5.0,
            isolation_level=None,
            factory=_ClosingConnection,
        )
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA busy_timeout = 5000")
        connection.execute("PRAGMA synchronous = NORMAL")
        return connection

    @staticmethod
    def now_epoch() -> int:
        return int(time.time())

    def foreign_keys_enabled(self) -> bool:
        with self._connect() as connection:
            return bool(connection.execute("PRAGMA foreign_keys").fetchone()[0])

    def ensure_user(self, user_id: int, now_utc: Optional[int] = None) -> None:
        now = self.now_epoch() if now_utc is None else now_utc
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO users(user_id, timezone, created_at_utc, updated_at_utc)
                VALUES (?, NULL, ?, ?)
                ON CONFLICT(user_id) DO NOTHING
                """,
                (user_id, now, now),
            )

    def list_users(self) -> list[tuple[int, int, int]]:
        """Every user as (user_id, created_at_utc, entry_count), oldest first."""
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT users.user_id, users.created_at_utc,
                       (SELECT COUNT(*) FROM food_entries
                        WHERE food_entries.user_id = users.user_id) AS entry_count
                FROM users
                ORDER BY users.created_at_utc, users.user_id
                """
            ).fetchall()
        return [
            (row["user_id"], row["created_at_utc"], row["entry_count"]) for row in rows
        ]

    def get_timezone(self, user_id: int) -> Optional[str]:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT timezone FROM users WHERE user_id = ?", (user_id,)
            ).fetchone()
        return None if row is None else row["timezone"]

    def set_timezone(
        self, user_id: int, timezone_name: str, now_utc: Optional[int] = None
    ) -> None:
        timezone_name = canonical_timezone(timezone_name)
        now = self.now_epoch() if now_utc is None else now_utc
        self.ensure_user(user_id, now)
        with self._connect() as connection:
            cursor = connection.execute(
                "UPDATE users SET timezone = ?, updated_at_utc = ? WHERE user_id = ?",
                (timezone_name, now, user_id),
            )
            if cursor.rowcount != 1:
                raise NotFound("User not found")

    def complete_timezone_session(
        self,
        session: Session,
        timezone_name: str,
        now_utc: Optional[int] = None,
    ) -> None:
        if session.state != SessionState.WAIT_TIMEZONE:
            raise StateConflict("Timezone workflow is not active")
        canonical = canonical_timezone(timezone_name)
        now = self.now_epoch() if now_utc is None else now_utc
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            self._assert_session(connection, session)
            cursor = connection.execute(
                "UPDATE users SET timezone = ?, updated_at_utc = ? WHERE user_id = ?",
                (canonical, now, session.user_id),
            )
            if cursor.rowcount != 1:
                raise NotFound("User not found")
            self._delete_exact_session(connection, session)
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def get_daily_goal(self, user_id: int) -> Optional[float]:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT daily_calorie_goal FROM users WHERE user_id = ?", (user_id,)
            ).fetchone()
        return None if row is None else row["daily_calorie_goal"]

    def set_daily_goal(
        self, user_id: int, goal: Optional[float], now_utc: Optional[int] = None
    ) -> None:
        if goal is not None:
            check_daily_goal(goal)
        now = self.now_epoch() if now_utc is None else now_utc
        with self._connect() as connection:
            cursor = connection.execute(
                "UPDATE users SET daily_calorie_goal = ?, updated_at_utc = ? "
                "WHERE user_id = ?",
                (goal, now, user_id),
            )
            if cursor.rowcount != 1:
                raise NotFound("User not found")

    def complete_goal_session(
        self,
        session: Session,
        goal: Optional[float],
        now_utc: Optional[int] = None,
    ) -> None:
        if session.state != SessionState.WAIT_GOAL:
            raise StateConflict("Goal workflow is not active")
        if goal is not None:
            check_daily_goal(goal)
        now = self.now_epoch() if now_utc is None else now_utc
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            self._assert_session(connection, session)
            cursor = connection.execute(
                "UPDATE users SET daily_calorie_goal = ?, updated_at_utc = ? "
                "WHERE user_id = ?",
                (goal, now, session.user_id),
            )
            if cursor.rowcount != 1:
                raise NotFound("User not found")
            self._delete_exact_session(connection, session)
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def get_goals(self, user_id: int) -> Goals:
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT daily_calorie_goal, protein_goal, fat_goal, carbs_goal
                FROM users WHERE user_id = ?
                """,
                (user_id,),
            ).fetchone()
        if row is None:
            return Goals()
        return Goals(
            row["daily_calorie_goal"],
            row["protein_goal"],
            row["fat_goal"],
            row["carbs_goal"],
        )

    @staticmethod
    def _write_goals(
        connection: sqlite3.Connection, user_id: int, goals: Goals, now: int
    ) -> None:
        check_goals(goals)
        cursor = connection.execute(
            """
            UPDATE users SET daily_calorie_goal = ?, protein_goal = ?,
                fat_goal = ?, carbs_goal = ?, updated_at_utc = ?
            WHERE user_id = ?
            """,
            (goals.calories, goals.protein, goals.fat, goals.carbs, now, user_id),
        )
        if cursor.rowcount != 1:
            raise NotFound("User not found")

    def set_goals(
        self, user_id: int, goals: Goals, now_utc: Optional[int] = None
    ) -> Goals:
        """Replace all daily goals at once."""
        now = self.now_epoch() if now_utc is None else now_utc
        with self._connect() as connection:
            self._write_goals(connection, user_id, goals, now)
        return goals

    def complete_goals_session(
        self,
        session: Session,
        changes: Optional[dict[str, Optional[float]]],
        now_utc: Optional[int] = None,
    ) -> Goals:
        """Apply goal changes from the goal prompt; None removes every goal.

        Nutrients missing from ``changes`` keep their current goal.
        """
        if session.state != SessionState.WAIT_GOAL:
            raise StateConflict("Goal workflow is not active")
        now = self.now_epoch() if now_utc is None else now_utc
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            self._assert_session(connection, session)
            row = connection.execute(
                """
                SELECT daily_calorie_goal, protein_goal, fat_goal, carbs_goal
                FROM users WHERE user_id = ?
                """,
                (session.user_id,),
            ).fetchone()
            if row is None:
                raise NotFound("User not found")
            current = Goals(*row)
            goals = Goals() if changes is None else current.merged(changes)
            self._write_goals(connection, session.user_id, goals, now)
            self._delete_exact_session(connection, session)
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()
        return goals

    def start_session(
        self,
        user_id: int,
        chat_id: int,
        state: SessionState,
        now_utc: Optional[int] = None,
        **values: object,
    ) -> Session:
        now = self.now_epoch() if now_utc is None else now_utc
        self.ensure_user(user_id, now)
        session = Session(
            user_id=user_id,
            chat_id=chat_id,
            state=state,
            updated_at_utc=now,
            **values,
        )
        columns = self._session_columns(session)
        with self._connect() as connection:
            try:
                connection.execute(
                    """
                    INSERT INTO sessions(
                        user_id, chat_id, state, draft_name, draft_unit,
                        draft_servings, calories_per_100g, serving_grams,
                        protein_per_100g, fat_per_100g, carbs_per_100g,
                        selected_favorite_id, selected_nutrient, selected_entry_id,
                        prompt_pending, last_message_id, revision, updated_at_utc,
                        return_day, return_offset, selected_weight_id, prompt_text
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?)
                    ON CONFLICT(user_id, chat_id) DO UPDATE SET
                        state = excluded.state,
                        draft_name = excluded.draft_name,
                        draft_unit = excluded.draft_unit,
                        draft_servings = excluded.draft_servings,
                        calories_per_100g = excluded.calories_per_100g,
                        serving_grams = excluded.serving_grams,
                        protein_per_100g = excluded.protein_per_100g,
                        fat_per_100g = excluded.fat_per_100g,
                        carbs_per_100g = excluded.carbs_per_100g,
                        selected_favorite_id = excluded.selected_favorite_id,
                        selected_nutrient = excluded.selected_nutrient,
                        selected_entry_id = excluded.selected_entry_id,
                        prompt_pending = excluded.prompt_pending,
                        last_message_id = excluded.last_message_id,
                        revision = sessions.revision + 1,
                        updated_at_utc = excluded.updated_at_utc,
                        return_day = excluded.return_day,
                        return_offset = excluded.return_offset,
                        selected_weight_id = excluded.selected_weight_id,
                        prompt_text = excluded.prompt_text
                    """,
                    columns,
                )
            except sqlite3.IntegrityError as exc:
                if session.selected_favorite_id is not None:
                    owned = connection.execute(
                        """
                        SELECT 1 FROM favorite_foods
                        WHERE user_id = ? AND favorite_id = ?
                        """,
                        (session.user_id, session.selected_favorite_id),
                    ).fetchone()
                    if owned is None:
                        raise NotFound("Favorite not found") from exc
                raise
        stored = self.get_session(user_id, chat_id)
        if stored is None:
            raise StateConflict("Session was not created")
        return stored

    def get_session(self, user_id: int, chat_id: int) -> Optional[Session]:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM sessions WHERE user_id = ? AND chat_id = ?",
                (user_id, chat_id),
            ).fetchone()
        return None if row is None else self._row_to_session(row)

    def update_session(self, previous: Session, updated: Session) -> Session:
        if (previous.user_id, previous.chat_id) != (updated.user_id, updated.chat_id):
            raise ValueError("Session identity cannot change")
        now = updated.updated_at_utc or self.now_epoch()
        values = (
            updated.state.value,
            updated.draft_name,
            updated.draft_unit,
            updated.draft_servings,
            updated.calories_per_100g,
            updated.serving_grams,
            updated.protein_per_100g,
            updated.fat_per_100g,
            updated.carbs_per_100g,
            updated.selected_favorite_id,
            updated.selected_nutrient,
            updated.selected_entry_id,
            int(updated.prompt_pending),
            updated.last_message_id,
            updated.return_day,
            updated.return_offset,
            updated.selected_weight_id,
            updated.prompt_text,
            now,
            previous.user_id,
            previous.chat_id,
            previous.state.value,
            previous.revision,
        )
        with self._connect() as connection:
            cursor = connection.execute(
                """
                UPDATE sessions SET
                    state = ?, draft_name = ?, draft_unit = ?, draft_servings = ?,
                    calories_per_100g = ?, serving_grams = ?,
                    protein_per_100g = ?, fat_per_100g = ?, carbs_per_100g = ?,
                    selected_favorite_id = ?, selected_nutrient = ?,
                    selected_entry_id = ?, prompt_pending = ?, last_message_id = ?,
                    return_day = ?, return_offset = ?, selected_weight_id = ?, prompt_text = ?,
                    revision = revision + 1, updated_at_utc = ?
                WHERE user_id = ? AND chat_id = ? AND state = ? AND revision = ?
                """,
                values,
            )
            if cursor.rowcount != 1:
                raise StateConflict(
                    "The workflow changed; please use the latest prompt."
                )
        return replace(updated, revision=previous.revision + 1, updated_at_utc=now)

    def clear_session(self, user_id: int, chat_id: int) -> None:
        with self._connect() as connection:
            connection.execute(
                "DELETE FROM sessions WHERE user_id = ? AND chat_id = ?",
                (user_id, chat_id),
            )

    def complete_food_draft(self, session: Session, eaten_at_utc: int) -> FoodEntry:
        if session.state != SessionState.WAIT_CARBS:
            raise StateConflict("Food draft is not ready to complete")
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                """
                SELECT * FROM sessions
                WHERE user_id = ? AND chat_id = ? AND state = ? AND revision = ?
                """,
                (
                    session.user_id,
                    session.chat_id,
                    session.state.value,
                    session.revision,
                ),
            ).fetchone()
            if row is None:
                raise StateConflict(
                    "The workflow changed; please use the latest prompt."
                )
            persisted = replace(
                self._row_to_session(row),
                carbs_per_100g=session.carbs_per_100g,
                last_message_id=session.last_message_id,
            )
            if persisted.calories_per_100g is None:
                raise StateConflict("Food draft is incomplete")
            if persisted.draft_unit == UNIT_SERVING:
                if persisted.draft_servings is None:
                    raise StateConflict("Food draft is incomplete")
                totals = scale_per_serving(
                    persisted.calories_per_100g,
                    persisted.draft_servings,
                    persisted.protein_per_100g,
                    persisted.fat_per_100g,
                    persisted.carbs_per_100g,
                )
            else:
                if persisted.serving_grams is None:
                    raise StateConflict("Food draft is incomplete")
                totals = scale_per_100(
                    persisted.calories_per_100g,
                    persisted.serving_grams,
                    persisted.protein_per_100g,
                    persisted.fat_per_100g,
                    persisted.carbs_per_100g,
                )
            entry_id = self._insert_entry(
                connection,
                persisted.user_id,
                eaten_at_utc,
                persisted.draft_name,
                totals,
            )
            self._delete_exact_session(connection, persisted)
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()
        return FoodEntry(
            entry_id=entry_id,
            user_id=persisted.user_id,
            eaten_at_utc=eaten_at_utc,
            name=persisted.draft_name,
            nutrition=totals,
        )

    def save_session_as_favorite(
        self, user_id: int, chat_id: int, now_utc: Optional[int] = None
    ) -> FavoriteFood:
        now = self.now_epoch() if now_utc is None else now_utc
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT * FROM sessions WHERE user_id = ? AND chat_id = ?",
                (user_id, chat_id),
            ).fetchone()
            if row is None or row["state"] != SessionState.WAIT_SAVE_FAVORITE.value:
                raise StateConflict("Favorite draft is not available")
            session = self._row_to_session(row)
            if session.draft_name is None or session.calories_per_100g is None:
                raise StateConflict("Favorite draft is incomplete")
            validate_macro_sum(
                session.protein_per_100g, session.fat_per_100g, session.carbs_per_100g
            )
            favorite_id, _created = self._upsert_favorite(
                connection,
                user_id,
                session.draft_name,
                session.calories_per_100g,
                session.protein_per_100g,
                session.fat_per_100g,
                session.carbs_per_100g,
                now,
            )
            self._delete_exact_session(connection, session)
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()
        favorite = self.get_favorite(user_id, favorite_id)
        if favorite is None:
            raise StateConflict("Favorite was not saved")
        return favorite

    def use_selected_favorite(
        self, user_id: int, chat_id: int, amount: float, eaten_at_utc: int
    ) -> FoodEntry:
        """Log the session's selected favorite.

        ``amount`` is a weight in grams for per-100g favorites and a serving
        count (0.5, 1, 2, ...) for per-serving favorites.
        """
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT * FROM sessions WHERE user_id = ? AND chat_id = ?",
                (user_id, chat_id),
            ).fetchone()
            expected_states = {
                SessionState.WAIT_FAVORITE_GRAMS.value,
                SessionState.WAIT_FAVORITE_SERVINGS.value,
            }
            if row is None or row["state"] not in expected_states:
                raise StateConflict("Selected favorite is no longer available")
            session = self._row_to_session(row)
            if session.selected_favorite_id is None:
                raise StateConflict("Selected favorite is missing")
            favorite_row = connection.execute(
                """
                SELECT * FROM favorite_foods
                WHERE user_id = ? AND favorite_id = ?
                """,
                (user_id, session.selected_favorite_id),
            ).fetchone()
            if favorite_row is None:
                raise NotFound("Favorite not found")
            favorite = self._row_to_favorite(favorite_row)
            if favorite.unit == UNIT_SERVING:
                totals = scale_per_serving(
                    favorite.calories_per_100g,
                    amount,
                    favorite.protein_per_100g,
                    favorite.fat_per_100g,
                    favorite.carbs_per_100g,
                    serving_grams=favorite.serving_grams,
                )
            else:
                totals = scale_per_100(
                    favorite.calories_per_100g,
                    amount,
                    favorite.protein_per_100g,
                    favorite.fat_per_100g,
                    favorite.carbs_per_100g,
                )
            entry_id = self._insert_entry(
                connection, user_id, eaten_at_utc, favorite.name, totals
            )
            self._delete_exact_session(connection, session)
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()
        return FoodEntry(entry_id, user_id, eaten_at_utc, favorite.name, totals)

    def use_selected_entry(
        self,
        user_id: int,
        chat_id: int,
        amount: Optional[float],
        eaten_at_utc: int,
    ) -> FoodEntry:
        """Log the session's selected entry again; None repeats the last amount.

        ``amount`` is a weight in grams for gram-based entries and a serving
        count for serving-based entries.
        """
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT * FROM sessions WHERE user_id = ? AND chat_id = ?",
                (user_id, chat_id),
            ).fetchone()
            if row is None or row["state"] != SessionState.WAIT_RECENT_GRAMS.value:
                raise StateConflict("Selected food is no longer available")
            session = self._row_to_session(row)
            if session.selected_entry_id is None:
                raise StateConflict("Selected food is missing")
            source_row = connection.execute(
                "SELECT * FROM food_entries WHERE user_id = ? AND entry_id = ?",
                (user_id, session.selected_entry_id),
            ).fetchone()
            if source_row is None:
                raise NotFound("Food entry not found")
            source = self._row_to_entry(source_row)
            totals = self._rescaled_totals(source.nutrition, amount)
            entry_id = self._insert_entry(
                connection, user_id, eaten_at_utc, source.name, totals
            )
            self._delete_exact_session(connection, session)
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()
        return FoodEntry(entry_id, user_id, eaten_at_utc, source.name, totals)

    @staticmethod
    def _rescaled_totals(
        source: NutritionTotals, amount: Optional[float]
    ) -> NutritionTotals:
        """Scale a stored entry's nutrition to a new amount in its own unit."""
        unit, calories, protein, fat, carbs = per_unit_from_totals(source)
        if unit == UNIT_SERVING:
            assert source.servings is not None
            servings = source.servings if amount is None else amount
            serving_grams = (
                None if source.grams is None else source.grams / source.servings
            )
            return scale_per_serving(
                calories, servings, protein, fat, carbs, serving_grams=serving_grams
            )
        grams = source.grams if amount is None else amount
        assert grams is not None
        return scale_per_100(calories, grams, protein, fat, carbs)

    def complete_favorite_amendment(
        self, user_id: int, chat_id: int, value: float, now_utc: Optional[int] = None
    ) -> FavoriteFood:
        now = self.now_epoch() if now_utc is None else now_utc
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT * FROM sessions WHERE user_id = ? AND chat_id = ?",
                (user_id, chat_id),
            ).fetchone()
            if (
                row is None
                or row["state"] != SessionState.WAIT_FAVORITE_AMENDMENT.value
            ):
                raise StateConflict("Favorite amendment is no longer active")
            session = self._row_to_session(row)
            if (
                session.selected_favorite_id is None
                or session.selected_nutrient is None
            ):
                raise StateConflict("Favorite amendment context is incomplete")
            favorite_row = connection.execute(
                "SELECT * FROM favorite_foods WHERE user_id = ? AND favorite_id = ?",
                (user_id, session.selected_favorite_id),
            ).fetchone()
            if favorite_row is None:
                raise NotFound("Favorite not found")
            favorite = self._row_to_favorite(favorite_row)
            candidate = {
                "protein": favorite.protein_per_100g,
                "fat": favorite.fat_per_100g,
                "carbs": favorite.carbs_per_100g,
            }
            if session.selected_nutrient in candidate:
                candidate[session.selected_nutrient] = value
            candidate_calories = (
                value
                if session.selected_nutrient == "calories"
                else favorite.calories_per_100g
            )
            self._validate_favorite_values(
                favorite.unit,
                candidate_calories,
                candidate["protein"],
                candidate["fat"],
                candidate["carbs"],
                favorite.serving_grams,
            )
            columns = {
                "calories": "calories_per_100g",
                "protein": "protein_per_100g",
                "fat": "fat_per_100g",
                "carbs": "carbs_per_100g",
            }
            column = columns.get(session.selected_nutrient)
            if column is None:
                raise ValidationError("Unsupported nutrient")
            cursor = connection.execute(
                f"""
                UPDATE favorite_foods SET {column} = ?, updated_at_utc = ?
                WHERE user_id = ? AND favorite_id = ?
                """,
                (value, now, user_id, session.selected_favorite_id),
            )
            if cursor.rowcount != 1:
                raise NotFound("Favorite not found")
            self._delete_exact_session(connection, session)
            connection.commit()
            favorite_id = session.selected_favorite_id
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()
        updated = self.get_favorite(user_id, favorite_id)
        if updated is None:
            raise NotFound("Favorite not found")
        return updated

    def add_favorite(
        self,
        user_id: int,
        name: str,
        calories_per_100g: float,
        protein_per_100g: Optional[float],
        fat_per_100g: Optional[float],
        carbs_per_100g: Optional[float],
        now_utc: Optional[int] = None,
    ) -> FavoriteFood:
        """Save a per-100 g favorite, updating the one with the same name."""
        name = normalize_food_name(name)
        scale_per_100(
            calories_per_100g,
            100.0,
            protein_per_100g,
            fat_per_100g,
            carbs_per_100g,
        )
        now = self.now_epoch() if now_utc is None else now_utc
        validate_macro_sum(protein_per_100g, fat_per_100g, carbs_per_100g)
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            favorite_id, _created = self._upsert_favorite(
                connection,
                user_id,
                name,
                calories_per_100g,
                protein_per_100g,
                fat_per_100g,
                carbs_per_100g,
                now,
            )
        favorite = self.get_favorite(user_id, favorite_id)
        if favorite is None:
            raise StateConflict("Favorite was not saved")
        return favorite

    def get_favorite(self, user_id: int, favorite_id: int) -> Optional[FavoriteFood]:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM favorite_foods WHERE user_id = ? AND favorite_id = ?",
                (user_id, favorite_id),
            ).fetchone()
        return None if row is None else self._row_to_favorite(row)

    def find_favorite_by_name(self, user_id: int, name: str) -> Optional[FavoriteFood]:
        """Return the favorite whose name matches, ignoring case."""
        key = normalize_food_name(name).casefold()
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT * FROM favorite_foods
                WHERE user_id = ? AND name_key = ?
                ORDER BY favorite_id DESC
                LIMIT 1
                """,
                (user_id, key),
            ).fetchone()
        return None if row is None else self._row_to_favorite(row)

    def delete_favorite(self, user_id: int, favorite_id: int) -> None:
        with self._connect() as connection:
            cursor = connection.execute(
                "DELETE FROM favorite_foods WHERE user_id = ? AND favorite_id = ?",
                (user_id, favorite_id),
            )
            if cursor.rowcount != 1:
                raise NotFound("Favorite not found")

    def page_favorites(
        self, user_id: int, offset: int = 0, limit: int = 5
    ) -> Page[FavoriteFood]:
        self._validate_page(offset, limit)
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT * FROM favorite_foods
                WHERE user_id = ?
                ORDER BY favorite_id DESC
                LIMIT ? OFFSET ?
                """,
                (user_id, limit + 1, offset),
            ).fetchall()
        items = tuple(self._row_to_favorite(row) for row in rows[:limit])
        return Page(items, offset, offset > 0, len(rows) > limit)

    def search_favorites(
        self, user_id: int, query: str, limit: int = 20, offset: int = 0
    ) -> tuple[FavoriteFood, ...]:
        self._validate_page(offset, limit)
        conditions, patterns = name_filter(query, "name_key")
        with self._connect() as connection:
            rows = connection.execute(
                f"""
                SELECT * FROM favorite_foods
                WHERE user_id = ? AND {conditions}
                ORDER BY name_key, favorite_id DESC
                LIMIT ? OFFSET ?
                """,
                (user_id, *patterns, limit, offset),
            ).fetchall()
        return tuple(self._row_to_favorite(row) for row in rows)

    def add_entry(
        self,
        user_id: int,
        eaten_at_utc: int,
        name: Optional[str],
        calories_per_100g: float,
        grams: float,
        protein_per_100g: Optional[float] = None,
        fat_per_100g: Optional[float] = None,
        carbs_per_100g: Optional[float] = None,
    ) -> FoodEntry:
        clean_name = None if name is None else normalize_food_name(name)
        totals = scale_per_100(
            calories_per_100g, grams, protein_per_100g, fat_per_100g, carbs_per_100g
        )
        with self._connect() as connection:
            cursor = connection.execute(
                """
                INSERT INTO food_entries(
                    user_id, eaten_at_utc, name, grams, calories, protein, fat, carbs
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    user_id,
                    eaten_at_utc,
                    clean_name,
                    totals.grams,
                    totals.calories,
                    totals.protein,
                    totals.fat,
                    totals.carbs,
                ),
            )
            entry_id = int(cursor.lastrowid)
        return FoodEntry(entry_id, user_id, eaten_at_utc, clean_name, totals)

    def add_serving_entry(
        self,
        user_id: int,
        eaten_at_utc: int,
        name: Optional[str],
        calories_per_serving: float,
        servings: float,
        protein_per_serving: Optional[float] = None,
        fat_per_serving: Optional[float] = None,
        carbs_per_serving: Optional[float] = None,
        serving_grams: Optional[float] = None,
    ) -> FoodEntry:
        clean_name = None if name is None else normalize_food_name(name)
        totals = scale_per_serving(
            calories_per_serving,
            servings,
            protein_per_serving,
            fat_per_serving,
            carbs_per_serving,
            serving_grams=serving_grams,
        )
        with self._connect() as connection:
            entry_id = self._insert_entry(
                connection, user_id, eaten_at_utc, clean_name, totals
            )
        return FoodEntry(entry_id, user_id, eaten_at_utc, clean_name, totals)

    def log_meal(
        self,
        user_id: int,
        at_utc: int,
        foods: Iterable[tuple[Optional[str], NutritionTotals]],
        weight_kg: Optional[float] = None,
    ) -> tuple[tuple[FoodEntry, ...], Optional[WeightRecord]]:
        """Log several foods and an optional weighing, all or nothing.

        ``foods`` are (name, totals) pairs, with the totals already scaled to
        the amount eaten (see scale_per_100 and scale_per_serving).
        """
        items = [
            (None if name is None else normalize_food_name(name), totals)
            for name, totals in foods
        ]
        if weight_kg is not None:
            check_weight_kg(weight_kg)
        self.ensure_user(user_id)
        weight = None
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            entries = tuple(
                FoodEntry(
                    self._insert_entry(connection, user_id, at_utc, name, totals),
                    user_id,
                    at_utc,
                    name,
                    totals,
                )
                for name, totals in items
            )
            if weight_kg is not None:
                cursor = connection.execute(
                    """
                    INSERT INTO weights(user_id, measured_at_utc, weight_kg)
                    VALUES (?, ?, ?)
                    """,
                    (user_id, at_utc, weight_kg),
                )
                weight = WeightRecord(int(cursor.lastrowid), user_id, at_utc, weight_kg)
        return entries, weight

    def log_favorite(
        self, user_id: int, favorite_id: int, amount: float, eaten_at_utc: int
    ) -> FoodEntry:
        """Log an owned favorite without modifying an active chat workflow."""
        favorite = self.get_favorite(user_id, favorite_id)
        if favorite is None:
            raise NotFound("Favorite not found")
        values = (
            favorite.calories_per_100g,
            amount,
            favorite.protein_per_100g,
            favorite.fat_per_100g,
            favorite.carbs_per_100g,
        )
        totals = (
            scale_per_serving(*values, serving_grams=favorite.serving_grams)
            if favorite.unit == UNIT_SERVING
            else scale_per_100(*values)
        )
        with self._connect() as connection:
            entry_id = self._insert_entry(
                connection, user_id, eaten_at_utc, favorite.name, totals
            )
        return FoodEntry(entry_id, user_id, eaten_at_utc, favorite.name, totals)

    def add_favorite_from_entry(
        self, user_id: int, entry_id: int, now_utc: Optional[int] = None
    ) -> tuple[FavoriteFood, bool]:
        """Save an entry's food as a favorite; returns (favorite, created).

        A favorite whose name matches an existing one (ignoring case) is
        updated in place instead of duplicated.
        """
        entry = self.get_entry(user_id, entry_id)
        if entry is None:
            raise NotFound("Food entry not found")
        if entry.name is None:
            raise ValidationError(
                "Сначала дайте записи название — без него в избранное не сохранить."
            )
        unit, calories, protein, fat, carbs = per_unit_from_totals(entry.nutrition)
        serving_grams = None
        if unit == UNIT_SERVING and entry.nutrition.grams is not None:
            assert entry.nutrition.servings is not None
            serving_grams = entry.nutrition.grams / entry.nutrition.servings
        return self.save_favorite(
            user_id,
            entry.name,
            unit,
            calories,
            protein,
            fat,
            carbs,
            serving_grams,
            now_utc,
        )

    def save_favorite(
        self,
        user_id: int,
        name: str,
        unit: str,
        calories: float,
        protein: Optional[float],
        fat: Optional[float],
        carbs: Optional[float],
        serving_grams: Optional[float] = None,
        now_utc: Optional[int] = None,
    ) -> tuple[FavoriteFood, bool]:
        """Insert a favorite, or update the one with the same name; returns
        (favorite, created). Values are per 100 g or per serving by unit."""
        now = self.now_epoch() if now_utc is None else now_utc
        name = normalize_food_name(name)
        self._validate_favorite_values(
            unit, calories, protein, fat, carbs, serving_grams
        )
        self.ensure_user(user_id, now)
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            favorite_id, created = self._upsert_favorite(
                connection,
                user_id,
                name,
                calories,
                protein,
                fat,
                carbs,
                now,
                unit=unit,
                serving_grams=serving_grams,
            )
        favorite = self.get_favorite(user_id, favorite_id)
        if favorite is None:
            raise StateConflict("Favorite was not saved")
        return favorite, created

    def convert_favorite_to_serving(
        self,
        user_id: int,
        chat_id: int,
        serving_grams: float,
        now_utc: Optional[int] = None,
    ) -> FavoriteFood:
        """Convert the session's selected per-100g favorite to per-serving."""
        check_serving_grams(serving_grams)
        now = self.now_epoch() if now_utc is None else now_utc
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT * FROM sessions WHERE user_id = ? AND chat_id = ?",
                (user_id, chat_id),
            ).fetchone()
            if (
                row is None
                or row["state"] != SessionState.WAIT_FAVORITE_TO_SERVING.value
            ):
                raise StateConflict("Favorite conversion is no longer active")
            session = self._row_to_session(row)
            if session.selected_favorite_id is None:
                raise StateConflict("Favorite conversion context is incomplete")
            favorite_row = connection.execute(
                "SELECT * FROM favorite_foods WHERE user_id = ? AND favorite_id = ?",
                (user_id, session.selected_favorite_id),
            ).fetchone()
            if favorite_row is None:
                raise NotFound("Favorite not found")
            favorite = self._row_to_favorite(favorite_row)
            if favorite.unit != UNIT_100G:
                raise StateConflict("The favorite is already serving-based")
            factor = serving_grams / 100.0

            def converted(value: Optional[float]) -> Optional[float]:
                return None if value is None else value * factor

            calories = favorite.calories_per_100g * factor
            protein = converted(favorite.protein_per_100g)
            fat = converted(favorite.fat_per_100g)
            carbs = converted(favorite.carbs_per_100g)
            self._validate_favorite_values(
                UNIT_SERVING, calories, protein, fat, carbs, serving_grams
            )
            cursor = connection.execute(
                """
                UPDATE favorite_foods
                SET unit = ?, serving_grams = ?, calories_per_100g = ?,
                    protein_per_100g = ?, fat_per_100g = ?, carbs_per_100g = ?,
                    updated_at_utc = ?
                WHERE user_id = ? AND favorite_id = ?
                """,
                (
                    UNIT_SERVING,
                    serving_grams,
                    calories,
                    protein,
                    fat,
                    carbs,
                    now,
                    user_id,
                    session.selected_favorite_id,
                ),
            )
            if cursor.rowcount != 1:
                raise NotFound("Favorite not found")
            self._delete_exact_session(connection, session)
            connection.commit()
            favorite_id = session.selected_favorite_id
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()
        updated = self.get_favorite(user_id, favorite_id)
        if updated is None:
            raise NotFound("Favorite not found")
        return updated

    def complete_weight_session(
        self,
        session: Session,
        weight_kg: float,
        measured_at_utc: int,
    ) -> WeightRecord:
        if session.state != SessionState.WAIT_WEIGHT:
            raise StateConflict("Weight workflow is not active")
        check_weight_kg(weight_kg)
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            self._assert_session(connection, session)
            cursor = connection.execute(
                """
                INSERT INTO weights(user_id, measured_at_utc, weight_kg)
                VALUES (?, ?, ?)
                """,
                (session.user_id, measured_at_utc, weight_kg),
            )
            weight_id = int(cursor.lastrowid)
            self._delete_exact_session(connection, session)
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()
        return WeightRecord(weight_id, session.user_id, measured_at_utc, weight_kg)

    def add_weight(
        self, user_id: int, measured_at_utc: int, weight_kg: float
    ) -> WeightRecord:
        check_weight_kg(weight_kg)
        self.ensure_user(user_id)
        with self._connect() as connection:
            cursor = connection.execute(
                """
                INSERT INTO weights(user_id, measured_at_utc, weight_kg)
                VALUES (?, ?, ?)
                """,
                (user_id, measured_at_utc, weight_kg),
            )
            weight_id = int(cursor.lastrowid)
        return WeightRecord(weight_id, user_id, measured_at_utc, weight_kg)

    def get_weight(self, user_id: int, weight_id: int) -> Optional[WeightRecord]:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM weights WHERE user_id = ? AND weight_id = ?",
                (user_id, weight_id),
            ).fetchone()
        return None if row is None else self._row_to_weight(row)

    def delete_weight(self, user_id: int, weight_id: int) -> None:
        with self._connect() as connection:
            cursor = connection.execute(
                "DELETE FROM weights WHERE user_id = ? AND weight_id = ?",
                (user_id, weight_id),
            )
            if cursor.rowcount != 1:
                raise NotFound("Weight measurement not found")

    def complete_weight_edit(self, session: Session, weight_kg: float) -> WeightRecord:
        if (
            session.state != SessionState.WAIT_WEIGHT_EDIT
            or session.selected_weight_id is None
        ):
            raise StateConflict("Weight editing is no longer active")
        check_weight_kg(weight_kg)
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            self._assert_session(connection, session)
            row = connection.execute(
                "SELECT * FROM weights WHERE user_id = ? AND weight_id = ?",
                (session.user_id, session.selected_weight_id),
            ).fetchone()
            if row is None:
                raise NotFound("Weight measurement not found")
            connection.execute(
                "UPDATE weights SET weight_kg = ? WHERE user_id = ? AND weight_id = ?",
                (weight_kg, session.user_id, session.selected_weight_id),
            )
            self._delete_exact_session(connection, session)
            connection.commit()
            return replace(self._row_to_weight(row), weight_kg=weight_kg)
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def latest_weight(self, user_id: int) -> Optional[WeightRecord]:
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT * FROM weights
                WHERE user_id = ?
                ORDER BY measured_at_utc DESC, weight_id DESC
                LIMIT 1
                """,
                (user_id,),
            ).fetchone()
        return None if row is None else self._row_to_weight(row)

    def average_weight(
        self, user_id: int, start_utc: int, end_utc: int
    ) -> Optional[float]:
        """Mean of all measurements in [start_utc, end_utc), or None."""
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT AVG(weight_kg) AS average FROM weights
                WHERE user_id = ? AND measured_at_utc >= ? AND measured_at_utc < ?
                """,
                (user_id, start_utc, end_utc),
            ).fetchone()
        return row["average"]

    def get_entry(self, user_id: int, entry_id: int) -> Optional[FoodEntry]:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM food_entries WHERE user_id = ? AND entry_id = ?",
                (user_id, entry_id),
            ).fetchone()
        return None if row is None else self._row_to_entry(row)

    def delete_entry(self, user_id: int, entry_id: int) -> None:
        with self._connect() as connection:
            cursor = connection.execute(
                "DELETE FROM food_entries WHERE user_id = ? AND entry_id = ?",
                (user_id, entry_id),
            )
            if cursor.rowcount != 1:
                raise NotFound("Food entry not found")

    def update_entry_amount(
        self, user_id: int, chat_id: int, amount: float, now_utc: Optional[int] = None
    ) -> FoodEntry:
        """Re-scale the session's selected entry to a new amount in its unit.

        ``amount`` is a weight in grams for gram-based entries and a serving
        count for serving-based entries.
        """
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            session, entry = self._selected_entry_session(
                connection, user_id, chat_id, SessionState.WAIT_ENTRY_GRAMS
            )
            totals = self._rescaled_totals(entry.nutrition, amount)
            self._write_entry_totals(connection, user_id, entry.entry_id, totals)
            self._delete_exact_session(connection, session)
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()
        return FoodEntry(
            entry.entry_id, user_id, entry.eaten_at_utc, entry.name, totals
        )

    def update_entry_name(
        self, user_id: int, chat_id: int, name: str, now_utc: Optional[int] = None
    ) -> FoodEntry:
        """Rename the session's selected entry."""
        clean_name = normalize_food_name(name)
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            session, entry = self._selected_entry_session(
                connection, user_id, chat_id, SessionState.WAIT_ENTRY_NAME
            )
            cursor = connection.execute(
                "UPDATE food_entries SET name = ? WHERE user_id = ? AND entry_id = ?",
                (clean_name, user_id, entry.entry_id),
            )
            if cursor.rowcount != 1:
                raise NotFound("Food entry not found")
            self._delete_exact_session(connection, session)
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()
        return FoodEntry(
            entry.entry_id, user_id, entry.eaten_at_utc, clean_name, entry.nutrition
        )

    def update_entry_field(
        self, user_id: int, chat_id: int, value: float, now_utc: Optional[int] = None
    ) -> FoodEntry:
        """Set one nutrient of the session's selected entry.

        ``value`` is per 100g for gram-based entries and per one serving for
        serving-based entries; the stored totals are re-scaled accordingly.
        """
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            session, entry = self._selected_entry_session(
                connection, user_id, chat_id, SessionState.WAIT_ENTRY_AMENDMENT
            )
            nutrient = session.selected_nutrient
            if nutrient not in {"calories", "protein", "fat", "carbs"}:
                raise StateConflict("Entry amendment context is incomplete")
            unit, calories, protein, fat, carbs = per_unit_from_totals(entry.nutrition)
            per_unit = {
                "calories": calories,
                "protein": protein,
                "fat": fat,
                "carbs": carbs,
            }
            per_unit[nutrient] = value
            if nutrient == "calories":
                if unit == UNIT_SERVING:
                    check_calories_per_serving(value)
                else:
                    check_calories_per_100g(value)
            elif unit == UNIT_SERVING:
                check_macro_per_serving(value, nutrient.title())
            else:
                check_macro(value, nutrient.title())
            if unit == UNIT_SERVING:
                assert entry.nutrition.servings is not None
                serving_grams = (
                    None
                    if entry.nutrition.grams is None
                    else entry.nutrition.grams / entry.nutrition.servings
                )
                totals = scale_per_serving(
                    per_unit["calories"],
                    entry.nutrition.servings,
                    per_unit["protein"],
                    per_unit["fat"],
                    per_unit["carbs"],
                    serving_grams=serving_grams,
                )
            else:
                assert entry.nutrition.grams is not None
                totals = scale_per_100(
                    per_unit["calories"],
                    entry.nutrition.grams,
                    per_unit["protein"],
                    per_unit["fat"],
                    per_unit["carbs"],
                )
            self._write_entry_totals(connection, user_id, entry.entry_id, totals)
            self._delete_exact_session(connection, session)
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()
        return FoodEntry(
            entry.entry_id, user_id, entry.eaten_at_utc, entry.name, totals
        )

    @staticmethod
    def _write_entry_totals(
        connection: sqlite3.Connection,
        user_id: int,
        entry_id: int,
        totals: NutritionTotals,
    ) -> None:
        cursor = connection.execute(
            """
            UPDATE food_entries
            SET grams = ?, servings = ?, calories = ?, protein = ?, fat = ?, carbs = ?
            WHERE user_id = ? AND entry_id = ?
            """,
            (
                totals.grams,
                totals.servings,
                totals.calories,
                totals.protein,
                totals.fat,
                totals.carbs,
                user_id,
                entry_id,
            ),
        )
        if cursor.rowcount != 1:
            raise NotFound("Food entry not found")

    def update_entry_time(
        self,
        user_id: int,
        chat_id: int,
        eaten_at_utc: int,
        now_utc: Optional[int] = None,
    ) -> FoodEntry:
        """Move the session's selected entry to a different timestamp."""
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            session, entry = self._selected_entry_session(
                connection, user_id, chat_id, SessionState.WAIT_ENTRY_TIME
            )
            cursor = connection.execute(
                """
                UPDATE food_entries SET eaten_at_utc = ?
                WHERE user_id = ? AND entry_id = ?
                """,
                (eaten_at_utc, user_id, entry.entry_id),
            )
            if cursor.rowcount != 1:
                raise NotFound("Food entry not found")
            self._delete_exact_session(connection, session)
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()
        return FoodEntry(
            entry.entry_id, user_id, eaten_at_utc, entry.name, entry.nutrition
        )

    def _selected_entry_session(
        self,
        connection: sqlite3.Connection,
        user_id: int,
        chat_id: int,
        expected_state: SessionState,
    ) -> tuple[Session, FoodEntry]:
        row = connection.execute(
            "SELECT * FROM sessions WHERE user_id = ? AND chat_id = ?",
            (user_id, chat_id),
        ).fetchone()
        if row is None or row["state"] != expected_state.value:
            raise StateConflict("Entry amendment is no longer active")
        session = self._row_to_session(row)
        if session.selected_entry_id is None:
            raise StateConflict("Entry amendment context is incomplete")
        entry_row = connection.execute(
            "SELECT * FROM food_entries WHERE user_id = ? AND entry_id = ?",
            (user_id, session.selected_entry_id),
        ).fetchone()
        if entry_row is None:
            raise NotFound("Food entry not found")
        return session, self._row_to_entry(entry_row)

    def page_entries(
        self,
        user_id: int,
        start_utc: int,
        end_utc: int,
        offset: int = 0,
        limit: int = 5,
    ) -> Page[FoodEntry]:
        self._validate_page(offset, limit)
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT * FROM food_entries
                WHERE user_id = ? AND eaten_at_utc >= ? AND eaten_at_utc < ?
                ORDER BY eaten_at_utc DESC, entry_id DESC
                LIMIT ? OFFSET ?
                """,
                (user_id, start_utc, end_utc, limit + 1, offset),
            ).fetchall()
        items = tuple(self._row_to_entry(row) for row in rows[:limit])
        return Page(items, offset, offset > 0, len(rows) > limit)

    def export_entries(
        self,
        user_id: int,
        start_utc: Optional[int] = None,
        end_utc: Optional[int] = None,
    ) -> tuple[FoodEntry, ...]:
        """A user's entries oldest first; all of them when no bounds are given."""
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT * FROM food_entries
                WHERE user_id = ?
                  AND (? IS NULL OR eaten_at_utc >= ?)
                  AND (? IS NULL OR eaten_at_utc < ?)
                ORDER BY eaten_at_utc, entry_id
                """,
                (user_id, start_utc, start_utc, end_utc, end_utc),
            ).fetchall()
        return tuple(self._row_to_entry(row) for row in rows)

    def all_weights(self, user_id: int) -> tuple[WeightRecord, ...]:
        """Every weight measurement of a user, oldest first, for export."""
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT * FROM weights
                WHERE user_id = ?
                ORDER BY measured_at_utc, weight_id
                """,
                (user_id,),
            ).fetchall()
        return tuple(self._row_to_weight(row) for row in rows)

    def recent_entry_templates(
        self, user_id: int, limit: int = 10
    ) -> tuple[FoodEntry, ...]:
        """Return the newest named entries, one per distinct casefolded name."""
        if not 1 <= limit <= 100:
            raise ValueError("limit must be between 1 and 100")
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT * FROM food_entries
                WHERE user_id = ? AND name IS NOT NULL
                ORDER BY entry_id DESC
                LIMIT 200
                """,
                (user_id,),
            ).fetchall()
        templates: list[FoodEntry] = []
        seen: set[str] = set()
        for row in rows:
            entry = self._row_to_entry(row)
            key = (entry.name or "").casefold()
            if key in seen:
                continue
            seen.add(key)
            templates.append(entry)
            if len(templates) == limit:
                break
        return tuple(templates)

    def stats(self, user_id: int, start_utc: int, end_utc: int) -> Stats:
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT COUNT(*) AS entry_count,
                       COALESCE(SUM(calories), 0.0) AS calories,
                       SUM(protein) AS protein, COUNT(protein) AS protein_coverage,
                       SUM(fat) AS fat, COUNT(fat) AS fat_coverage,
                       SUM(carbs) AS carbs, COUNT(carbs) AS carbs_coverage
                FROM food_entries
                WHERE user_id = ? AND eaten_at_utc >= ? AND eaten_at_utc < ?
                """,
                (user_id, start_utc, end_utc),
            ).fetchone()
        return Stats(
            entry_count=row["entry_count"],
            calories=row["calories"],
            protein=row["protein"],
            fat=row["fat"],
            carbs=row["carbs"],
            coverage_total=row["entry_count"],
            protein_coverage=row["protein_coverage"],
            fat_coverage=row["fat_coverage"],
            carbs_coverage=row["carbs_coverage"],
        )

    def daily_breakdown(
        self,
        user_id: int,
        start_utc: int,
        end_utc: int,
        timezone_name: str,
        offset: int = 0,
        limit: int = 5,
    ) -> Page[DayStats]:
        """Per-day totals for local days that have entries, newest day first."""
        self._validate_page(offset, limit)
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT eaten_at_utc, calories, protein, fat, carbs
                FROM food_entries
                WHERE user_id = ? AND eaten_at_utc >= ? AND eaten_at_utc < ?
                ORDER BY eaten_at_utc, entry_id
                """,
                (user_id, start_utc, end_utc),
            ).fetchall()
        macro_columns = ("protein", "fat", "carbs")
        daily: dict[date, dict[str, float]] = {}
        for row in rows:
            entry_day = local_date(row["eaten_at_utc"], timezone_name)
            bucket = daily.setdefault(
                entry_day,
                {
                    "entries": 0,
                    "calories": 0.0,
                    **{column: 0.0 for column in macro_columns},
                    **{f"{column}_known": 0 for column in macro_columns},
                },
            )
            bucket["entries"] += 1
            bucket["calories"] += row["calories"]
            for column in macro_columns:
                if row[column] is not None:
                    bucket[column] += row[column]
                    bucket[f"{column}_known"] += 1
        days = sorted(daily, reverse=True)
        items = tuple(
            DayStats(
                day=day,
                entry_count=int(daily[day]["entries"]),
                calories=daily[day]["calories"],
                protein=daily[day]["protein"] if daily[day]["protein_known"] else None,
                fat=daily[day]["fat"] if daily[day]["fat_known"] else None,
                carbs=daily[day]["carbs"] if daily[day]["carbs_known"] else None,
                protein_coverage=int(daily[day]["protein_known"]),
                fat_coverage=int(daily[day]["fat_known"]),
                carbs_coverage=int(daily[day]["carbs_known"]),
            )
            for day in days[offset : offset + limit]
        )
        return Page(items, offset, offset > 0, len(days) > offset + limit)

    # --- Body profile --------------------------------------------------------

    def get_body_profile(self, user_id: int) -> Optional[BodyProfile]:
        columns = ", ".join(_V12_USER_COLUMNS)
        with self._connect() as connection:
            row = connection.execute(
                f"SELECT {columns} FROM users WHERE user_id = ?", (user_id,)
            ).fetchone()
        if row is None or any(value is None for value in tuple(row)):
            return None
        return BodyProfile(*tuple(row))

    def set_body_profile(
        self,
        user_id: int,
        body: Optional[BodyProfile],
        now_utc: Optional[int] = None,
    ) -> None:
        """Save the data the goal calculator uses, or forget it with None."""
        now = self.now_epoch() if now_utc is None else now_utc
        values = (None,) * len(_V12_USER_COLUMNS) if body is None else astuple(body)
        assignments = ", ".join(f"{column} = ?" for column in _V12_USER_COLUMNS)
        with self._connect() as connection:
            cursor = connection.execute(
                f"UPDATE users SET {assignments}, updated_at_utc = ? WHERE user_id = ?",
                (*values, now, user_id),
            )
            if cursor.rowcount != 1:
                raise NotFound("User not found")

    def favorite_recipes(self, user_id: int) -> dict[int, int]:
        """Which favorites are published by a recipe: {favorite_id: recipe_id}."""
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT favorite_id, recipe_id FROM recipes "
                "WHERE user_id = ? AND favorite_id IS NOT NULL",
                (user_id,),
            ).fetchall()
        return {row["favorite_id"]: row["recipe_id"] for row in rows}

    # --- Reminders and weekly summaries ------------------------------------

    _NOTIFICATION_COLUMNS = (
        "user_id, timezone, reminder_minute, reminder_sent_day, "
        "weekly_summary, summary_sent_week"
    )

    @staticmethod
    def _row_to_notifications(row: sqlite3.Row) -> NotificationSettings:
        return NotificationSettings(
            user_id=row["user_id"],
            timezone=row["timezone"],
            reminder_minute=row["reminder_minute"],
            reminder_sent_day=stored_date(row["reminder_sent_day"]),
            weekly_summary=bool(row["weekly_summary"]),
            summary_sent_week=stored_date(row["summary_sent_week"]),
        )

    def _read_notifications(
        self, connection: sqlite3.Connection, user_id: int
    ) -> NotificationSettings:
        row = connection.execute(
            f"SELECT {self._NOTIFICATION_COLUMNS} FROM users WHERE user_id = ?",
            (user_id,),
        ).fetchone()
        if row is None:
            raise NotFound("User not found")
        return self._row_to_notifications(row)

    def get_notification_settings(self, user_id: int) -> NotificationSettings:
        with self._connect() as connection:
            return self._read_notifications(connection, user_id)

    def notification_candidates(self) -> list[NotificationSettings]:
        """Users with a timezone and the reminder or weekly summary enabled."""
        with self._connect() as connection:
            rows = connection.execute(
                f"""
                SELECT {self._NOTIFICATION_COLUMNS} FROM users
                WHERE timezone IS NOT NULL
                  AND (reminder_minute IS NOT NULL OR weekly_summary = 1)
                ORDER BY user_id
                """
            ).fetchall()
        return [self._row_to_notifications(row) for row in rows]

    def _write_reminder(
        self,
        connection: sqlite3.Connection,
        user_id: int,
        minute: Optional[int],
        now: int,
    ) -> NotificationSettings:
        if minute is not None and not 0 <= minute < 24 * 60:
            raise ValidationError("Время напоминания: от 00:00 до 23:59.")
        current = self._read_notifications(connection, user_id)
        sent_day = current.reminder_sent_day
        if minute is not None and current.timezone is not None:
            # A time that already passed today starts tomorrow instead of
            # firing a minute after it was set.
            passed = reminder_due_day(now, current.timezone, minute, sent_day)
            if passed is not None:
                sent_day = passed
        connection.execute(
            """
            UPDATE users SET reminder_minute = ?, reminder_sent_day = ?,
                updated_at_utc = ?
            WHERE user_id = ?
            """,
            (minute, None if sent_day is None else sent_day.isoformat(), now, user_id),
        )
        return replace(current, reminder_minute=minute, reminder_sent_day=sent_day)

    def set_reminder(
        self, user_id: int, minute: Optional[int], now_utc: Optional[int] = None
    ) -> NotificationSettings:
        """Turn the evening reminder on at a local minute of the day, or off."""
        now = self.now_epoch() if now_utc is None else now_utc
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            settings = self._write_reminder(connection, user_id, minute, now)
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()
        return settings

    def complete_reminder_session(
        self, session: Session, minute: Optional[int], now_utc: Optional[int] = None
    ) -> NotificationSettings:
        if session.state != SessionState.WAIT_REMINDER_TIME:
            raise StateConflict("Reminder workflow is not active")
        now = self.now_epoch() if now_utc is None else now_utc
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            self._assert_session(connection, session)
            settings = self._write_reminder(connection, session.user_id, minute, now)
            self._delete_exact_session(connection, session)
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()
        return settings

    def set_weekly_summary(
        self, user_id: int, enabled: bool, now_utc: Optional[int] = None
    ) -> NotificationSettings:
        """Turn the weekly summary on or off.

        Turning it on marks the latest already-released week as handled, so
        the first summary arrives next Monday instead of immediately.
        """
        now = self.now_epoch() if now_utc is None else now_utc
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            current = self._read_notifications(connection, user_id)
            sent_week = current.summary_sent_week
            if enabled and current.timezone is not None:
                released = latest_summary_week(now, current.timezone)
                if released is not None and (sent_week is None or sent_week < released):
                    sent_week = released
            connection.execute(
                """
                UPDATE users SET weekly_summary = ?, summary_sent_week = ?,
                    updated_at_utc = ?
                WHERE user_id = ?
                """,
                (
                    int(enabled),
                    None if sent_week is None else sent_week.isoformat(),
                    now,
                    user_id,
                ),
            )
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()
        return replace(current, weekly_summary=enabled, summary_sent_week=sent_week)

    def claim_reminder(
        self, expected: NotificationSettings, day: date, now_utc: int
    ) -> Optional[bool]:
        """Atomically mark ``day``'s reminder as handled before it is sent.

        Returns None when the reminder is no longer due (already handled,
        settings or timezone changed since ``expected`` was read), False when
        it is handled without a message because food is logged that day, and
        True when the caller should send it. Claiming before sending makes
        delivery at most once: a crash between claim and send loses one
        reminder instead of repeating it.
        """
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            current = self._read_notifications(connection, expected.user_id)
            if (
                current.timezone is None
                or current.timezone != expected.timezone
                or current.reminder_minute != expected.reminder_minute
                or reminder_due_day(
                    now_utc,
                    current.timezone,
                    current.reminder_minute,
                    current.reminder_sent_day,
                )
                != day
            ):
                connection.rollback()
                return None
            bounds = day_bounds(day, current.timezone)
            logged = connection.execute(
                """
                SELECT 1 FROM food_entries
                WHERE user_id = ? AND eaten_at_utc >= ? AND eaten_at_utc < ?
                LIMIT 1
                """,
                (current.user_id, bounds.start_utc, bounds.end_utc),
            ).fetchone()
            connection.execute(
                "UPDATE users SET reminder_sent_day = ? WHERE user_id = ?",
                (day.isoformat(), current.user_id),
            )
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()
        return logged is None

    def release_reminder(
        self, user_id: int, day: date, previous: Optional[date]
    ) -> None:
        """Undo a claim whose message was definitely not delivered."""
        with self._connect() as connection:
            connection.execute(
                """
                UPDATE users SET reminder_sent_day = ?
                WHERE user_id = ? AND reminder_sent_day = ?
                """,
                (
                    None if previous is None else previous.isoformat(),
                    user_id,
                    day.isoformat(),
                ),
            )

    def claim_summary(
        self, expected: NotificationSettings, week: date, now_utc: int
    ) -> bool:
        """Atomically mark the summary of the week starting ``week`` as sent.

        False when it is no longer due (already handled, turned off, or the
        timezone changed since ``expected`` was read).
        """
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            current = self._read_notifications(connection, expected.user_id)
            if (
                current.timezone is None
                or current.timezone != expected.timezone
                or not current.weekly_summary
                or summary_due_week(
                    now_utc, current.timezone, current.summary_sent_week
                )
                != week
            ):
                connection.rollback()
                return False
            connection.execute(
                "UPDATE users SET summary_sent_week = ? WHERE user_id = ?",
                (week.isoformat(), current.user_id),
            )
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()
        return True

    def release_summary(
        self, user_id: int, week: date, previous: Optional[date]
    ) -> None:
        """Undo a claim whose summary was definitely not delivered."""
        with self._connect() as connection:
            connection.execute(
                """
                UPDATE users SET summary_sent_week = ?
                WHERE user_id = ? AND summary_sent_week = ?
                """,
                (
                    None if previous is None else previous.isoformat(),
                    user_id,
                    week.isoformat(),
                ),
            )

    def weight_range(
        self, user_id: int, start_utc: int, end_utc: int
    ) -> tuple[Optional[WeightRecord], Optional[WeightRecord]]:
        """First and last measurement in [start_utc, end_utc)."""
        with self._connect() as connection:
            rows = [
                connection.execute(
                    f"""
                    SELECT * FROM weights
                    WHERE user_id = ? AND measured_at_utc >= ? AND measured_at_utc < ?
                    ORDER BY measured_at_utc {order}, weight_id {order}
                    LIMIT 1
                    """,
                    (user_id, start_utc, end_utc),
                ).fetchone()
                for order in ("ASC", "DESC")
            ]
        first, last = (
            None if row is None else self._row_to_weight(row) for row in rows
        )
        return first, last

    @staticmethod
    def _validate_page(offset: int, limit: int) -> None:
        if offset < 0:
            raise ValueError("offset cannot be negative")
        if not 1 <= limit <= 100:
            raise ValueError("limit must be between 1 and 100")

    @staticmethod
    def _session_columns(session: Session) -> tuple[object, ...]:
        return (
            session.user_id,
            session.chat_id,
            session.state.value,
            session.draft_name,
            session.draft_unit,
            session.draft_servings,
            session.calories_per_100g,
            session.serving_grams,
            session.protein_per_100g,
            session.fat_per_100g,
            session.carbs_per_100g,
            session.selected_favorite_id,
            session.selected_nutrient,
            session.selected_entry_id,
            int(session.prompt_pending),
            session.last_message_id,
            session.updated_at_utc,
            session.return_day,
            session.return_offset,
            session.selected_weight_id,
            session.prompt_text,
        )

    @staticmethod
    def _row_to_session(row: sqlite3.Row) -> Session:
        return Session(
            user_id=row["user_id"],
            chat_id=row["chat_id"],
            state=SessionState(row["state"]),
            draft_name=row["draft_name"],
            draft_unit=row["draft_unit"],
            draft_servings=row["draft_servings"],
            calories_per_100g=row["calories_per_100g"],
            serving_grams=row["serving_grams"],
            protein_per_100g=row["protein_per_100g"],
            fat_per_100g=row["fat_per_100g"],
            carbs_per_100g=row["carbs_per_100g"],
            selected_favorite_id=row["selected_favorite_id"],
            selected_nutrient=row["selected_nutrient"],
            selected_entry_id=row["selected_entry_id"],
            prompt_pending=bool(row["prompt_pending"]),
            last_message_id=row["last_message_id"],
            revision=row["revision"],
            updated_at_utc=row["updated_at_utc"],
            return_day=row["return_day"],
            return_offset=row["return_offset"],
            selected_weight_id=row["selected_weight_id"],
            prompt_text=row["prompt_text"],
        )

    @staticmethod
    def _row_to_favorite(row: sqlite3.Row) -> FavoriteFood:
        return FavoriteFood(
            favorite_id=row["favorite_id"],
            user_id=row["user_id"],
            name=row["name"],
            calories_per_100g=row["calories_per_100g"],
            protein_per_100g=row["protein_per_100g"],
            fat_per_100g=row["fat_per_100g"],
            carbs_per_100g=row["carbs_per_100g"],
            unit=row["unit"],
            serving_grams=row["serving_grams"],
        )

    @staticmethod
    def _row_to_entry(row: sqlite3.Row) -> FoodEntry:
        return FoodEntry(
            entry_id=row["entry_id"],
            user_id=row["user_id"],
            eaten_at_utc=row["eaten_at_utc"],
            name=row["name"],
            nutrition=NutritionTotals(
                calories=row["calories"],
                grams=row["grams"],
                protein=row["protein"],
                fat=row["fat"],
                carbs=row["carbs"],
                servings=row["servings"],
            ),
        )

    @staticmethod
    def _row_to_weight(row: sqlite3.Row) -> WeightRecord:
        return WeightRecord(
            weight_id=row["weight_id"],
            user_id=row["user_id"],
            measured_at_utc=row["measured_at_utc"],
            weight_kg=row["weight_kg"],
        )

    @staticmethod
    def _insert_entry(
        connection: sqlite3.Connection,
        user_id: int,
        eaten_at_utc: int,
        name: Optional[str],
        totals: NutritionTotals,
    ) -> int:
        cursor = connection.execute(
            """
            INSERT INTO food_entries(
                user_id, eaten_at_utc, name, grams, servings,
                calories, protein, fat, carbs
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                user_id,
                eaten_at_utc,
                name,
                totals.grams,
                totals.servings,
                totals.calories,
                totals.protein,
                totals.fat,
                totals.carbs,
            ),
        )
        return int(cursor.lastrowid)

    @staticmethod
    def _validate_favorite_values(
        unit: str,
        calories: float,
        protein: Optional[float],
        fat: Optional[float],
        carbs: Optional[float],
        serving_grams: Optional[float],
    ) -> None:
        if unit == UNIT_SERVING:
            check_calories_per_serving(calories)
            for label, value in (("Protein", protein), ("Fat", fat), ("Carbs", carbs)):
                if value is not None:
                    check_macro_per_serving(value, label)
            if serving_grams is not None:
                check_serving_grams(serving_grams)
        else:
            scale_per_100(calories, 100.0, protein, fat, carbs)

    @staticmethod
    def _insert_favorite(
        connection: sqlite3.Connection,
        user_id: int,
        name: str,
        calories_per_100g: float,
        protein_per_100g: Optional[float],
        fat_per_100g: Optional[float],
        carbs_per_100g: Optional[float],
        now_utc: int,
        unit: str = UNIT_100G,
        serving_grams: Optional[float] = None,
    ) -> int:
        name = normalize_food_name(name)
        Database._validate_favorite_values(
            unit,
            calories_per_100g,
            protein_per_100g,
            fat_per_100g,
            carbs_per_100g,
            serving_grams,
        )
        cursor = connection.execute(
            """
            INSERT INTO favorite_foods(
                user_id, name, name_key, unit, serving_grams, calories_per_100g,
                protein_per_100g, fat_per_100g, carbs_per_100g,
                created_at_utc, updated_at_utc
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                user_id,
                name,
                name.casefold(),
                unit,
                serving_grams,
                calories_per_100g,
                protein_per_100g,
                fat_per_100g,
                carbs_per_100g,
                now_utc,
                now_utc,
            ),
        )
        return int(cursor.lastrowid)

    @classmethod
    def _upsert_favorite(
        cls,
        connection: sqlite3.Connection,
        user_id: int,
        name: str,
        calories: float,
        protein: Optional[float],
        fat: Optional[float],
        carbs: Optional[float],
        now_utc: int,
        unit: str = UNIT_100G,
        serving_grams: Optional[float] = None,
    ) -> tuple[int, bool]:
        """Update the owner's favorite of this name, or insert it; returns
        (favorite_id, created). Call it inside a write transaction (BEGIN
        IMMEDIATE): a concurrent save of the same new name then waits for this
        one and updates the row it created."""
        name = normalize_food_name(name)
        existing = connection.execute(
            "SELECT favorite_id FROM favorite_foods WHERE user_id = ? AND name_key = ?",
            (user_id, name.casefold()),
        ).fetchone()
        if existing is None:
            favorite_id = cls._insert_favorite(
                connection,
                user_id,
                name,
                calories,
                protein,
                fat,
                carbs,
                now_utc,
                unit=unit,
                serving_grams=serving_grams,
            )
            return favorite_id, True
        cls._validate_favorite_values(
            unit, calories, protein, fat, carbs, serving_grams
        )
        connection.execute(
            """
            UPDATE favorite_foods
            SET unit = ?, serving_grams = ?, calories_per_100g = ?,
                protein_per_100g = ?, fat_per_100g = ?, carbs_per_100g = ?,
                updated_at_utc = ?
            WHERE favorite_id = ?
            """,
            (
                unit,
                serving_grams,
                calories,
                protein,
                fat,
                carbs,
                now_utc,
                existing["favorite_id"],
            ),
        )
        return existing["favorite_id"], False

    @staticmethod
    def _assert_session(connection: sqlite3.Connection, session: Session) -> None:
        row = connection.execute(
            """
            SELECT 1 FROM sessions
            WHERE user_id = ? AND chat_id = ? AND state = ? AND revision = ?
            """,
            (session.user_id, session.chat_id, session.state.value, session.revision),
        ).fetchone()
        if row is None:
            raise StateConflict("The workflow changed; please use the latest prompt.")

    @staticmethod
    def _delete_exact_session(connection: sqlite3.Connection, session: Session) -> None:
        cursor = connection.execute(
            """
            DELETE FROM sessions
            WHERE user_id = ? AND chat_id = ? AND state = ? AND revision = ?
            """,
            (session.user_id, session.chat_id, session.state.value, session.revision),
        )
        if cursor.rowcount != 1:
            raise StateConflict("The workflow changed; please use the latest prompt.")
