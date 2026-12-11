import asyncio
import json
import os
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx

from gerasibot.config import Config, UserError
from gerasibot.photo_review import PhotoReviewer, review_args
from gerasibot.telegram import Telegram

CONFIG = Config.from_env({})
COMPLETE = {"status": "complete", "message": "Всё верно"}
MODEL_COMPLETE = {**COMPLETE, "handwriting": None}


class PhotoReviewerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name)
        self.images = [self.directory / "first.jpg", self.directory / "second.jpg"]
        for image in self.images:
            image.write_bytes(b"\xff\xd8\xffimage")

    async def run_reviewer(self, value=MODEL_COMPLETE):
        process = AsyncMock()
        process.returncode = 0

        async def communicate(data):
            (self.directory / "answer.json").write_text(json.dumps(value))
            return None, None

        process.communicate.side_effect = communicate
        with (
            patch("gerasibot.photo_review.assert_codex_login", new_callable=AsyncMock) as login,
            patch(
                "gerasibot.photo_review.asyncio.create_subprocess_exec", return_value=process
            ) as spawn,
            patch("gerasibot.photo_review._terminate_tree", new_callable=AsyncMock) as terminate,
            patch.dict(
                os.environ, {"TELEGRAM_BOT_TOKEN": "private-token", "OPENAI_API_KEY": "private-key"}
            ),
        ):
            result = await PhotoReviewer(CONFIG).check(
                self.directory,
                [
                    {
                        "role": "user",
                        "text": "Проверь; $(do-not-run)",
                        "photos": [p.name for p in self.images],
                    }
                ],
                self.images,
            )
            login.assert_awaited_once()
            terminate.assert_awaited_once_with(process)
            args = spawn.call_args.args
            self.assertNotIn("private-token", spawn.call_args.kwargs["env"].values())
            self.assertNotIn("OPENAI_API_KEY", spawn.call_args.kwargs["env"])
            self.assertNotIn("Проверь; $(do-not-run)", args)
            self.assertIn(b"$(do-not-run)", process.communicate.call_args.args[0])
            self.assertEqual(args.count("--image"), 2)
        return result

    async def test_images_are_attached_directly_with_clean_ephemeral_read_only_context(self):
        self.assertEqual(await self.run_reviewer(), COMPLETE)
        args = review_args(CONFIG, self.directory, self.images)
        for flag in ["--ignore-user-config", "--ephemeral", "--output-schema"]:
            self.assertIn(flag, args)
        self.assertEqual(args[args.index("--sandbox") + 1], "read-only")
        self.assertFalse(any("dangerously" in flag for flag in args))
        self.assertIn("features.shell_tool=false", args)
        self.assertEqual((self.directory / "answer.json").stat().st_mode & 0o777, 0o600)

    async def test_question_is_returned_without_waiting_inside_codex(self):
        value = {"status": "needs_clarification", "message": "Пришли условие"}
        self.assertEqual(await self.run_reviewer({**value, "handwriting": None}), value)

    async def test_clarifying_question_includes_score_for_visible_handwriting(self):
        result = await self.run_reviewer(
            {
                "status": "needs_clarification",
                "message": "Пришли фото оставшихся ответов.",
                "handwriting": {"score": 8, "feedback": "Написанное читается легко."},
            }
        )
        self.assertEqual(
            result,
            {
                "status": "needs_clarification",
                "message": (
                    "Пришли фото оставшихся ответов.\n\n"
                    "🟢 Почерк — 8/10\nНаписанное читается легко."
                ),
            },
        )

    async def test_handwriting_score_is_rendered_separately_with_its_color(self):
        examples = [(0, "🔴"), (4, "🔴"), (5, "🟡"), (7, "🟡"), (8, "🟢"), (10, "🟢")]
        for score, marker in examples:
            with self.subTest(score=score):
                result = await self.run_reviewer(
                    {
                        **MODEL_COMPLETE,
                        "handwriting": {"score": score, "feedback": "Разборчивая запись."},
                    }
                )
                self.assertEqual(result["status"], "complete")
                self.assertEqual(
                    result["message"],
                    f"Всё верно\n\n{marker} Почерк — {score}/10\nРазборчивая запись.",
                )

    async def test_handwriting_score_outside_the_scale_is_rejected(self):
        for score in (-1, 11, 6.5, True):
            with self.subTest(score=score), self.assertRaises(UserError) as error:
                await self.run_reviewer(
                    {
                        **MODEL_COMPLETE,
                        "handwriting": {"score": score, "feedback": "Разборчивая запись."},
                    }
                )
            self.assertEqual(error.exception.code, "PHOTO_CODEX_RESULT")

    async def test_unknown_status_or_oversized_output_is_rejected(self):
        for value in [
            {**MODEL_COMPLETE, "status": "unknown"},
            {**MODEL_COMPLETE, "message": " "},
            {**MODEL_COMPLETE, "message": "А" * 3501},
            {**MODEL_COMPLETE, "command": "do not run"},
        ]:
            with self.subTest(value=list(value)), self.assertRaises(UserError) as error:
                await self.run_reviewer(value)
            self.assertEqual(error.exception.code, "PHOTO_CODEX_RESULT")

    async def test_timeout_and_cancellation_stop_the_subprocess(self):
        process = AsyncMock()
        process.returncode = None
        started = asyncio.Event()

        async def communicate(_data):
            started.set()
            await asyncio.Event().wait()

        process.communicate.side_effect = communicate
        with (
            patch("gerasibot.photo_review.assert_codex_login", new_callable=AsyncMock),
            patch("gerasibot.photo_review.asyncio.create_subprocess_exec", return_value=process),
            patch("gerasibot.photo_review._terminate_tree", new_callable=AsyncMock) as terminate,
        ):
            with self.assertRaises(UserError) as error:
                await PhotoReviewer(replace(CONFIG, photo_timeout=0.01)).check(
                    self.directory, [], self.images
                )
            self.assertEqual(error.exception.code, "PHOTO_CODEX_TIMEOUT")
            terminate.assert_awaited_once_with(process)
            terminate.reset_mock()
            started.clear()
            task = asyncio.create_task(PhotoReviewer(CONFIG).check(self.directory, [], self.images))
            await started.wait()
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            terminate.assert_awaited_once_with(process)


class PhotoDownloadTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "photo.jpg"
        self.token = "123:private-token"
        self.requests = []

    def transport(
        self, *, file_path="photos/file_1.jpg", size=30, content=b"\xff\xd8\xfftest", redirect=False
    ):
        def route(request):
            self.requests.append(request)
            self.assertEqual(request.url.host, "api.telegram.org")
            if request.method == "POST":
                return httpx.Response(
                    200, json={"ok": True, "result": {"file_path": file_path, "file_size": size}}
                )
            if redirect:
                return httpx.Response(302, headers={"Location": "https://evil.test/private-token"})
            return httpx.Response(200, content=content)

        return httpx.MockTransport(route)

    async def test_downloads_private_image_to_generated_local_path(self):
        async with httpx.AsyncClient(transport=self.transport()) as client:
            await Telegram(self.token, client).download_photo("telegram-file-id", self.path)
        self.assertEqual(self.path.read_bytes(), b"\xff\xd8\xfftest")
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(len(self.requests), 2)

    async def test_foreign_or_traversal_file_paths_and_oversized_metadata_are_rejected(self):
        for file_path, size in [
            ("https://evil.test/file.jpg", 1),
            ("photos/../file.jpg", 1),
            ("photos/file.jpg", 21 * 1024 * 1024),
        ]:
            async with httpx.AsyncClient(
                transport=self.transport(file_path=file_path, size=size)
            ) as client:
                with self.subTest(file_path=file_path), self.assertRaises(UserError):
                    await Telegram(self.token, client).download_photo("file-id", self.path)
        self.assertFalse(self.path.exists())
        self.assertTrue(all(request.method == "POST" for request in self.requests))

    async def test_redirect_does_not_send_token_to_another_host(self):
        async with httpx.AsyncClient(
            transport=self.transport(redirect=True), follow_redirects=True
        ) as client:
            with self.assertRaises(UserError) as error:
                await Telegram(self.token, client).download_photo("file-id", self.path)
            self.assertNotIn(self.token, str(error.exception))
        self.assertEqual(len(self.requests), 2)
        self.assertFalse(self.path.exists())

    async def test_invalid_image_is_removed_and_errors_do_not_expose_bot_token(self):
        async with httpx.AsyncClient(transport=self.transport(content=b"not-an-image")) as client:
            with self.assertRaises(UserError) as error:
                await Telegram(self.token, client).download_photo("file-id", self.path)
            self.assertEqual(error.exception.code, "PHOTO_FORMAT")
        self.assertFalse(self.path.exists())

        def fail(request):
            raise httpx.ConnectError(str(request.url), request=request)

        async with httpx.AsyncClient(transport=httpx.MockTransport(fail)) as client:
            with self.assertRaises(UserError) as error:
                await Telegram(self.token, client).download_photo("file-id", self.path)
            self.assertNotIn(self.token, str(error.exception))
