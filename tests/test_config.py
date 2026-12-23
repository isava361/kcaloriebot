import logging
import tempfile
import unittest
from pathlib import Path

from kcaloriebot.config import ConfigError, load_settings


class SettingsTests(unittest.TestCase):
    def test_token_is_required_and_cannot_be_blank(self) -> None:
        for environ in ({}, {"BOT_TOKEN": ""}, {"BOT_TOKEN": "  \t "}):
            with self.subTest(environ=environ):
                with self.assertRaises(ConfigError):
                    load_settings(environ)

    def test_token_is_trimmed(self) -> None:
        settings = load_settings({"BOT_TOKEN": "  secret-token\n"})

        self.assertEqual(settings.bot_token, "secret-token")

    def test_default_database_path_is_absolute_and_inside_data_directory(self) -> None:
        settings = load_settings({"BOT_TOKEN": "secret-token"})

        self.assertTrue(settings.database_path.is_absolute())
        self.assertEqual(settings.database_path.name, "kcaloriebot.db")
        self.assertEqual(settings.database_path.parent.name, "data")

    def test_database_path_override_is_expanded_and_resolved(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            configured = Path(temporary_directory) / "nested" / "bot.db"
            settings = load_settings(
                {"BOT_TOKEN": "secret-token", "DATABASE_PATH": str(configured)}
            )

        self.assertEqual(settings.database_path, configured.resolve())

    def test_log_level_is_case_insensitive(self) -> None:
        settings = load_settings(
            {"BOT_TOKEN": "secret-token", "LOG_LEVEL": " warning "}
        )

        self.assertEqual(settings.log_level, logging.WARNING)

    def test_invalid_log_level_is_rejected(self) -> None:
        with self.assertRaises(ConfigError):
            load_settings({"BOT_TOKEN": "secret-token", "LOG_LEVEL": "LOUD"})

    def test_settings_repr_redacts_token(self) -> None:
        secret = "do-not-log-this-token"
        settings = load_settings({"BOT_TOKEN": secret})

        representation = repr(settings)
        self.assertNotIn(secret, representation)
        self.assertIn("<redacted>", representation)

    def test_miniapp_url_is_optional_and_requires_https(self) -> None:
        self.assertIsNone(load_settings({"BOT_TOKEN": "test"}).miniapp_url)
        for url in (
            "http://example.com",
            "https://",
            "https://user:pass@example.com",
            "https://example.com/#fragment",
        ):
            with self.subTest(url=url), self.assertRaises(ConfigError):
                load_settings({"BOT_TOKEN": "test", "MINIAPP_URL": url})
        self.assertEqual(
            load_settings(
                {"BOT_TOKEN": "test", "MINIAPP_URL": "https://example.com/"}
            ).miniapp_url,
            "https://example.com/",
        )

    def test_ai_users_default_to_the_administrator(self) -> None:
        def load(**environ: str):
            return load_settings({"BOT_TOKEN": "test", **environ})

        self.assertIsNone(load().admin_user_id)
        self.assertEqual(frozenset(), load().ai_user_ids)
        self.assertEqual(frozenset({7}), load(ADMIN_USER_ID=" 7 ").ai_user_ids)
        settings = load(ADMIN_USER_ID="7", AI_USER_IDS="8, 9")
        self.assertEqual(7, settings.admin_user_id)
        self.assertEqual(frozenset({8, 9}), settings.ai_user_ids)
        for environ in (
            {"ADMIN_USER_ID": "7,8"},
            {"ADMIN_USER_ID": "me"},
            {"AI_USER_IDS": "8,-9"},
        ):
            with self.subTest(environ=environ), self.assertRaises(ConfigError):
                load(**environ)


if __name__ == "__main__":
    unittest.main()
