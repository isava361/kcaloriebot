"""Opt-in browser checks: RUN_MINIAPP_UI=1 python -m unittest tests.test_miniapp_ui.

Playwright comes from npm ci; PLAYWRIGHT_MODULE_PATH and CHROME_PATH point to
other copies. Claude, Open Food Facts and exports to
Telegram are always stubbed in the browser.
"""

import asyncio
import os
import unittest
from json import dumps
from pathlib import Path

from kcaloriebot.domain import SessionState
from tests import test_web

# One user per scenario, so that they can run side by side.
USERS = range(123, 135)


@unittest.skipUnless(os.environ.get("RUN_MINIAPP_UI") == "1", "Opt-in Playwright check")
class BrowserTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = test_web.WebTests.asyncSetUp

    async def test_mobile_flows(self):
        for user_id in USERS:
            self.store.ensure_user(user_id)
            self.store.set_timezone(user_id, "Europe/Moscow")
        self.store.add_favorite(123, "Бедро куриное", 170, 20, 10, None)
        favorite = self.store.add_favorite(
            123, "Батончик ореховый", 400, None, None, None
        )
        self.store.start_session(
            123,
            123,
            SessionState.WAIT_FAVORITE_TO_SERVING,
            selected_favorite_id=favorite.favorite_id,
        )
        self.store.convert_favorite_to_serving(123, 123, 50)
        process = await asyncio.create_subprocess_exec(
            "node",
            str(Path(__file__).with_name("miniapp_ui.cjs")),
            str(self.client.make_url("/")),
            dumps([test_web.signed(user_id) for user_id in USERS]),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        try:
            output, _ = await asyncio.wait_for(process.communicate(), 180)
        except BaseException:
            process.kill()
            await process.wait()
            raise
        self.assertEqual(
            process.returncode, 0, output.decode("utf-8", errors="replace")
        )
