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

    async def test_arbitrary_text_only_shows_menu(self):
        telegram = AsyncMock()
        inspect = AsyncMock(return_value=ACCOUNT)
        handler = BotHandler(telegram, AccountRequests(inspect, 0), CONFIG, AsyncMock())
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
            inspect.assert_not_awaited()
            method, params = telegram.call.call_args.args
            self.assertEqual(method, "sendMessage")
            self.assertEqual(len(params["reply_markup"]["inline_keyboard"]), 4)
        finally:
            await handler.aclose()

    async def test_account_button_is_available_to_both_admins_without_blocking_polling(self):
        telegram = AsyncMock()
        started = asyncio.Event()
        completed = asyncio.Event()

        async def inspect():
            started.set()
            await completed.wait()
            return ACCOUNT

        handler = BotHandler(telegram, AccountRequests(inspect, 0), CONFIG, AsyncMock())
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
            await started.wait()
            self.assertEqual(len(handler.deliveries), 2)
            self.assertEqual(telegram.call.await_count, 2)
            tasks = list(handler.deliveries.values())
            completed.set()
            await asyncio.gather(*tasks)
            sent = [
                call.args[1]
                for call in telegram.call.call_args_list
                if call.args[0] == "sendMessage"
            ]
            self.assertEqual({reply["chat_id"] for reply in sent}, {123, 456})
            self.assertTrue(all("Тестовый ученик" in reply["text"] for reply in sent))
        finally:
            await handler.aclose()
