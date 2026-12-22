import asyncio
import copy
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from zoneinfo import ZoneInfo

from test_progress import progress_value
from test_schedule import CONFIG, SCHEDULE
from test_schedule_delivery import callback

from gerasibot.bot import BotHandler
from gerasibot.chores import Chores
from gerasibot.config import UserError
from gerasibot.holidays import parse_holiday
from gerasibot.progress_delivery import ProgressPublisher
from gerasibot.schedule_delivery import SchedulePublisher, process_progress_once

NOON = datetime(2026, 12, 4, 12, tzinfo=ZoneInfo(CONFIG.timezone))


class ProgressDeliveryTests(unittest.IsolatedAsyncioTestCase):
    def make_progress(self, *, moment=NOON, schedule=SCHEDULE, inspect=None):
        self.telegram = AsyncMock()
        self.telegram.call.return_value = {"message_id": 10}
        self.clock = lambda: moment
        self.schedules = SimpleNamespace(
            is_holiday=lambda day: False,
            get_schedule=AsyncMock(return_value=schedule),
            clock=self.clock,
            store=Mock(load=Mock(return_value=schedule)),
            report_error=AsyncMock(),
            aclose=AsyncMock(),
        )
        self.inspect = inspect if inspect is not None else AsyncMock(return_value=progress_value())
        self.progress = ProgressPublisher(
            self.telegram,
            replace(CONFIG, cooldown=0),
            self.schedules,
            asyncio.Lock(),
            inspect=self.inspect,
            clock=self.clock,
        )
        return self.progress

    async def asyncTearDown(self):
        if hasattr(self, "progress"):
            await self.progress.aclose()

    async def test_manual_report_does_not_inspect_lessons_before_45_minutes(self):
        service = self.make_progress(moment=NOON.replace(hour=11, minute=44))
        with self.assertRaises(UserError) as error:
            await service.request("classwork")
        self.assertEqual(error.exception.code, "NO_FINISHED_LESSONS")
        self.inspect.assert_not_awaited()
        self.telegram.call.assert_not_awaited()

    async def test_manual_and_automatic_homework_use_their_own_cutoffs(self):
        schedule = {
            **SCHEDULE,
            "lessons": SCHEDULE["lessons"]
            + [{"subject": "Русский язык", "start": "17:15", "cancelled": False}],
        }
        service = self.make_progress(moment=NOON.replace(hour=17, minute=30), schedule=schedule)

        async def inspect(_config, _day, kind, targets):
            rows = []
            for target in targets:
                row = copy.deepcopy(progress_value(kind)["lessons"][0])
                row.update(subject=target["subject"], start=target["start"])
                rows.append(row)
            return progress_value(kind, rows)

        self.inspect.side_effect = inspect
        await service.request("homework", manual=True)
        self.assertEqual(len(self.inspect.call_args.args[3]), 1)
        await service.request("homework", manual=False)
        self.assertEqual(len(self.inspect.call_args.args[3]), 2)

    async def test_weekend_manual_report_never_reads_schedule_or_browser(self):
        service = self.make_progress(moment=NOON.replace(day=5))
        with self.assertRaises(UserError) as error:
            await service.request("homework")
        self.assertEqual(error.exception.code, "NON_WORKDAY")
        self.schedules.get_schedule.assert_not_awaited()
        self.inspect.assert_not_awaited()

    async def test_no_lessons_automatic_report_is_silently_skipped(self):
        service = self.make_progress(schedule={**SCHEDULE, "lessons": []})
        self.assertEqual(await service.request("classwork", manual=False), {"skipped": True})
        self.inspect.assert_not_awaited()
        self.telegram.call.assert_not_awaited()

    async def test_two_admin_requests_share_one_visual_check_and_family_publication(self):
        entered, finish = asyncio.Event(), asyncio.Event()

        async def inspect(*_args):
            entered.set()
            await finish.wait()
            return progress_value()

        service = self.make_progress(inspect=AsyncMock(side_effect=inspect))
        requests = [asyncio.create_task(service.request("classwork")) for _ in range(2)]
        await entered.wait()
        finish.set()
        await asyncio.gather(*requests)
        self.inspect.assert_awaited_once()
        self.telegram.call.assert_awaited_once()
        self.assertEqual(self.telegram.call.call_args.args[1]["chat_id"], CONFIG.family_chat_id)

    async def test_report_buttons_use_the_requested_kind_and_errors_stay_private(self):
        service = self.make_progress(
            inspect=AsyncMock(side_effect=UserError("TEST", "Цвета неразличимы."))
        )
        handler = BotHandler(self.telegram, CONFIG, self.schedules, service)
        try:
            with self.assertLogs(level="WARNING"):
                await handler.handle(callback(123, action="foxford_homework"))
                await asyncio.gather(*list(handler.deliveries.values()))
            self.assertEqual(self.inspect.call_args.args[2], "homework")
            edits = [
                item.args[1]
                for item in self.telegram.call.call_args_list
                if item.args[0] == "editMessageText"
            ]
            self.assertIn("Цвета неразличимы", edits[0]["text"])
            self.assertEqual(edits[0]["chat_id"], 123)
            self.assertFalse(
                any(
                    item.args[1].get("chat_id") == CONFIG.family_chat_id
                    for item in self.telegram.call.call_args_list
                )
            )
        finally:
            await handler.aclose()

    async def test_automatic_reports_fire_at_last_start_plus_60_and_at_1730_only_once(self):
        service = self.make_progress()
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            await process_progress_once(
                CONFIG,
                self.schedules,
                service,
                state_dir=directory,
                now=NOON.replace(hour=11, minute=59, second=59),
            )
            self.inspect.assert_not_awaited()
            await process_progress_once(
                CONFIG,
                self.schedules,
                service,
                state_dir=directory,
                now=NOON,
            )
            self.assertEqual(self.inspect.await_count, 1)
            await process_progress_once(
                CONFIG, self.schedules, service, state_dir=directory, now=NOON.replace(minute=1)
            )
            self.assertEqual(self.inspect.await_count, 1)
            self.inspect.return_value = progress_value("homework")
            await process_progress_once(
                CONFIG,
                self.schedules,
                service,
                state_dir=directory,
                now=NOON.replace(hour=17, minute=29),
            )
            self.assertEqual(self.inspect.await_count, 1)
            await process_progress_once(
                CONFIG,
                self.schedules,
                service,
                state_dir=directory,
                now=NOON.replace(hour=17, minute=30),
            )
            self.assertEqual(self.inspect.await_count, 2)
            await process_progress_once(
                CONFIG, self.schedules, service, state_dir=directory, now=NOON.replace(hour=18)
            )
            self.assertEqual(self.inspect.await_count, 2)
            self.assertEqual(self.telegram.call.await_count, 2)

    async def test_scheduled_report_failure_is_sent_only_to_designated_admin(self):
        service = self.make_progress(
            inspect=AsyncMock(side_effect=UserError("TEST", "Нужен вход."))
        )
        with tempfile.TemporaryDirectory() as temp:
            await process_progress_once(
                CONFIG, self.schedules, service, state_dir=Path(temp), now=NOON
            )
            self.telegram.call.assert_not_awaited()
            self.schedules.report_error.assert_awaited_once()
            self.assertEqual(self.schedules.report_error.call_args.args[0], 189815350)

    async def test_scheduled_homework_with_all_answers_marks_interactives_once(self):
        moment = NOON.replace(hour=17, minute=30)
        service = self.make_progress(moment=moment)
        message_ids = iter(range(10, 100))
        self.telegram.call.side_effect = lambda method, params: (
            {"message_id": next(message_ids)} if method == "sendMessage" else True
        )
        value = progress_value("homework")
        for task in value["lessons"][0]["extra"]:
            task["status"] = "incorrect"
        self.inspect.return_value = value
        self.schedules.store.load.return_value = None
        day = moment.date().isoformat()
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            chores = Chores(
                self.telegram,
                replace(CONFIG, chores_child_id=321),
                bot_id=101,
                directory=root / "chores",
                clock=self.clock,
            )
            try:
                service.on_homework_complete = chores.mark_interactives
                await chores.tick()
                card = chores.state.publication("task", f"{day}:interactive")
                await service.request("homework")
                self.assertEqual(chores.state.marks(day), set())
                await process_progress_once(
                    CONFIG, self.schedules, service, state_dir=root / "reports", now=moment
                )
                self.assertEqual(chores.state.marks(day), {"interactive"})
                revision = chores.state.day(day)["revision"]
                await chores.tick()
                method, params = self.telegram.call.call_args.args
                self.assertEqual(method, "editMessageText")
                self.assertEqual(params["message_id"], card["message_id"])
                self.assertIn("✅ Сделать интерактивы", params["text"])
                await service.request("homework", manual=False)
                self.assertEqual(chores.state.day(day)["revision"], revision)
            finally:
                chores.close()

    async def test_incomplete_empty_or_unsent_homework_cannot_mark_interactives(self):
        service = self.make_progress(moment=NOON.replace(hour=17, minute=30))
        service.on_homework_complete = Mock()
        for status in ("pending", "unavailable"):
            with self.subTest(status=status):
                value = progress_value("homework")
                for task in value["lessons"][0]["extra"]:
                    task["status"] = status
                self.inspect.return_value = value
                await service.request("homework", manual=False)
                service.on_homework_complete.assert_not_called()
        value["lessons"][0].update(required=[], extra=[])
        await service.request("homework", manual=False)
        service.on_homework_complete.assert_not_called()

        value = progress_value("homework")
        value["lessons"][0]["extra"] = []
        self.inspect.return_value = value
        self.telegram.call.side_effect = UserError("TELEGRAM_NETWORK", "Сеть недоступна.")
        with self.assertRaises(UserError):
            await service.request("homework", manual=False)
        service.on_homework_complete.assert_not_called()

    async def test_schedule_is_cached_before_family_delivery_and_reused_for_reports(self):
        store = Mock(load=Mock(return_value=None))
        telegram = AsyncMock()
        telegram.call.side_effect = UserError("TELEGRAM_NETWORK", "Сеть недоступна.")
        inspect = AsyncMock(return_value=SCHEDULE)
        schedules = SchedulePublisher(
            telegram,
            replace(CONFIG, cooldown=0),
            inspect,
            asyncio.Lock(),
            store=store,
            clock=lambda: NOON,
        )
        try:
            with self.assertRaises(UserError):
                await schedules.request()
            store.save.assert_called_once_with(SCHEDULE)
            store.load.return_value = SCHEDULE
            self.assertEqual(await schedules.get_schedule(), SCHEDULE)
            inspect.assert_awaited_once()
        finally:
            await schedules.aclose()

    async def test_future_last_lesson_defers_automatic_classwork(self):
        schedule = {
            **SCHEDULE,
            "lessons": SCHEDULE["lessons"]
            + [{"subject": "Русский язык", "start": "13:00", "cancelled": False}],
        }
        service = self.make_progress(schedule=schedule)
        self.assertEqual(await service.request("classwork", manual=False), {"deferred": True})
        self.inspect.assert_not_awaited()
        self.telegram.call.assert_not_awaited()

    async def test_holiday_blocks_both_automatic_reports_but_allows_manual_requests(self):
        moment = NOON.replace(hour=18)
        service = self.make_progress(moment=moment)
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        chores = Chores(
            self.telegram,
            replace(CONFIG, chores_child_id=321),
            bot_id=101,
            directory=root / "chores",
            clock=self.clock,
        )
        self.addCleanup(chores.close)
        chores.state.change_holidays(
            moment.date().isoformat(), [parse_holiday("1–4 декабря", moment.date())]
        )
        self.schedules.is_holiday = chores.is_holiday
        await process_progress_once(
            CONFIG, self.schedules, service, state_dir=root / "reports", now=moment
        )
        self.assertFalse(await asyncio.to_thread((root / "reports").exists))
        self.schedules.store.load.assert_not_called()
        self.schedules.get_schedule.assert_not_awaited()
        self.telegram.call.assert_not_awaited()
        for kind in ("classwork", "homework"):
            self.inspect.return_value = progress_value(kind)
            await service.request(kind)
        self.assertEqual(self.telegram.call.await_count, 2)

    async def test_holiday_during_classwork_suppresses_both_reports_until_cancelled(self):
        moment = NOON.replace(hour=18)
        service = self.make_progress(moment=moment)
        holidays = set()
        self.schedules.is_holiday = holidays.__contains__

        async def inspect(config, day, kind, targets):
            holidays.add(day)
            return progress_value(kind)

        self.inspect.side_effect = inspect
        with tempfile.TemporaryDirectory() as temp:
            await process_progress_once(
                CONFIG, self.schedules, service, state_dir=Path(temp), now=moment
            )
            self.inspect.assert_awaited_once()
            self.telegram.call.assert_not_awaited()
            self.assertFalse(await asyncio.to_thread(lambda: list(Path(temp).iterdir())))
            holidays.clear()
            self.inspect.side_effect = lambda config, day, kind, targets: progress_value(kind)
            await process_progress_once(
                CONFIG, self.schedules, service, state_dir=Path(temp), now=moment
            )
            self.assertEqual(self.telegram.call.await_count, 2)

    async def test_weekend_scheduler_does_not_read_timetable_or_reports(self):
        service = self.make_progress(moment=NOON.replace(day=5))
        with tempfile.TemporaryDirectory() as temp:
            await process_progress_once(
                CONFIG,
                self.schedules,
                service,
                state_dir=Path(temp),
                now=NOON.replace(day=5, hour=18),
            )
        self.schedules.store.load.assert_not_called()
        self.inspect.assert_not_awaited()

    async def test_refresh_that_adds_a_later_lesson_releases_report_claim_for_new_deadline(self):
        service = self.make_progress()
        self.schedules.store.load.return_value = SCHEDULE
        self.schedules.get_schedule.return_value = {
            **SCHEDULE,
            "lessons": SCHEDULE["lessons"]
            + [{"subject": "Русский язык", "start": "13:00", "cancelled": False}],
        }
        with tempfile.TemporaryDirectory() as temp:
            await process_progress_once(
                CONFIG, self.schedules, service, state_dir=Path(temp), now=NOON
            )
            files = await asyncio.to_thread(lambda: list(Path(temp).iterdir()))
            self.assertEqual(files, [])
        self.inspect.assert_not_awaited()
