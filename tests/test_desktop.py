import asyncio
import json
import os
import re
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from gerasibot.config import DASHBOARD_URL, Config, UserError
from gerasibot.desktop import (
    RESULT_LIMIT,
    build_prompt,
    inspect_desktop_account,
    queue_message,
    read_result,
    validate_result,
)

THREAD_ID = "11111111-2222-4333-8444-555555555555"
RESULT = {
    "request_id": "test-request",
    "status": "authorized",
    "name": "Тестовый ученик",
    "grade": "4 класс",
    "email": "",
    "message": "",
    "source": "computer_use",
}


def config():
    return Config.from_env({"CODEX_BACKEND": "desktop", "CODEX_DESKTOP_THREAD_ID": THREAD_ID})


def job_from_prompt(prompt):
    request_id = re.search(r"Идентификатор: ([0-9a-f]{32})", prompt).group(1)
    path = re.search(r"JSON без Markdown в (.+/result.json):", prompt).group(1)
    return request_id, Path(path)


class DesktopResultTests(unittest.TestCase):
    def test_account_result_is_correlated_to_request(self):
        account = validate_result(RESULT, "test-request")
        self.assertEqual(
            account,
            {
                "status": "authorized",
                "name": "Тестовый ученик",
                "grade": "4 класс",
                "email": "",
            },
        )
        with self.assertRaises(UserError):
            validate_result(RESULT, "another-request")

    def test_wrong_source_and_empty_authorized_account_are_rejected(self):
        for value in (
            {**RESULT, "source": "cli"},
            {**RESULT, "name": "", "email": ""},
            {**RESULT, "status": []},
            {**RESULT, "email": None},
        ):
            with self.subTest(value=value), self.assertRaises(UserError):
                validate_result(value, "test-request")

    def test_human_action_is_reported_instead_of_fake_account(self):
        with self.assertRaises(UserError) as error:
            validate_result(
                {
                    **RESULT,
                    "status": "needs_user_action",
                    "message": "Фоксфорд просит войти заново.",
                },
                "test-request",
            )
        self.assertEqual(error.exception.code, "DESKTOP_NEEDS_USER")
        self.assertIn("войти заново", str(error.exception))

    def test_prompt_uses_fixed_task_and_native_tools(self):
        prompt = build_prompt("test-request", Path("/tmp/job/result.json"))
        self.assertIn(DASHBOARD_URL, prompt)
        self.assertIn("встроенное управление", prompt)
        self.assertIn("Не используй Playwright, CDP", prompt)
        self.assertIn("CANCELLED или EXPIRED", prompt)

    def test_partial_json_is_retried_and_large_or_linked_files_are_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "result.json"
            self.assertIsNone(read_result(path))
            path.write_text('{"request_id":')
            self.assertIsNone(read_result(path))
            path.write_text("x" * (RESULT_LIMIT + 1))
            with self.assertRaises(UserError):
                read_result(path)
            path.unlink()
            target = Path(temp) / "other.json"
            target.write_text(json.dumps(RESULT))
            path.symlink_to(target)
            with self.assertRaises(UserError):
                read_result(path)

    def test_thread_id_and_backend_are_validated(self):
        with self.assertRaises(UserError):
            Config.from_env({"CODEX_BACKEND": "unsupported"})
        with self.assertRaises(UserError):
            Config.from_env({}).require_desktop_thread()
        config().require_desktop_thread()


