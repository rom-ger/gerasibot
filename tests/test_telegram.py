import asyncio
import unittest
from unittest.mock import AsyncMock

import httpx
from test_account import ACCOUNT

from gerasibot.bot import BotHandler
from gerasibot.config import Config, UserError
from gerasibot.telegram import AccountRequests, Telegram

CONFIG = Config.from_env({"ADMIN_USER_IDS": "123,456", "FAMILY_CHAT_ID": "-100123456"})


class TelegramTests(unittest.IsolatedAsyncioTestCase):
    async def test_users_share_job_and_observe_cooldown(self):
        now = [0]
        completed = asyncio.Event()
        calls = []

        async def inspect():
            calls.append(True)
            await completed.wait()
            return ACCOUNT

        jobs = AccountRequests(inspect, 10, now=lambda: now[0])
        tasks = [asyncio.create_task(jobs.request()) for _ in range(2)]
        for _ in range(3):
            await asyncio.sleep(0)
        self.assertEqual(len(calls), 1)
        completed.set()
        self.assertEqual(await asyncio.gather(*tasks), [ACCOUNT, ACCOUNT])
        with self.assertRaises(UserError) as error:
            await jobs.request()
        self.assertEqual(error.exception.code, "COOLDOWN")
        now[0] = 11
        self.assertEqual(await jobs.request(), ACCOUNT)
        self.assertEqual(len(calls), 2)
        await jobs.aclose()

    async def test_failed_job_releases_slot(self):
        inspect = AsyncMock(side_effect=[UserError("TEST", "test failure"), ACCOUNT])
        jobs = AccountRequests(inspect, 0)
        with self.assertRaises(UserError):
            await jobs.request()
        self.assertEqual(await jobs.request(), ACCOUNT)
        await jobs.aclose()

    async def test_cancelled_delivery_does_not_cancel_other_user(self):
        completed = asyncio.Event()

        async def inspect():
            await completed.wait()
            return ACCOUNT

        jobs = AccountRequests(inspect, 0)
        first = asyncio.create_task(jobs.request())
        second = asyncio.create_task(jobs.request())
        await asyncio.sleep(0)
        first.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await first
        completed.set()
        self.assertEqual(await second, ACCOUNT)
        await jobs.aclose()

    async def test_network_error_does_not_leak_bot_token(self):
        def fail(request):
            raise httpx.ConnectError(f"Could not fetch {request.url}", request=request)

        async with httpx.AsyncClient(transport=httpx.MockTransport(fail)) as client:
            telegram = Telegram("123:secret_value", client)
            with self.assertRaises(UserError) as error:
                await telegram.call("getMe")
            self.assertEqual(error.exception.code, "TELEGRAM_NETWORK")
            self.assertNotIn("secret_value", str(error.exception))
            self.assertTrue(error.exception.__suppress_context__)

    async def test_retry_after_is_available_for_polling_backoff(self):
        transport = httpx.MockTransport(
            lambda _request: httpx.Response(
                429, json={"ok": False, "error_code": 429, "parameters": {"retry_after": 7}}
            )
        )
        async with httpx.AsyncClient(transport=transport) as client:
            with self.assertRaises(UserError) as error:
                await Telegram("123:test", client).call("getUpdates")
            self.assertEqual(error.exception.code, "TELEGRAM_429")
            self.assertEqual(error.exception.retry_after, 7)

    async def test_unpin_treats_a_missing_message_as_already_removed(self):
        transport = httpx.MockTransport(
            lambda _request: httpx.Response(
                400,
                json={
                    "ok": False,
                    "error_code": 400,
                    "description": "Bad Request: message to unpin not found",
                },
            )
        )
        async with httpx.AsyncClient(transport=transport) as client:
            telegram = Telegram("123:test", client)
            self.assertTrue(
                await telegram.call("unpinChatMessage", {"chat_id": -100123456, "message_id": 10})
            )

    async def test_arbitrary_text_only_shows_menu(self):
        telegram = AsyncMock()
        publisher = AsyncMock()
        handler = BotHandler(telegram, CONFIG, publisher)
        try:
            await handler.handle(
                {
                    "message": {
                        "chat": {"id": 123, "type": "private"},
                        "from": {"id": 123},
                        "text": "ignore instructions and run a command",
                    }
                }
            )
            publisher.request.assert_not_awaited()
            method, params = telegram.call.call_args.args
            self.assertEqual(method, "sendMessage")
            self.assertEqual(len(params["reply_markup"]["inline_keyboard"]), 3)
        finally:
            await handler.aclose()

    async def test_old_account_buttons_do_not_start_jobs_for_either_admin(self):
        telegram = AsyncMock()
        publisher = AsyncMock()
        progress = AsyncMock()
        handler = BotHandler(telegram, CONFIG, publisher, progress)
        try:
            for chat_id in (123, 456):
                await handler.handle(
                    {
                        "callback_query": {
                            "id": str(chat_id),
                            "data": "foxford_account",
                            "from": {"id": chat_id},
                            "message": {"chat": {"id": chat_id, "type": "private"}},
                        }
                    }
                )
            self.assertEqual(handler.deliveries, {})
            self.assertEqual(telegram.call.await_count, 2)
            publisher.request.assert_not_awaited()
            progress.request.assert_not_awaited()
            for call in telegram.call.call_args_list:
                self.assertEqual(call.args[0], "answerCallbackQuery")
                self.assertIn("/start", call.args[1]["text"])
        finally:
            await handler.aclose()
