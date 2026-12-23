"""Food recognition from the Mini App: background jobs and their endpoints."""

import asyncio
import base64
import importlib.util
import logging
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

if importlib.util.find_spec("aiohttp") is None:
    raise unittest.SkipTest("Install .[miniapp] to test the Mini App")

from aiohttp.test_utils import TestClient, TestServer

from kcaloriebot import analysis_jobs
from kcaloriebot.analysis_jobs import (
    AnalysisBusy,
    AnalysisJobs,
    AnalysisRequest,
    media_type,
    meal_time,
)
from kcaloriebot.config import Settings
from kcaloriebot.database import Database
from kcaloriebot.domain import StateConflict, local_datetime
from kcaloriebot.photo_ai import (
    GRAMS_OWNER,
    GRAMS_UNKNOWN,
    MAX_IMAGE_BYTES,
    NUTRITION_LABEL,
    FoodGuess,
    PhotoAnalysis,
    PhotoImage,
    PhotoUnavailable,
)
from kcaloriebot.web import ANALYSES, build_web_app
from tests.test_web import TOKEN, signed

ZONE = "Europe/Moscow"
JPEG = b"\xff\xd8\xff\xe0" + b"photo"
FOODS = (
    # Judged by eye as 100-200 g, best 150; logged higher, as the bot does.
    FoodGuess("Каша", 175.0, 100.0, 4.0, 1.0, 20.0, grams_range=(100.0, 150.0, 200.0)),
    # Two servings weighing 120 g together.
    FoodGuess(
        "Сырник",
        120.0,
        150.0,
        9.0,
        None,
        None,
        nutrition_source=NUTRITION_LABEL,
        grams_source=GRAMS_OWNER,
        servings=2.0,
    ),
    FoodGuess("Сок", None, 45.0, None, None, 11.0, grams_source=GRAMS_UNKNOWN),
)


def image(data=JPEG, kind="image/jpeg"):
    return {"media_type": kind, "data": base64.b64encode(data).decode()}


class FakeAnalyzer:
    """Answers with ``answers`` in turn; waits for ``release`` when it is set."""

    def __init__(self):
        self.calls = []
        self.answers = []
        self.release = None

    async def analyze(self, images, caption=None, **kwargs):
        self.calls.append({"images": images, "caption": caption, **kwargs})
        if self.release is not None:
            await self.release.wait()
        answer = self.answers.pop(0) if self.answers else PhotoAnalysis(FOODS, None, "")
        if isinstance(answer, Exception):
            raise answer
        return answer


class UnitTests(unittest.TestCase):
    def test_type_comes_from_the_signature(self):
        for data, kind in (
            (JPEG, "image/jpeg"),
            (b"\x89PNG\r\n\x1a\n...", "image/png"),
            (b"GIF89a...", "image/gif"),
            (b"RIFF\x00\x00\x00\x00WEBPVP8 ", "image/webp"),
            (b"RIFF\x00\x00\x00\x00WAVEfmt ", None),
            (b"\x00\x00\x00\x18ftypheic", None),
            (b"<svg>", None),
            (b"", None),
        ):
            self.assertEqual(media_type(data), kind)

    def test_meal_time_follows_the_words_and_the_open_day(self):
        now = int(datetime(2026, 6, 10, 15, tzinfo=timezone.utc).timestamp())
        for said, chosen, expected in (
            (None, None, None),
            (None, "2026-06-09T12:00", "2026-06-09T12:00"),
            ("2026-06-09T20:00", None, "2026-06-09T20:00"),
            # "Вчера вечером" while today is open.
            ("2026-06-09T20:00", "2026-06-10T18:00", "2026-06-09T20:00"),
            # "На завтрак" while June 8 is open.
            ("2026-06-10T08:00", "2026-06-08T12:00", "2026-06-08T08:00"),
            # Nothing that could not be saved.
            ("2026-06-10T23:00", "2026-06-10T18:00", "2026-06-10T18:00"),
            ("2020-06-10T23:00", None, None),
            ("завтрак", "2026-06-10T18:00", "2026-06-10T18:00"),
        ):
            with self.subTest(said=said, chosen=chosen):
                self.assertEqual(meal_time(said, chosen, ZONE, now), expected)


class JobsTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.time = 1000.0
        self.analyzer = FakeAnalyzer()

    def jobs(self, **limits):
        jobs = AnalysisJobs(self.analyzer, clock=lambda: self.time, **limits)
        self.addAsyncCleanup(jobs.close)
        return jobs

    @staticmethod
    def request(text="каша", size=0):
        images = (PhotoImage(b"x" * size, "image/jpeg"),) if size else ()
        return AnalysisRequest(text, images, None, text)

    def start(self, jobs, key, user=1, **request):
        return jobs.create(user, key, self.request(**request), ZONE)

    @staticmethod
    async def settle(*jobs):
        for job in jobs:
            await asyncio.gather(job.task, return_exceptions=True)

    async def test_expiry_and_owner(self):
        jobs = self.jobs(ttl_seconds=60)
        job_id = self.start(jobs, "a")
        self.assertGreaterEqual(len(job_id), 20)
        self.assertIsNone(jobs.get(2, job_id))
        job = jobs.get(1, job_id)
        # A running job does not expire.
        self.time += 100
        self.assertIs(jobs.get(1, job_id), job)
        await self.settle(job)
        self.time += 59
        self.assertIsNotNone(jobs.get(1, job_id))
        self.time += 1
        self.assertIsNone(jobs.get(1, job_id))
        self.assertEqual((len(jobs.jobs), len(jobs.keys)), (0, 0))

    async def test_photos_are_dropped_without_another_request(self):
        jobs = AnalysisJobs(self.analyzer, ttl_seconds=0.01)
        job_id = self.start(jobs, "a", size=10)
        await self.settle(jobs.jobs[job_id])
        await asyncio.sleep(1.1)
        self.assertEqual(jobs.jobs, {})

    async def test_running_limits(self):
        self.analyzer.release = asyncio.Event()
        jobs = self.jobs(running_total=3)
        first = self.start(jobs, "a")
        self.start(jobs, "b", text="чай")
        with self.assertRaises(AnalysisBusy):
            self.start(jobs, "c", text="суп")
        with self.assertRaises(AnalysisBusy):
            with jobs.receiving(1, "c"):
                self.fail("must be refused before the body is read")
        # The retry of a running request is let through, and starts nothing.
        with jobs.receiving(1, "a"):
            pass
        self.assertEqual(self.start(jobs, "a"), first)
        with self.assertRaises(StateConflict):
            self.start(jobs, "a", text="другое")
        # A body being received holds a place too.
        with jobs.receiving(2, "d"):
            with self.assertRaises(AnalysisBusy):
                self.start(jobs, "e", user=3)
        self.start(jobs, "e", user=3)
        with self.assertRaises(AnalysisBusy):
            self.start(jobs, "f", user=2)
        self.assertEqual(jobs.uploads, {})

    async def test_memory_is_bounded_and_running_jobs_are_kept(self):
        jobs = self.jobs(stored_per_user=3, max_bytes=100)
        old = self.start(jobs, "a", size=40)
        await self.settle(jobs.jobs[old])
        kept = self.start(jobs, "b", text="b", size=40)
        await self.settle(jobs.jobs[kept])
        self.analyzer.release = asyncio.Event()
        running = self.start(jobs, "c", text="c", size=40)
        self.assertEqual(list(jobs.jobs), [kept, running])
        with self.assertRaises(AnalysisBusy):
            self.start(jobs, "d", text="d", size=90, user=2)
        self.assertIn(running, jobs.jobs)
        self.analyzer.release.set()
        await self.settle(jobs.jobs[running])
        for key in "efgh":
            await self.settle(jobs.jobs[self.start(jobs, key, text=key)])
        self.assertEqual(len(jobs.jobs), 3)
        # A key whose job was dropped still does not pay twice.
        calls = len(self.analyzer.calls)
        self.assertEqual(self.start(jobs, "a", size=40), old)
        self.assertEqual(len(self.analyzer.calls), calls)

    async def test_timeout_bug_and_shutdown(self):
        self.analyzer.release = asyncio.Event()
        jobs = self.jobs(timeout_seconds=0.01)
        job = jobs.jobs[self.start(jobs, "a")]
        with self.assertLogs("kcaloriebot.analysis_jobs", logging.WARNING):
            await self.settle(job)
        self.assertEqual(job.status, "failed")
        self.analyzer.release = None
        self.analyzer.answers = [RuntimeError("съел секрет")]
        job = jobs.jobs[self.start(jobs, "b", text="b")]
        with self.assertLogs("kcaloriebot.analysis_jobs", logging.ERROR) as logs:
            await self.settle(job)
        self.assertEqual(job.status, "failed")
        self.assertIn("RuntimeError", logs.output[0])
        self.assertIn("analysis_jobs.py", logs.output[0])
        self.assertNotIn("секрет", logs.output[0])
        self.analyzer.release = asyncio.Event()
        jobs = self.jobs()
        job = jobs.jobs[self.start(jobs, "c")]
        await asyncio.sleep(0)
        await jobs.close()
        self.assertTrue(job.task.cancelled())


class AnalysisApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.store = Database(Path(self.directory.name) / "test.db")
        self.analyzer = FakeAnalyzer()
        self.app = build_web_app(
            Settings(
                TOKEN,
                self.store.path,
                logging.INFO,
                ai_user_ids=frozenset({123, 124, 125}),
            ),
            self.store,
            analyzer=self.analyzer,
        )
        self.jobs = self.app[ANALYSES]
        self.client = TestClient(TestServer(self.app))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)
        for user in (123, 124, 999):
            self.store.set_timezone(user, ZONE)

    async def call(self, method, path="", data=None, *, status, **kwargs):
        user = kwargs.pop("user", 123)
        if data is not None:
            kwargs["json"] = data
        response = await self.client.request(
            method,
            "/api/analysis" + path,
            headers={
                "Authorization": "tma " + signed(user),
                "Idempotency-Key": kwargs.pop("key", None) or str(uuid4()),
                **kwargs.pop("headers", {}),
            },
            **kwargs,
        )
        body = await response.json()
        self.assertEqual(response.status, status, body)
        if status >= 400:
            self.assertRegex(body["error"], "[а-я]")
        return body

    async def start(self, data=None, **kwargs):
        body = await self.call(
            "POST", "", data or {"text": "каша"}, status=202, **kwargs
        )
        return body["id"]

    async def result(self, job_id, **kwargs):
        task = self.jobs.jobs[job_id].task
        await asyncio.gather(task, return_exceptions=True)
        return await self.call("GET", "/" + job_id, status=200, **kwargs)

    def local(self, **ago):
        moment = local_datetime(int(time.time()), ZONE) - timedelta(**ago)
        return moment.strftime("%Y-%m-%dT%H:%M")

    async def test_photo_and_text_to_saved_entries(self):
        self.store.add_favorite(123, "Каша", 100, 4, 1, 20)
        self.store.add_entry(124, int(time.time()), "Чужое", 100, 100)
        self.analyzer.release = asyncio.Event()
        self.analyzer.answers = [PhotoAnalysis(FOODS, 80.5, "На глаз", "С маслом?")]
        chosen = self.local(days=1)
        job_id = await self.start(
            {
                # The declared type is wrong; the signature decides.
                "images": [image(kind="image/png")],
                "text": "  завтрак ",
                "eaten_at": chosen,
            }
        )
        pending = await self.call("GET", "/" + job_id, status=200)
        self.assertEqual(pending, {"status": "pending", "error": None, "result": None})
        self.analyzer.release.set()
        data = await self.result(job_id)
        self.assertEqual((data["status"], data["error"]), ("ready", None))
        call = self.analyzer.calls[0]
        self.assertEqual(call["images"], (PhotoImage(JPEG, "image/jpeg"),))
        self.assertEqual(call["caption"], "завтрак")
        self.assertEqual([food.name for food in call["owner_foods"]], ["Каша"])
        self.assertEqual((call["previous"], call["corrections"]), (None, ()))
        self.assertIsNotNone(call["local_now"].tzinfo)
        self.assertEqual(call["local_now"].utcoffset(), timedelta(hours=3))
        result = data["result"]
        self.assertEqual(
            (result["weight_kg"], result["comment"], result["question"]),
            (80.5, "На глаз", "С маслом?"),
        )
        self.assertEqual(result["eaten_at"], chosen)
        porridge, pancake, juice = result["foods"]
        self.assertEqual(
            porridge,
            {
                "name": "Каша",
                "unit": "100g",
                "values": {"calories": 100, "protein": 4, "fat": 1, "carbs": 20},
                "amount": 175,
                "serving_grams": None,
                "nutrition_source": "estimate",
                "weight_estimated": True,
                "grams_range": [100, 150, 200],
            },
        )
        self.assertEqual(
            (pancake["unit"], pancake["amount"], pancake["serving_grams"]),
            ("serving", 2, 60),
        )
        self.assertFalse(pancake["weight_estimated"])
        self.assertEqual((juice["amount"], juice["weight_estimated"]), (None, False))
        # What the page then saves equals what the bot would have logged.
        response = await self.client.post(
            "/api/entries/batch",
            json={
                "eaten_at": result["eaten_at"],
                "weight_kg": result["weight_kg"],
                "items": [
                    {
                        "name": food["name"],
                        "unit": food["unit"],
                        **food["values"],
                        "grams" if food["unit"] == "100g" else "amount": food["amount"]
                        or 200,
                        "serving_grams": food["serving_grams"],
                    }
                    for food in result["foods"]
                ],
            },
            headers={
                "Authorization": "tma " + signed(),
                "Idempotency-Key": str(uuid4()),
            },
        )
        saved = (await response.json())["entries"]
        self.assertEqual(
            [(e["nutrition"]["calories"], e["nutrition"]["grams"]) for e in saved],
            [(175, 175), (300, 120), (90, 200)],
        )

    async def test_only_listed_users_and_only_their_own_jobs(self):
        job_id = await self.start()
        for user in (999, 555):
            for method, path, data in (
                ("POST", "", {"text": "каша"}),
                ("GET", "/" + job_id, None),
                ("POST", f"/{job_id}/correct", {"text": "нет"}),
                ("DELETE", "/" + job_id, None),
            ):
                await self.call(method, path, data, user=user, status=403)
        for method, path, data in (
            ("GET", "/" + job_id, None),
            ("POST", f"/{job_id}/correct", {"text": "нет"}),
            ("DELETE", "/" + job_id, None),
        ):
            await self.call(method, path, data, user=124, status=404)
        self.assertEqual(len(self.analyzer.calls), 1)
        await self.result(job_id)
        response = await self.client.post("/api/analysis", json={"text": "каша"})
        self.assertEqual(response.status, 401)
        # Allowed, but without a timezone there are no local times.
        await self.call("POST", "", {"text": "каша"}, user=125, status=400)
        self.assertTrue(
            (
                await (
                    await self.client.get(
                        "/api/diary", headers={"Authorization": "tma " + signed()}
                    )
                ).json()
            )["ai"]
        )

    async def test_no_analyzer_means_no_access(self):
        app = build_web_app(
            Settings(
                TOKEN, self.store.path, logging.INFO, ai_user_ids=frozenset({123})
            ),
            self.store,
        )
        client = TestClient(TestServer(app))
        await client.start_server()
        self.addAsyncCleanup(client.close)
        headers = {"Authorization": "tma " + signed(), "Idempotency-Key": str(uuid4())}
        response = await client.post(
            "/api/analysis", json={"text": "каша"}, headers=headers
        )
        self.assertEqual(response.status, 403)
        settings = await (await client.get("/api/settings", headers=headers)).json()
        self.assertFalse(settings["ai"])

    async def test_a_retry_pays_once(self):
        self.analyzer.release = asyncio.Event()
        key, data = str(uuid4()), {"text": "каша", "images": [image()]}
        ids = await asyncio.gather(
            *[self.start(data, key=key) for _ in range(2)],
        )
        ids.append(await self.start(data, key=key))
        self.assertEqual(len(set(ids)), 1)
        await self.call("POST", "", {"text": "суп"}, key=key, status=409)
        # Another user's identical key is another operation.
        self.assertNotIn(await self.start(data, key=key, user=124), ids)
        self.assertEqual(len(self.analyzer.calls), 2)
        await self.start({"text": "чай"})
        body = await self.call("POST", "", {"text": "сок"}, status=429)
        self.assertIn("Дождитесь", body["error"])
        # Deleting cancels the work and frees the place; the key stays used.
        task = self.jobs.jobs[ids[0]].task
        await self.call("DELETE", "/" + ids[0], status=200)
        await asyncio.gather(task, return_exceptions=True)
        self.assertTrue(task.cancelled())
        await self.call("GET", "/" + ids[0], status=404)
        self.assertEqual(await self.start(data, key=key), ids[0])
        self.assertEqual(len(self.analyzer.calls), 3)
        self.analyzer.release.set()
        await self.start({"text": "сок"})
        await self.call(
            "POST", "", data, headers={"Idempotency-Key": "short"}, status=400
        )

    async def test_corrections(self):
        first = PhotoAnalysis(FOODS[:1], None, "первый")
        second = PhotoAnalysis(FOODS[:1], None, "второй")
        third = PhotoAnalysis(FOODS[1:2], None, "третий")
        self.analyzer.answers = [first, second, PhotoUnavailable("нет"), third]
        self.store.add_favorite(123, "Каша", 100, 4, 1, 20)
        job_id = await self.start({"text": "каша", "images": [image()]})
        await self.result(job_id)
        # Foods saved later must not renumber the list the model was given.
        self.store.add_favorite(123, "Сок", 45, None, None, None)
        path = f"/{job_id}/correct"
        for bad in ({"text": " "}, {"text": "x" * 501}, {"text": None}, {}, {"x": 1}):
            await self.call("POST", path, bad, status=400)
        key = str(uuid4())
        for _ in range(2):
            body = await self.call("POST", path, {"text": "200 г"}, key=key, status=202)
            self.assertEqual(body["id"], job_id)
        self.assertEqual((await self.result(job_id))["result"]["comment"], "второй")
        self.assertEqual(len(self.analyzer.calls), 2)
        # A late retry of the finished correction changes nothing either.
        await self.call("POST", path, {"text": "200 г"}, key=key, status=202)
        self.assertEqual((await self.result(job_id))["status"], "ready")
        await self.call("POST", path, {"text": "другое"}, key=key, status=409)

        with self.assertLogs("kcaloriebot.analysis_jobs", logging.WARNING):
            await self.call("POST", path, {"text": "без масла"}, status=202)
            failed = await self.result(job_id)
        # Still ready to save, and the error says the correction was lost.
        self.assertEqual(failed["status"], "ready")
        self.assertIn("Прежний результат", failed["error"])
        self.assertEqual(failed["result"]["comment"], "второй")
        await self.call("POST", path, {"text": "это сырник"}, status=202)
        done = await self.result(job_id)
        self.assertEqual((done["status"], done["error"]), ("ready", None))
        self.assertEqual(done["result"]["comment"], "третий")
        first_call, *_, last = self.analyzer.calls
        self.assertIs(last["previous"], second)
        # The failed correction is not repeated, as in the bot.
        self.assertEqual(last["corrections"], ("200 г", "это сырник"))
        self.assertEqual(last["owner_foods"], first_call["owner_foods"])
        self.assertEqual(last["images"], first_call["images"])
        self.assertIsNotNone(last["local_now"].tzinfo)

    async def test_corrections_need_a_finished_result(self):
        self.analyzer.release = asyncio.Event()
        self.analyzer.answers = [PhotoUnavailable("нет")]
        job_id = await self.start()
        path = f"/{job_id}/correct"
        await self.call("POST", path, {"text": "200 г"}, status=409)
        self.analyzer.release.set()
        with self.assertLogs("kcaloriebot.analysis_jobs", logging.WARNING):
            failed = await self.result(job_id)
        self.assertEqual((failed["status"], failed["result"]), ("failed", None))
        self.assertTrue(failed["error"])
        await self.call("POST", path, {"text": "200 г"}, status=409)

    async def test_invalid_input_starts_nothing(self):
        good = image()
        for data in (
            {},
            [],
            {"text": "  "},
            {"text": 5},
            {"text": "x" * 501},
            {"text": "каша", "user_id": 999},
            {"text": "каша", "images": {}},
            {"images": [good] * 11},
            {"images": ["data"]},
            {"images": [{**good, "url": "x"}]},
            {"images": [{"data": good["data"]}]},
            {"images": [{**good, "data": "не base64"}]},
            {"images": [{**good, "data": good["data"] + "\n"}]},
            {"images": [image(b"<svg></svg>")]},
            {"images": [image(b"")]},
            {"text": "каша", "eaten_at": "вчера"},
            {"text": "каша", "eaten_at": self.local(days=-2)},
        ):
            with self.subTest(data=str(data)[:80]):
                await self.call("POST", "", data, status=400)
        json_type = {"Content-Type": "application/json"}
        await self.call("POST", data=None, headers=json_type, status=400)
        self.assertEqual(self.analyzer.calls, [])
        self.assertEqual((self.jobs.jobs, self.jobs.uploads), ({}, {}))

    async def test_size_limits(self):
        # Larger than any other request may be, but fine for photos.
        await self.start({"images": [image(JPEG + b"x" * 200_000)]})
        body = await self.call(
            "POST",
            "",
            {"images": [image(JPEG + b"x" * MAX_IMAGE_BYTES)]},
            status=400,
        )
        self.assertIn("5 МБ", body["error"])
        with patch.object(analysis_jobs, "MAX_REQUEST_IMAGE_BYTES", 100):
            await self.call(
                "POST", "", {"images": [image(JPEG + b"x" * 60)] * 2}, status=400
            )
        with patch("kcaloriebot.web.MAX_BODY_BYTES", 1000):
            await self.call("POST", "", {"text": "x" * 2000}, status=413)

            async def chunks():
                for _ in range(50):
                    yield b" " * 100

            # Without a Content-Length the limit applies while reading.
            headers = {
                "Authorization": "tma " + signed(),
                "Idempotency-Key": str(uuid4()),
                "Content-Type": "application/json",
            }
            response = await self.client.post(
                "/api/analysis", data=chunks(), headers=headers
            )
            self.assertEqual(response.status, 413)
            # Strangers are refused before any of the body is read.
            headers["Authorization"] = "tma " + signed(999)
            response = await self.client.post(
                "/api/analysis", data=chunks(), headers=headers
            )
            self.assertEqual(response.status, 403)
        # The other routes keep the small limit.
        response = await self.client.post(
            "/api/entries/batch",
            json={"items": "x" * 70_000},
            headers={
                "Authorization": "tma " + signed(),
                "Idempotency-Key": str(uuid4()),
            },
        )
        self.assertEqual(response.status, 413)
        self.assertEqual(self.jobs.uploads, {})

    async def test_shutdown_cancels_running_work(self):
        self.analyzer.release = asyncio.Event()
        job_id = await self.start()
        task = self.jobs.jobs[job_id].task
        await self.client.close()
        self.assertTrue(task.cancelled())


if __name__ == "__main__":
    unittest.main()
