import asyncio
import json
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from zoneinfo import ZoneInfo

from test_schedule import CONFIG, SCHEDULE

from gerasibot.config import UserError
from gerasibot.lesson_reminders import (
    process_lesson_reminders_once,
    reminder_delay,
    run_lesson_reminder_scheduler,
)

DUE = datetime(2026, 12, 4, 10, 59, tzinfo=ZoneInfo(CONFIG.timezone))


class LessonReminderTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name)
        self.moment = DUE
        self.schedules = SimpleNamespace(
            is_holiday=lambda day: False,
            store=Mock(load=Mock(return_value=SCHEDULE)),
            get_schedule=AsyncMock(return_value=SCHEDULE),
            telegram=SimpleNamespace(call=AsyncMock(return_value={"message_id": 10})),
            report_error=AsyncMock(),
        )

    async def process(self):
        return await process_lesson_reminders_once(
            CONFIG, self.schedules, state_dir=self.directory, clock=lambda: self.moment
        )

    def receipt_statuses(self):
        return [json.loads(path.read_text())["status"] for path in self.directory.iterdir()]

    async def test_holiday_skips_preload_and_cached_lessons_until_cancelled(self):
        holidays = {DUE.date()}
        self.schedules.is_holiday = holidays.__contains__
        self.moment = DUE.replace(hour=7, minute=55)
        self.schedules.store.load.return_value = None
        await self.process()
        self.moment = DUE.astimezone(ZoneInfo("UTC"))
        self.schedules.store.load.return_value = SCHEDULE
        await self.process()
        self.schedules.store.load.assert_not_called()
        self.schedules.get_schedule.assert_not_awaited()
        self.schedules.telegram.call.assert_not_awaited()
        self.assertEqual(self.receipt_statuses(), [])
        holidays.clear()
        await self.process()
        self.assertEqual(self.receipt_statuses(), ["sent"])

    async def test_holiday_added_during_preload_suppresses_reminder(self):
        self.schedules.store.load.return_value = None

        async def fetch():
            self.schedules.is_holiday = lambda day: True
            return SCHEDULE

        self.schedules.get_schedule.side_effect = fetch
        await self.process()
        self.schedules.telegram.call.assert_not_awaited()
        self.assertEqual(self.receipt_statuses(), [])

    async def test_notifies_only_at_due_time_and_does_not_repeat_after_restart(self):
        self.moment = DUE - timedelta(seconds=1)
        await self.process()
        self.schedules.telegram.call.assert_not_awaited()
        self.moment = DUE
        await self.process()
        # A new scheduler invocation uses the persisted claim, not in-memory state.
        self.moment += timedelta(seconds=20)
        await self.process()
        self.schedules.telegram.call.assert_awaited_once_with(
            "sendMessage",
            {
                "chat_id": CONFIG.family_chat_id,
                "text": "🔔 Через минуту начнётся урок!\nИрэна\n11:00 · Математика",
            },
        )
        self.assertEqual(self.receipt_statuses(), ["sent"])
        receipt = next(self.directory.iterdir())
        self.assertEqual(receipt.stat().st_mode & 0o777, 0o600)
        self.schedules.get_schedule.assert_not_awaited()

    async def test_concurrent_checks_share_a_persistent_claim(self):
        await asyncio.gather(self.process(), self.process())
        self.schedules.telegram.call.assert_awaited_once()
        self.assertEqual(self.receipt_statuses(), ["sent"])

    async def test_late_start_within_last_minute_still_notifies(self):
        self.moment += timedelta(seconds=59)
        await self.process()
        self.schedules.telegram.call.assert_awaited_once()

    async def test_started_and_previous_day_lessons_never_catch_up(self):
        for moment in (DUE + timedelta(minutes=1), DUE + timedelta(hours=5), DUE.replace(day=7)):
            with self.subTest(moment=moment):
                self.moment = moment
                await self.process()
        self.schedules.telegram.call.assert_not_awaited()
        self.assertEqual(self.receipt_statuses(), [])

    async def test_cancelled_early_and_trainers_never_notify(self):
        for lesson in (
            {"subject": "Чтение", "start": "11:00", "cancelled": True},
            {"subject": "Физкультура", "start": "07:59", "cancelled": False},
            {"subject": "  ТРЕНАЖЁРЫ ", "start": "11:00", "cancelled": False},
        ):
            with self.subTest(lesson=lesson):
                self.schedules.store.load.return_value = {**SCHEDULE, "lessons": [lesson]}
                hour, minute = map(int, lesson["start"].split(":"))
                self.moment = DUE.replace(hour=hour, minute=minute) - timedelta(minutes=1)
                await self.process()
        self.schedules.telegram.call.assert_not_awaited()
        self.assertEqual(self.receipt_statuses(), [])

    async def test_distinct_api_lessons_at_same_time_each_have_their_own_reminder(self):
        lessons = [
            {**SCHEDULE["lessons"][0], "lesson_id": number, "topic": f"Тема {number}"}
            for number in (101, 102)
        ]
        self.schedules.store.load.return_value = {**SCHEDULE, "lessons": lessons}
        await self.process()
        await self.process()
        self.assertEqual(self.schedules.telegram.call.await_count, 2)
        messages = [call.args[1]["text"] for call in self.schedules.telegram.call.call_args_list]
        self.assertIn("Тема 101", messages[0])
        self.assertIn("Тема 102", messages[1])
        self.assertEqual(self.receipt_statuses(), ["sent", "sent"])

    async def test_preloads_at_0755_and_notifies_at_0759_without_daily_publication(self):
        self.moment = DUE.replace(hour=7, minute=55)
        schedule = {**SCHEDULE, "lessons": [{**SCHEDULE["lessons"][0], "start": "08:00"}]}
        self.schedules.store.load.return_value = None

        async def fetch():
            self.schedules.store.load.return_value = schedule
            return schedule

        self.schedules.get_schedule.side_effect = fetch
        await self.process()
        self.schedules.get_schedule.assert_awaited_once()
        self.schedules.telegram.call.assert_not_awaited()
        self.moment = self.moment.replace(minute=59).astimezone(ZoneInfo("UTC"))
        await self.process()
        self.schedules.telegram.call.assert_awaited_once()
        self.assertIn("08:00 · Математика", self.schedules.telegram.call.call_args.args[1]["text"])

    async def test_weekends_and_before_preload_do_not_read_schedule(self):
        for moment in (DUE.replace(hour=7, minute=54), DUE.replace(day=5), DUE.replace(day=6)):
            self.moment = moment
            await self.process()
        self.schedules.store.load.assert_not_called()
        self.schedules.get_schedule.assert_not_awaited()
        self.schedules.telegram.call.assert_not_awaited()

    async def test_rechecks_time_after_slow_schedule_fetch(self):
        self.schedules.store.load.return_value = None

        async def fetch():
            self.moment += timedelta(minutes=1)
            return SCHEDULE

        self.schedules.get_schedule.side_effect = fetch
        await self.process()
        self.schedules.telegram.call.assert_not_awaited()
        self.assertEqual(self.receipt_statuses(), [])

    async def test_uncertain_delivery_is_not_retried_and_error_stays_private(self):
        self.schedules.telegram.call.side_effect = UserError("TELEGRAM_NETWORK", "Ошибка сети.")
        with self.assertLogs("gerasibot.lesson_reminders", level="WARNING"):
            await self.process()
        await self.process()
        self.schedules.telegram.call.assert_awaited_once()
        self.schedules.report_error.assert_awaited_once()
        self.assertEqual(
            self.schedules.report_error.call_args.args[0], CONFIG.schedule_error_user_id
        )
        self.assertEqual(self.receipt_statuses(), ["failed"])

    async def test_cancellation_keeps_claim_to_prevent_duplicate(self):
        self.schedules.telegram.call.side_effect = asyncio.CancelledError
        with self.assertRaises(asyncio.CancelledError):
            await self.process()
        await self.process()
        self.schedules.telegram.call.assert_awaited_once()
        self.assertEqual(self.receipt_statuses(), ["working"])

    async def test_loop_wakes_at_exact_reminder_deadline(self):
        self.moment = DUE - timedelta(seconds=7)
        waits = []

        async def advance(seconds):
            waits.append(seconds)
            if len(waits) == 2:
                raise asyncio.CancelledError
            self.moment += timedelta(seconds=seconds)

        with self.assertRaises(asyncio.CancelledError):
            await run_lesson_reminder_scheduler(
                CONFIG,
                self.schedules,
                state_dir=self.directory,
                clock=lambda: self.moment,
                sleep=advance,
            )
        self.assertEqual(waits, [7, 30])
        self.schedules.telegram.call.assert_awaited_once()

    async def test_schedule_errors_retry_without_repeating_daily_error_notification(self):
        self.schedules.store.load.return_value = None
        self.schedules.get_schedule.side_effect = UserError("FOXFORD_FORBIDDEN", "Нет доступа.")
        waits = []

        async def advance(seconds):
            waits.append(seconds)
            if len(waits) == 2:
                raise asyncio.CancelledError

        with self.assertLogs("gerasibot.lesson_reminders", level="ERROR"):
            with self.assertRaises(asyncio.CancelledError):
                await run_lesson_reminder_scheduler(
                    CONFIG,
                    self.schedules,
                    state_dir=self.directory,
                    clock=lambda: self.moment,
                    sleep=advance,
                )
        self.assertEqual(self.schedules.get_schedule.await_count, 2)
        self.schedules.report_error.assert_awaited_once()
        self.schedules.telegram.call.assert_not_awaited()

    async def test_pause_skips_network_but_uses_manual_cache_and_resumes_preload(self):
        self.schedules.store.load.side_effect = [None, None, SCHEDULE, None]
        paused = Mock(side_effect=[True, True, False])
        steps = 0

        async def advance(seconds):
            nonlocal steps
            steps += 1
            if steps < 4:
                self.schedules.get_schedule.assert_not_awaited()
            else:
                raise asyncio.CancelledError

        with self.assertRaises(asyncio.CancelledError):
            await run_lesson_reminder_scheduler(
                CONFIG,
                self.schedules,
                state_dir=self.directory,
                clock=lambda: self.moment,
                sleep=advance,
                preload_paused=paused,
            )
        self.schedules.get_schedule.assert_awaited_once()
        self.schedules.telegram.call.assert_awaited_once()
        self.schedules.report_error.assert_not_awaited()


class ReminderClockTests(unittest.TestCase):
    def test_sleep_aligns_with_preload_and_lesson_in_local_timezone(self):
        before_preload = DUE.replace(hour=7, minute=54, second=53)
        self.assertEqual(reminder_delay(CONFIG, before_preload), 7)
        before_due = (DUE - timedelta(seconds=7)).astimezone(ZoneInfo("UTC"))
        self.assertEqual(reminder_delay(CONFIG, before_due, SCHEDULE), 7)
        self.assertEqual(reminder_delay(CONFIG, DUE, SCHEDULE), 30)