class DesktopBridgeTests(unittest.IsolatedAsyncioTestCase):
    async def test_desktop_result_is_delivered_and_private_job_is_removed(self):
        with tempfile.TemporaryDirectory() as temp:
            paths = []

            async def queue(_config, prompt):
                request_id, path = job_from_prompt(prompt)
                paths.append(path)
                self.assertEqual(path.parent.stat().st_mode & 0o777, 0o700)
                path.write_text(json.dumps({**RESULT, "request_id": request_id}))

            result = await inspect_desktop_account(config(), queue=queue, jobs_dir=Path(temp))
            self.assertEqual(result["name"], RESULT["name"])
            self.assertFalse(paths[0].parent.exists())

    async def test_a_result_from_another_job_is_never_delivered(self):
        with tempfile.TemporaryDirectory() as temp:

            async def queue(_config, prompt):
                _, path = job_from_prompt(prompt)
                path.write_text(json.dumps(RESULT))

            with self.assertRaises(UserError) as error:
                await inspect_desktop_account(config(), queue=queue, jobs_dir=Path(temp))
            self.assertEqual(error.exception.code, "DESKTOP_RESULT")

    async def test_queue_failure_cleans_job_without_waiting(self):
        with tempfile.TemporaryDirectory() as temp:
            with self.assertRaises(UserError):
                await inspect_desktop_account(
                    config(),
                    queue=AsyncMock(side_effect=UserError("DESKTOP_QUEUE", "test")),
                    jobs_dir=Path(temp),
                )
            entries = await asyncio.to_thread(lambda: list(Path(temp).iterdir()))
            self.assertEqual(entries, [])

    async def test_timeout_marks_job_expired_for_the_desktop_agent(self):
        with tempfile.TemporaryDirectory() as temp:
            times = iter([0, 301])
            with self.assertRaises(UserError) as error:
                await inspect_desktop_account(
                    config(),
                    queue=AsyncMock(),
                    jobs_dir=Path(temp),
                    now=lambda: next(times),
                )
            self.assertEqual(error.exception.code, "DESKTOP_TIMEOUT")
            expired = await asyncio.to_thread(lambda: list(Path(temp).glob("*/EXPIRED")))
            self.assertEqual(len(expired), 1)

    async def test_cancelled_job_is_marked_for_the_desktop_agent(self):
        with tempfile.TemporaryDirectory() as temp:
            with self.assertRaises(asyncio.CancelledError):
                await inspect_desktop_account(
                    config(),
                    queue=AsyncMock(side_effect=asyncio.CancelledError),
                    jobs_dir=Path(temp),
                )
            cancelled = await asyncio.to_thread(lambda: list(Path(temp).glob("*/CANCELLED")))
            self.assertEqual(len(cancelled), 1)

    async def test_queue_uses_selected_thread_without_resume_or_token(self):
        process = AsyncMock()
        process.returncode = 0
        with (
            patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "do-not-forward"}),
            patch(
                "gerasibot.desktop.asyncio.create_subprocess_exec",
                return_value=process,
            ) as spawn,
        ):
            await queue_message(config(), "fixed task")
        self.assertEqual(
            spawn.call_args.args[1:], ("queue", "--thread", THREAD_ID, "--message", "fixed task")
        )
        self.assertEqual(
            spawn.call_args_list[0].args, ("/usr/bin/open", "-g", f"codex://threads/{THREAD_ID}")
        )
        self.assertEqual(spawn.await_count, 2)
        for call in spawn.call_args_list:
            self.assertNotIn("TELEGRAM_BOT_TOKEN", call.kwargs["env"])
        self.assertNotIn("--resume", spawn.call_args.args)

    async def test_unavailable_desktop_app_fails_before_queueing(self):
        process = AsyncMock()
        process.returncode = 1
        with patch(
            "gerasibot.desktop.asyncio.create_subprocess_exec", return_value=process
        ) as spawn:
            with self.assertRaises(UserError) as error:
                await queue_message(config(), "fixed task")
        self.assertEqual(error.exception.code, "DESKTOP_OPEN")
        spawn.assert_awaited_once()

    async def test_bot_reads_schedule_from_api_without_codex_chat(self):
        from test_schedule import SCHEDULE

        from gerasibot.bot import run_bot

        telegram = AsyncMock()
        sent = asyncio.Event()
        updates_sent = False
        replies = []

        async def call(method, params=None):
            nonlocal updates_sent
            if method == "getMe":
                return {"id": 101, "username": "test_bot"}
            if method == "getWebhookInfo":
                return {"url": ""}
            if method == "getChat":
                return {"id": -100123456, "type": "supergroup"}
            if method == "getUpdates":
                if updates_sent:
                    await sent.wait()
                    raise asyncio.CancelledError
                updates_sent = True
                return [
                    {
                        "update_id": 1,
                        "callback_query": {
                            "id": "click",
                            "data": "foxford_schedule",
                            "from": {"id": 123},
                            "message": {"chat": {"id": 123, "type": "private"}},
                        },
                    }
                ]
            if method == "sendMessage":
                replies.append(params)
                if params["chat_id"] == -100123456:
                    sent.set()
                return {"message_id": 10}
            return True

        telegram.call.side_effect = call
        with (
            patch("gerasibot.bot.Telegram", return_value=telegram),
            patch("gerasibot.bot.run_daily_scheduler", new_callable=AsyncMock),
            patch("gerasibot.bot.run_lesson_reminder_scheduler", new_callable=AsyncMock),
            patch(
                "gerasibot.bot.PhotoRequests",
                return_value=Mock(start=AsyncMock(), aclose=AsyncMock(), handle=AsyncMock()),
            ),
            patch(
                "gerasibot.bot.FoxfordAPI",
                return_value=Mock(schedule=AsyncMock(return_value=SCHEDULE)),
            ) as api_factory,
            patch(
                "gerasibot.schedule_delivery.local_now",
                return_value=datetime.fromisoformat("2026-12-04T09:00:00+03:00"),
            ),
            patch(
                "gerasibot.schedule_delivery.DayScheduleStore",
                return_value=Mock(record_pin=Mock(return_value=[])),
            ),
            patch("gerasibot.desktop.queue_message", new_callable=AsyncMock) as queue,
        ):
            with self.assertRaises(asyncio.CancelledError):
                await run_bot(
                    replace(
                        config(),
                        token="123:test",
                        admin_ids=frozenset({123}),
                        family_chat_id=-100123456,
                        desktop_thread_id="",
                    )
                )
            queue.assert_not_awaited()
            api_factory.return_value.schedule.assert_awaited_once()
            family = [reply for reply in replies if reply["chat_id"] == -100123456]
            self.assertEqual(len(family), 1)
            self.assertIn("11:00 · Математика", family[0]["text"])
