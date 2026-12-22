import asyncio
import json
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, call
from zoneinfo import ZoneInfo

from test_schedule import CONFIG, SCHEDULE

from gerasibot.bot import BotHandler
from gerasibot.config import UserError
from gerasibot.day_schedule import DayScheduleStore
from gerasibot.schedule_delivery import (
    SchedulePublisher,
    claim_daily,
    finish_daily,
    process_daily_once,
    run_daily_scheduler,
    scheduler_delay,
)

MORNING = datetime(2026, 12, 4, 9, tzinfo=ZoneInfo("Europe/Moscow"))


def callback(user_id=123, *, chat_id=None, chat_type="private", action="foxford_schedule"):
    return {
        "callback_query": {
            "id": f"click-{user_id}",
            "from": {"id": user_id},
            "data": action,
            "message": {"chat": {"id": user_id if chat_id is None else chat_id, "type": chat_type}},
        }
    }


def message(user_id=123, *, chat_id=None, chat_type="private"):
    return {
        "message": {
            "from": {"id": user_id},
            "chat": {
                "id": user_id if chat_id is None else chat_id,
                "type": chat_type,
            },
            "text": "/start",
        }
    }


class DailySchedulerClockTests(unittest.TestCase):
    def test_timezone_boundary_and_nine_oclock_without_external_trigger(self):
        with tempfile.TemporaryDirectory() as temp:
            state_dir = Path(temp)
            utc = ZoneInfo("UTC")
            previous_utc_day = datetime(2026, 12, 3, 22, 30, tzinfo=utc)
            self.assertIsNone(claim_daily(CONFIG, state_dir=state_dir, now=previous_utc_day))
            self.assertIsNone(
                claim_daily(CONFIG, state_dir=state_dir, now=MORNING.replace(hour=8, minute=59))
            )
            receipt = claim_daily(
                CONFIG, state_dir=state_dir, now=datetime(2026, 12, 4, 6, tzinfo=utc)
            )
            self.assertEqual(receipt.name, "2026-12-04.json")
            self.assertEqual(receipt.stat().st_mode & 0o777, 0o600)
            self.assertIsNone(claim_daily(CONFIG, state_dir=state_dir, now=MORNING))

    def test_start_after_nine_catches_up_only_today(self):
        with tempfile.TemporaryDirectory() as temp:
            state_dir = Path(temp)
            yesterday = claim_daily(CONFIG, state_dir=state_dir, now=MORNING.replace(day=3))
            finish_daily(yesterday, "sent")
            today = claim_daily(CONFIG, state_dir=state_dir, now=MORNING.replace(hour=12))
            self.assertEqual(today.name, "2026-12-04.json")

    def test_existing_receipts_from_previous_scheduler_are_respected(self):
        for status in ("working", "sent", "failed"):
            with self.subTest(status=status), tempfile.TemporaryDirectory() as temp:
                state_dir = Path(temp)
                (state_dir / f"2026-12-04.{status}").touch()
                self.assertIsNone(claim_daily(CONFIG, state_dir=state_dir, now=MORNING))

    def test_concurrent_claims_and_status_updates_cannot_reclaim_the_same_day(self):
        with tempfile.TemporaryDirectory() as temp:
            state_dir = Path(temp)
            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(
                    pool.map(
                        lambda _: claim_daily(CONFIG, state_dir=state_dir, now=MORNING), range(2)
                    )
                )
            receipts = [value for value in results if value is not None]
            self.assertEqual(len(receipts), 1)
            finish_daily(receipts[0], "sent")
            self.assertIsNone(claim_daily(CONFIG, state_dir=state_dir, now=MORNING))

    def test_poll_waits_exactly_until_nine_and_rechecks_clock_afterwards(self):
        self.assertEqual(scheduler_delay(CONFIG, MORNING - timedelta(seconds=7)), 7)
        self.assertEqual(
            scheduler_delay(CONFIG, (MORNING - timedelta(seconds=7)).astimezone(ZoneInfo("UTC"))), 7
        )
        self.assertEqual(scheduler_delay(CONFIG, MORNING), 30)
        self.assertEqual(scheduler_delay(CONFIG, MORNING.replace(hour=23, minute=59)), 30)


class ScheduleDeliveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def make_publisher(self, telegram=None, inspect=None, clock=None):
        self.telegram = telegram if telegram is not None else AsyncMock()
        if telegram is None:
            self.telegram.call.side_effect = lambda method, params: (
                {"message_id": 10} if method == "sendMessage" else True
            )
        self.inspect = inspect if inspect is not None else AsyncMock(return_value=SCHEDULE)
        self.publisher = SchedulePublisher(
            self.telegram,
            replace(CONFIG, cooldown=0),
            self.inspect,
            asyncio.Lock(),
            clock=clock or (lambda: MORNING),
            store=DayScheduleStore(CONFIG, self.directory, bot_id=101),
        )
        return self.publisher

    async def asyncTearDown(self):
        if hasattr(self, "publisher"):
            await self.publisher.aclose()

    async def test_only_admins_in_private_messages_get_any_response(self):
        publisher = self.make_publisher()
        handler = BotHandler(self.telegram, CONFIG, publisher)
        try:
            for update in (
                message(999),
                callback(999),
                message(123, chat_id=CONFIG.family_chat_id, chat_type="supergroup"),
                callback(123, chat_id=CONFIG.family_chat_id, chat_type="supergroup"),
                message(456, chat_id=-555, chat_type="group"),
                callback(456, chat_id=-555, chat_type="group"),
                {"message": {"chat": {"id": 123, "type": "private"}, "text": "/start"}},
                callback(999, chat_id=123),
            ):
                await handler.handle(update)
            self.telegram.call.assert_not_awaited()
            self.inspect.assert_not_awaited()
            self.assertEqual(handler.deliveries, {})
            for admin in (123, 456):
                await handler.handle(message(admin))
            self.assertEqual(self.telegram.call.await_count, 2)
        finally:
            await handler.aclose()

    async def test_two_admin_clicks_share_one_check_and_one_family_message(self):
        started = asyncio.Event()
        completed = asyncio.Event()

        async def inspect(_day):
            started.set()
            await completed.wait()
            return SCHEDULE

        publisher = self.make_publisher(inspect=AsyncMock(side_effect=inspect))
        handler = BotHandler(self.telegram, CONFIG, publisher)
        try:
            await handler.handle(callback(123))
            await handler.handle(callback(456))
            await started.wait()
            self.assertEqual(self.telegram.call.await_count, 4)
            tasks = list(handler.deliveries.values())
            completed.set()
            await asyncio.gather(*tasks)
            self.inspect.assert_awaited_once()
            sent = [
                call.args[1]
                for call in self.telegram.call.call_args_list
                if call.args[0] == "sendMessage"
                and call.args[1]["chat_id"] == CONFIG.family_chat_id
            ]
            self.assertEqual(len(sent), 1)
            self.assertEqual(sent[0]["chat_id"], CONFIG.family_chat_id)
            self.assertIn("Математика", sent[0]["text"])
            self.assertNotIn("reply_markup", sent[0])
            self.assertEqual(
                [
                    item
                    for item in self.telegram.call.await_args_list
                    if item.args[0] == "pinChatMessage"
                ],
                [
                    call(
                        "pinChatMessage",
                        {
                            "chat_id": CONFIG.family_chat_id,
                            "message_id": 10,
                            "disable_notification": True,
                        },
                    )
                ],
            )
            private = [
                call.args[1]
                for call in self.telegram.call.call_args_list
                if call.args[0] == "sendMessage"
                and call.args[1]["chat_id"] != CONFIG.family_chat_id
            ]
            self.assertEqual({reply["chat_id"] for reply in private}, {123, 456})
            self.assertTrue(
                all(
                    "Запрос принят" in reply["text"] and "Математика" not in reply["text"]
                    for reply in private
                )
            )
            completed_status = [
                call.args[1]
                for call in self.telegram.call.call_args_list
                if call.args[0] == "editMessageText"
            ]
            self.assertEqual(len(completed_status), 2)
        finally:
            await handler.aclose()

    async def test_browser_actions_wait_for_shared_lock(self):
        publisher = self.make_publisher()
        await publisher.browser_lock.acquire()
        task = asyncio.create_task(publisher.request())
        try:
            for _ in range(3):
                await asyncio.sleep(0)
            self.inspect.assert_not_awaited()
        finally:
            publisher.browser_lock.release()
        await task
        self.inspect.assert_awaited_once()

    async def test_reading_error_never_becomes_a_family_message(self):
        publisher = self.make_publisher(
            inspect=AsyncMock(side_effect=UserError("TEST", "Нужен вход."))
        )
        with self.assertRaises(UserError) as error:
            await publisher.request()
        self.assertIn("Нужен вход", str(error.exception))
        self.telegram.call.assert_not_awaited()

    async def test_refresh_pause_does_not_duplicate_the_private_limit_notification(self):
        publisher = self.make_publisher()
        await publisher.report_error(
            CONFIG.schedule_error_user_id, UserError("FOXFORD_REFRESH_PAUSED", "Пауза")
        )
        self.telegram.call.assert_not_awaited()

    async def test_date_rollover_never_publishes_previous_days_lessons(self):
        moment = [MORNING]

        async def inspect(_day):
            moment[0] = MORNING.replace(day=5)
            return SCHEDULE

        publisher = self.make_publisher(
            clock=lambda: moment[0], inspect=AsyncMock(side_effect=inspect)
        )
        with self.assertRaises(UserError) as error:
            await publisher.request()
        self.assertEqual(error.exception.code, "SCHEDULE_STALE")
        self.telegram.call.assert_not_awaited()

    async def test_failed_group_send_has_no_private_fallback(self):
        telegram = AsyncMock()
        telegram.call.side_effect = UserError("TELEGRAM_403", "Нет доступа.")
        publisher = self.make_publisher(telegram=telegram)
        with self.assertRaises(UserError):
            await publisher.request()
        telegram.call.assert_awaited_once()
        self.assertEqual(telegram.call.call_args.args[1]["chat_id"], CONFIG.family_chat_id)

    async def test_admin_sees_delivery_failure_without_receiving_schedule_in_private(self):
        telegram = AsyncMock()

        async def call(method, params):
            if method == "sendMessage" and params["chat_id"] == CONFIG.family_chat_id:
                raise UserError("TELEGRAM_403", "Нет доступа.")
            return {"message_id": 10}

        telegram.call.side_effect = call
        publisher = self.make_publisher(telegram=telegram)
        handler = BotHandler(telegram, CONFIG, publisher)
        try:
            with self.assertLogs("gerasibot.bot", level="WARNING"):
                await handler.handle(callback(123))
                await asyncio.gather(*list(handler.deliveries.values()))
            edits = [
                item.args[1]
                for item in telegram.call.call_args_list
                if item.args[0] == "editMessageText"
            ]
            self.assertEqual(len(edits), 1)
            self.assertIn("Нет доступа", edits[0]["text"])
            private_messages = [
                item.args[1]
                for item in telegram.call.call_args_list
                if item.args[0] == "sendMessage" and item.args[1]["chat_id"] == 123
            ]
            self.assertEqual(len(private_messages), 1)
            self.assertNotIn("Математика", private_messages[0]["text"])
        finally:
            await handler.aclose()

    async def test_daily_delivery_is_not_repeated_after_restart(self):
        publisher = self.make_publisher()
        with tempfile.TemporaryDirectory() as temp:
            inbox = Path(temp)
            self.assertTrue(
                await process_daily_once(CONFIG, publisher, state_dir=inbox, now=MORNING)
            )
            self.assertFalse(
                await process_daily_once(CONFIG, publisher, state_dir=inbox, now=MORNING)
            )
            states = await asyncio.to_thread(lambda: [p.name for p in inbox.iterdir()])
            self.assertEqual(states, ["2026-12-04.json"])
            receipt = await asyncio.to_thread((inbox / "2026-12-04.json").read_text)
            self.assertEqual(json.loads(receipt)["status"], "sent")
            self.assertEqual(
                [item.args[0] for item in self.telegram.call.await_args_list],
                ["sendMessage", "pinChatMessage"],
            )
            self.assertEqual(self.telegram.call.await_args.args[1]["message_id"], 10)

    async def test_new_pin_replaces_only_this_bots_schedule_in_this_chat_after_restart(self):
        publisher = self.make_publisher()
        await publisher.request()
        await publisher.aclose()
        other_chat = replace(CONFIG, family_chat_id=-555)
        DayScheduleStore(other_chat, self.directory, bot_id=101).record_pin(8)
        DayScheduleStore(CONFIG, self.directory, bot_id=102).record_pin(9)

        publisher = self.make_publisher()
        self.telegram.call.side_effect = [{"message_id": 11}, True, True]
        await process_daily_once(CONFIG, publisher, state_dir=self.directory / "inbox", now=MORNING)
        self.assertEqual(
            [item.args[0] for item in self.telegram.call.await_args_list],
            ["sendMessage", "pinChatMessage", "unpinChatMessage"],
        )
        self.assertEqual(self.telegram.call.await_args_list[1].args[1]["message_id"], 11)
        self.telegram.call.assert_called_with(
            "unpinChatMessage", {"chat_id": CONFIG.family_chat_id, "message_id": 10}
        )

    async def test_failed_pin_keeps_previous_schedule_for_next_success(self):
        publisher = self.make_publisher()
        await publisher.request()
        self.telegram.call.reset_mock()
        self.telegram.call.side_effect = [
            {"message_id": 11},
            UserError("TELEGRAM_400", "Недостаточно прав."),
            {"message_id": 12},
            False,
            {"message_id": 13},
            True,
            True,
        ]
        with self.assertLogs("gerasibot.telegram", level="WARNING"):
            await publisher.request()
            await publisher.request()
        self.assertEqual(self.telegram.call.await_count, 4)
        await publisher.request()
        self.telegram.call.assert_called_with(
            "unpinChatMessage", {"chat_id": CONFIG.family_chat_id, "message_id": 10}
        )

    async def test_failed_unpin_is_retried_until_success_and_then_forgotten(self):
        publisher = self.make_publisher()
        await publisher.request()
        self.telegram.call.side_effect = [
            {"message_id": 11},
            True,
            UserError("TELEGRAM_NETWORK", "Ошибка связи."),
        ]
        with self.assertLogs("gerasibot.schedule_delivery", level="WARNING"):
            self.assertEqual(await publisher.request(), {"message_id": 11})
        await publisher.aclose()

        publisher = self.make_publisher()
        self.telegram.call.side_effect = [
            {"message_id": 12},
            True,
            True,
            True,
            {"message_id": 13},
            True,
            True,
        ]
        await publisher.request()
        await publisher.request()
        self.assertEqual(
            [
                params["message_id"]
                for (method, params), _ in self.telegram.call.await_args_list
                if method == "unpinChatMessage"
            ],
            [10, 11, 12],
        )

    async def test_daily_schedule_is_sent_even_when_pinning_fails(self):
        publisher = self.make_publisher()
        self.telegram.call.side_effect = [
            {"message_id": 10},
            UserError("TELEGRAM_400", "Недостаточно прав."),
        ]
        with tempfile.TemporaryDirectory() as temp:
            inbox = Path(temp)
            with self.assertLogs("gerasibot.telegram", level="WARNING"):
                await process_daily_once(CONFIG, publisher, state_dir=inbox, now=MORNING)
            receipt = await asyncio.to_thread((inbox / "2026-12-04.json").read_text)
            self.assertEqual(json.loads(receipt)["status"], "sent")
        self.assertEqual(self.telegram.call.await_count, 2)

    async def test_uncertain_telegram_delivery_is_not_retried_automatically(self):
        publisher = AsyncMock(is_holiday=lambda day: False)
        publisher.request.side_effect = UserError("TELEGRAM_NETWORK", "Сеть недоступна.")
        with tempfile.TemporaryDirectory() as temp:
            inbox = Path(temp)
            with self.assertLogs("gerasibot.schedule_delivery", level="ERROR"):
                await process_daily_once(CONFIG, publisher, state_dir=inbox, now=MORNING)
            await process_daily_once(CONFIG, publisher, state_dir=inbox, now=MORNING)
            publisher.request.assert_awaited_once()
            self.assertEqual(publisher.report_error.call_args.args[0], 189815350)
            receipt = await asyncio.to_thread((inbox / "2026-12-04.json").read_text)
            self.assertEqual(json.loads(receipt)["status"], "failed")

    async def test_cancellation_keeps_claim_to_avoid_duplicate_after_restart(self):
        publisher = AsyncMock(is_holiday=lambda day: False)
        publisher.request.side_effect = asyncio.CancelledError
        with tempfile.TemporaryDirectory() as temp:
            inbox = Path(temp)
            with self.assertRaises(asyncio.CancelledError):
                await process_daily_once(CONFIG, publisher, state_dir=inbox, now=MORNING)
            self.assertFalse(
                await process_daily_once(CONFIG, publisher, state_dir=inbox, now=MORNING)
            )
            receipt = await asyncio.to_thread((inbox / "2026-12-04.json").read_text)
            self.assertEqual(json.loads(receipt)["status"], "working")
            publisher.report_error.assert_not_awaited()

    async def test_daily_run_joins_an_in_progress_manual_publication(self):
        completed = asyncio.Event()
        started = asyncio.Event()

        async def inspect(_day):
            started.set()
            await completed.wait()
            return SCHEDULE

        publisher = self.make_publisher(inspect=AsyncMock(side_effect=inspect))
        joined = asyncio.Event()

        async def join_publication(*, manual):
            joined.set()
            return await publisher.request(manual=manual)

        with tempfile.TemporaryDirectory() as temp:
            inbox = Path(temp)
            manual = asyncio.create_task(publisher.request())
            await started.wait()
            daily = asyncio.create_task(
                process_daily_once(
                    CONFIG,
                    SimpleNamespace(request=join_publication, is_holiday=publisher.is_holiday),
                    state_dir=inbox,
                    now=MORNING,
                )
            )
            await joined.wait()
            completed.set()
            await asyncio.gather(manual, daily)
            self.inspect.assert_awaited_once()
            self.assertEqual(
                [item.args[0] for item in self.telegram.call.await_args_list],
                ["sendMessage", "pinChatMessage"],
            )

    async def test_holiday_during_schedule_fetch_releases_claim_and_allows_manual_request(self):
        holidays = set()

        async def inspect(day):
            holidays.add(day)
            return SCHEDULE

        publisher = self.make_publisher(inspect=AsyncMock(side_effect=inspect))
        publisher.is_holiday = holidays.__contains__
        inbox = self.directory / "inbox"
        for _ in range(2):
            self.assertFalse(
                await process_daily_once(CONFIG, publisher, state_dir=inbox, now=MORNING)
            )
        self.inspect.assert_awaited_once()
        self.telegram.call.assert_not_awaited()
        self.assertFalse(list(inbox.iterdir()))
        await publisher.request()
        self.assertEqual(self.telegram.call.await_args_list[0].args[0], "sendMessage")

    async def test_manual_request_joining_automatic_schedule_keeps_publication_on_holiday(self):
        started = asyncio.Event()
        finish = asyncio.Event()

        async def inspect(day):
            started.set()
            await finish.wait()
            return SCHEDULE

        publisher = self.make_publisher(inspect=AsyncMock(side_effect=inspect))
        task = asyncio.create_task(publisher.request(manual=False))
        await started.wait()
        publisher.is_holiday = lambda day: True
        finish.set()
        self.assertEqual(await publisher.request(), await task)
        self.inspect.assert_awaited_once()
        self.assertEqual(
            [c.args[0] for c in self.telegram.call.await_args_list],
            ["sendMessage", "pinChatMessage"],
        )

    async def test_python_loop_starts_at_nine_without_external_requests(self):
        moment = MORNING - timedelta(seconds=7)
        waits = []
        publisher = AsyncMock(is_holiday=lambda day: False)

        async def advance(seconds):
            nonlocal moment
            waits.append(seconds)
            if len(waits) == 3:
                raise asyncio.CancelledError
            moment += timedelta(seconds=seconds)

        with tempfile.TemporaryDirectory() as temp:
            with self.assertRaises(asyncio.CancelledError):
                await run_daily_scheduler(
                    CONFIG, publisher, state_dir=Path(temp), clock=lambda: moment, sleep=advance
                )
            self.assertEqual(waits, [7, 30, 30])
            publisher.request.assert_awaited_once()
            receipt = await asyncio.to_thread((Path(temp) / "2026-12-04.json").read_text)
            self.assertEqual(json.loads(receipt)["status"], "sent")

    async def test_python_loop_schedules_again_at_nine_on_the_next_day(self):
        moment = MORNING.replace(day=3)
        waits = []
        publisher = AsyncMock(is_holiday=lambda day: False)

        async def advance(seconds):
            nonlocal moment
            waits.append(seconds)
            if len(waits) == 1:
                moment = MORNING - timedelta(seconds=1)
            elif len(waits) == 2:
                moment += timedelta(seconds=seconds)
            else:
                raise asyncio.CancelledError

        with tempfile.TemporaryDirectory() as temp:
            with self.assertRaises(asyncio.CancelledError):
                await run_daily_scheduler(
                    CONFIG, publisher, state_dir=Path(temp), clock=lambda: moment, sleep=advance
                )
            self.assertEqual(waits, [30, 1, 30])
            self.assertEqual(publisher.request.await_count, 2)
            receipts = await asyncio.to_thread(
                lambda: sorted(path.name for path in Path(temp).iterdir())
            )
            self.assertEqual(receipts, ["2026-12-03.json", "2026-12-04.json"])

    async def test_startup_rejects_non_group_destination_before_handling_updates(self):
        from unittest.mock import patch

        from gerasibot.bot import run_bot

        telegram = AsyncMock()

        async def call(method, params=None):
            return {
                "getMe": {"username": "test_bot"},
                "getWebhookInfo": {"url": ""},
                "getChat": {"id": CONFIG.family_chat_id, "type": "private"},
            }[method]

        telegram.call.side_effect = call
        with (
            patch("gerasibot.bot.Telegram", return_value=telegram),
            patch("gerasibot.bot.FoxfordAPI") as api,
        ):
            with self.assertRaises(UserError) as error:
                await run_bot(replace(CONFIG, token="123:test"))
            self.assertEqual(error.exception.code, "FAMILY_CHAT")
            api.return_value.schedule.assert_not_called()
        self.assertNotIn("getUpdates", [call.args[0] for call in telegram.call.call_args_list])

    async def test_manual_reading_error_is_only_shown_to_its_initiator(self):
        publisher = self.make_publisher(
            inspect=AsyncMock(side_effect=UserError("TEST", "Не удалось подтвердить дату."))
        )
        handler = BotHandler(self.telegram, CONFIG, publisher)
        try:
            with self.assertLogs(level="WARNING"):
                await handler.handle(callback(456))
                await asyncio.gather(*list(handler.deliveries.values()))
            calls = self.telegram.call.call_args_list
            edits = [item.args[1] for item in calls if item.args[0] == "editMessageText"]
            self.assertEqual(len(edits), 1)
            self.assertEqual(edits[0]["chat_id"], 456)
            self.assertIn("Не удалось подтвердить дату", edits[0]["text"])
            for item in calls:
                if item.args[0] in ("sendMessage", "editMessageText"):
                    self.assertEqual(item.args[1]["chat_id"], 456)
        finally:
            await handler.aclose()

    async def test_scheduled_reading_error_is_only_sent_to_designated_user(self):
        publisher = self.make_publisher(
            inspect=AsyncMock(side_effect=UserError("TEST", "Нужен вход."))
        )
        with tempfile.TemporaryDirectory() as temp:
            with self.assertLogs(level="WARNING"):
                await process_daily_once(CONFIG, publisher, state_dir=Path(temp), now=MORNING)
            self.telegram.call.assert_awaited_once()
            method, params = self.telegram.call.call_args.args
            self.assertEqual(method, "sendMessage")
            self.assertEqual(params["chat_id"], 189815350)
            self.assertIn("Нужен вход", params["text"])
            receipt = await asyncio.to_thread((Path(temp) / "2026-12-04.json").read_text)
            self.assertEqual(json.loads(receipt)["status"], "failed")

    async def test_scheduled_family_delivery_failure_is_reported_in_private(self):
        telegram = AsyncMock()

        async def call(method, params):
            if params["chat_id"] == CONFIG.family_chat_id:
                self.assertIn("11:00 · Математика", params["text"])
                self.assertNotIn("Не удалось", params["text"])
                raise UserError("TELEGRAM_403", "Нет доступа к группе.")
            return {"message_id": 10}

        telegram.call.side_effect = call
        publisher = self.make_publisher(telegram=telegram)
        with tempfile.TemporaryDirectory() as temp:
            with self.assertLogs(level="WARNING"):
                await process_daily_once(CONFIG, publisher, state_dir=Path(temp), now=MORNING)
        private = [
            item.args[1]
            for item in telegram.call.call_args_list
            if item.args[1]["chat_id"] != CONFIG.family_chat_id
        ]
        self.assertEqual(len(private), 1)
        self.assertEqual(private[0]["chat_id"], 189815350)
        self.assertIn("Нет доступа к группе", private[0]["text"])

    async def test_failed_error_notification_never_falls_back_to_family(self):
        telegram = AsyncMock()
        telegram.call.side_effect = UserError("TELEGRAM_NETWORK", "Сеть недоступна.")
        publisher = self.make_publisher(telegram=telegram)
        with self.assertLogs(level="ERROR"):
            await publisher.report_error(189815350, UserError("TEST", "Нужен вход."))
        telegram.call.assert_awaited_once()
        self.assertEqual(telegram.call.call_args.args[1]["chat_id"], 189815350)

    async def test_scheduler_storage_failure_notifies_in_private_once_a_day(self):
        from unittest.mock import patch

        publisher = AsyncMock(is_holiday=lambda day: False)
        waits = []

        async def advance(seconds):
            waits.append(seconds)
            if len(waits) == 3:
                raise asyncio.CancelledError

        with (
            patch("gerasibot.schedule_delivery.claim_daily", side_effect=OSError("disk failure")),
            self.assertLogs(level="ERROR"),
        ):
            with self.assertRaises(asyncio.CancelledError):
                await run_daily_scheduler(CONFIG, publisher, clock=lambda: MORNING, sleep=advance)
        publisher.request.assert_not_awaited()
        publisher.report_error.assert_awaited_once()
        self.assertEqual(publisher.report_error.call_args.args[0], 189815350)
        self.assertEqual(publisher.report_error.call_args.args[1].code, "SCHEDULE_STATE")
