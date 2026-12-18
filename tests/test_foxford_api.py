import asyncio
import copy
import json
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch
from zoneinfo import ZoneInfo

import httpx
from test_cookie_bridge import cookie, snapshot

from gerasibot.bot import notify_refresh_pause
from gerasibot.config import Config, UserError
from gerasibot.cookie_bridge import FoxfordCookieStore
from gerasibot.day_schedule import DayScheduleStore, classwork_due
from gerasibot.foxford_api import (
    FoxfordAPI,
    RefreshLimit,
    classwork_counts,
    homework_tasks,
    parse_calendar,
    webinar_lesson_url,
)
from gerasibot.lesson_reminders import reminder_lessons
from gerasibot.progress import format_progress, validate_progress
from gerasibot.progress_delivery import ProgressPublisher
from gerasibot.schedule import format_schedule
from gerasibot.schedule_delivery import SchedulePublisher

DAY = date(2026, 12, 7)
CONFIG = Config.from_env(
    {
        "ADMIN_USER_IDS": "123,456",
        "FAMILY_CHAT_ID": "-100123456",
        "CODEX_DESKTOP_THREAD_ID": "",  # An API bot does not need a Codex account or chat.
    }
)
FIXTURES = Path(__file__).parent / "fixtures/foxford"


def fixture(name):
    return json.loads((FIXTURES / f"{name}.json").read_text())


def colored_classwork():
    return {
        "classwork": {
            "tasks_count": 6,
            "solved_tasks_count": 2,
            "partially_tasks_count": 1,
            "failed_tasks_count": 2,
        }
    }


def webinar_page(back_url="/courses/18585/lessons/590656"):
    return (
        '<script type="application/json" class="js-react-on-rails-component" '
        'data-component-name="BaseApp">'
        + json.dumps({"backUrl": back_url, "webinarMode": "live"})
        + "</script>"
    )


class FoxfordPayloadTests(unittest.TestCase):
    def test_webinar_reads_only_explicit_component_json_and_rejects_foreign_or_ambiguous_links(
        self,
    ):
        self.assertEqual(
            webinar_lesson_url(webinar_page().encode()), "/courses/18585/lessons/590656"
        )
        for html in [
            webinar_page("https://evil.test/courses/1/lessons/2"),
            '<a href="/courses/1/lessons/2">Unrelated link</a>',
            '<script>window.backUrl="/courses/1/lessons/2";</script>',
            webinar_page() + webinar_page("/courses/1/lessons/2"),
            webinar_page().replace('data-component-name="BaseApp"', 'data-component-name="Other"'),
        ]:
            with self.subTest(html=html), self.assertRaises(UserError):
                webinar_lesson_url(html.encode())

    def test_calendar_har_excludes_trainers_and_uses_last_school_lesson_for_deadline(self):
        result = parse_calendar(fixture("calendar"), CONFIG, DAY)
        rows = result["lessons"]
        self.assertEqual(len(rows), 3)
        self.assertEqual([row["start"] for row in rows], ["10:00", "12:00", "13:00"])
        self.assertNotIn("Физическая культура", [row["subject"] for row in rows])
        self.assertNotIn("Тренажеры", [row["subject"] for row in rows])
        self.assertTrue(all("user_id=123" in row["detail_path"] for row in rows))
        self.assertEqual(classwork_due(CONFIG, result).strftime("%H:%M"), "14:00")
        self.assertNotIn("МСК", format_schedule(result, CONFIG))

    def test_calendar_excludes_hidden_extra_and_personal_events(self):
        raw = fixture("calendar")
        raw["settings"]["hidden_disciplines"].append(65)
        result = parse_calendar(raw, CONFIG, DAY)
        self.assertEqual(len(result["lessons"]), 2)
        self.assertNotIn("Окружающий мир", [row["subject"] for row in result["lessons"]])
        self.assertNotIn("Личное событие", format_schedule(result, CONFIG))
        self.assertNotIn("Клуб", format_schedule(result, CONFIG))

    def test_hidden_school_consultations_are_kept_with_reminders_and_daily_deadline(self):
        for day, subject, start, identifier, deadline in [
            (date(2026, 12, 9), "Консультации по русскому языку", "13:00", 590863, "14:00"),
            (date(2026, 12, 10), "Консультации по математике", "14:00", 590849, "15:00"),
        ]:
            with self.subTest(day=day):
                raw = fixture("calendar")
                self.assertIn(164, raw["settings"]["hidden_disciplines"])
                result = parse_calendar(raw, CONFIG, day)
                consultation = next(row for row in result["lessons"] if row["subject"] == subject)
                self.assertEqual(consultation["lesson_id"], identifier)
                self.assertIn(f"{start} · {subject}", format_schedule(result, CONFIG))
                reminders = list(reminder_lessons(CONFIG, result))
                reminder = next(row for row in reminders if row[0] == consultation)
                self.assertEqual((reminder[2] - reminder[1]).total_seconds(), 60)
                self.assertEqual(classwork_due(CONFIG, result).strftime("%H:%M"), deadline)
                self.assertNotIn("Клуб", format_schedule(result, CONFIG))

    def test_consultations_still_respect_time_cancellation_and_extra_program_filters(self):
        day = date(2026, 12, 9)
        raw = fixture("calendar")
        consultation = next(
            row for row in raw["items"] if row.get("url") == "/courses/18595/lessons/590863"
        )
        consultation["cancelled"] = True
        result = parse_calendar(raw, CONFIG, day)
        self.assertIn(
            "13:00 · Консультации по русскому языку — отменён", format_schedule(result, CONFIG)
        )
        self.assertFalse(
            any(row[0]["lesson_id"] == 590863 for row in reminder_lessons(CONFIG, result))
        )
        for changes in [
            {"starts_at": "2026-12-09T07:59:00+03:00"},
            {"starts_at": "2026-12-10T13:00:00+03:00"},
            {"type": "ExtraExternshipLesson"},
        ]:
            with self.subTest(changes=changes):
                changed = copy.deepcopy(raw)
                next(
                    row for row in changed["items"] if row.get("url") == consultation["url"]
                ).update(changes)
                result = parse_calendar(changed, CONFIG, day)
                self.assertNotIn(590863, [row["lesson_id"] for row in result["lessons"]])
        raw["settings"]["extra_disciplines"].append(164)
        self.assertNotIn(
            590863, [row["lesson_id"] for row in parse_calendar(raw, CONFIG, day)["lessons"]]
        )

    def test_dates_are_converted_before_filtering_and_unavailable_is_not_cancelled(self):
        raw = fixture("calendar")
        row = raw["items"][0]
        raw["items"] = [row]
        row["starts_at"] = "2026-12-06T22:30:00Z"
        row["webinar_status"] = "video_not_available"
        result = parse_calendar(raw, CONFIG, DAY)
        self.assertEqual(result["lessons"], [])
        row["starts_at"] = "2026-12-07T04:59:00Z"
        self.assertEqual(parse_calendar(raw, CONFIG, DAY)["lessons"], [])
        row["starts_at"] = "2026-12-07T05:00:00Z"
        result = parse_calendar(raw, CONFIG, DAY)
        self.assertEqual(result["lessons"][0]["start"], "08:00")
        self.assertFalse(result["lessons"][0]["cancelled"])
        row["cancelled"] = True
        self.assertTrue(parse_calendar(raw, CONFIG, DAY)["lessons"][0]["cancelled"])
        row["starts_at"] = "2026-12-07T01:30:00"
        with self.assertRaises(UserError):
            parse_calendar(raw, CONFIG, DAY)

    def test_unsafe_links_incomplete_filters_and_unknown_types_fail_closed(self):
        for change in [
            {"detail_info_url": "https://evil.test/api/lesson"},
            {
                "detail_info_url": "/api/user/calendar/items/course_lessons/1?user_id=123&token=secret"
            },
            {"url": "https://evil.test/courses/1/lessons/1"},
            {"type": "UnknownSchoolLesson"},
        ]:
            raw = fixture("calendar")
            raw["items"][1].update(change)
            with self.subTest(change=change), self.assertRaises(UserError):
                parse_calendar(raw, CONFIG, DAY)
        raw["settings"].pop("hidden_disciplines")
        with self.assertRaises(UserError):
            parse_calendar(raw, CONFIG, DAY)

    def test_classwork_counts_include_pending_and_empty_actual_har(self):
        self.assertEqual(
            classwork_counts(colored_classwork()),
            {
                "excellent": 2,
                "mistakes": 1,
                "incorrect": 2,
                "pending": 1,
            },
        )
        self.assertEqual(sum(classwork_counts(fixture("classwork_empty")).values()), 0)
        for change in [
            {"solved_tasks_count": -1},
            {"failed_tasks_count": True},
        ]:
            raw = colored_classwork()
            raw["classwork"].update(change)
            with self.subTest(change=change), self.assertRaises(UserError):
                classwork_counts(raw)
        with self.assertRaises(UserError):
            classwork_counts({})

    def test_homework_har_uses_required_flag_and_status_for_each_task(self):
        required, extra = homework_tasks(fixture("homework"))
        self.assertEqual(
            [row["status"] for row in required], ["incorrect", "incorrect", "mistakes"]
        )
        self.assertEqual([row["status"] for row in extra], ["excellent", "excellent"])
        raw = fixture("homework")
        for status in [None, "new", "pending", "unanswered", "not_started"]:
            raw[0]["status"] = status
            self.assertEqual(homework_tasks(raw)[0][0]["status"], "pending")

    def test_unknown_status_missing_status_and_duplicate_tasks_are_errors(self):
        for change in [{"status": "under_review"}, {"status": []}, {"task_required": None}]:
            raw = fixture("homework")
            raw[0].update(change)
            with self.subTest(change=change), self.assertRaises(UserError):
                homework_tasks(raw)
        raw = fixture("homework")
        raw[0].pop("status")
        with self.assertRaises(UserError):
            homework_tasks(raw)
        raw = fixture("homework")
        raw[-1]["number"] = raw[0]["number"]
        with self.assertRaises(UserError):
            homework_tasks(raw)


class FoxfordClientTests(unittest.IsolatedAsyncioTestCase):
    async def test_api_cache_without_consultations_is_refreshed_without_republishing(self):
        day = date(2026, 12, 9)
        old = parse_calendar(fixture("calendar"), CONFIG, day)
        old["lessons"] = [row for row in old["lessons"] if row["lesson_id"] != 590863]
        directory = Path(self.temp.name) / "schedules"
        directory.mkdir()
        path = directory / f"{day.isoformat()}.json"
        # The earlier cache format contains just the schedule, with no version.
        path.write_text(json.dumps(old))
        store = DayScheduleStore(CONFIG, directory)
        self.assertIsNone(store.load(day))
        telegram = AsyncMock()
        async with self.client(
            lambda request: httpx.Response(200, json=fixture("calendar"))
        ) as client:
            schedules = SchedulePublisher(
                telegram,
                CONFIG,
                self.api(client).schedule,
                asyncio.Lock(),
                clock=lambda: datetime(2026, 12, 9, 12, 59, tzinfo=ZoneInfo(CONFIG.timezone)),
                store=store,
                cache_source="api",
            )
            try:
                result = await schedules.get_schedule()
                self.assertIn(590863, [row["lesson_id"] for row in result["lessons"]])
                self.assertEqual(store.load(day), result)
                self.assertEqual(await schedules.get_schedule(), result)
                self.assertEqual(len(self.requests), 1)
                telegram.call.assert_not_awaited()
            finally:
                await schedules.aclose()

    async def test_live_group_link_is_resolved_and_homework_uses_actual_lesson_id(self):
        raw = fixture("calendar")
        raw["items"][1]["url"] = "/groups/1339404"

        def responder(request):
            if request.url.path == "/api/calendar":
                return httpx.Response(200, json=raw)
            if request.url.path == "/groups/1339404":
                return httpx.Response(
                    200, text=webinar_page(), headers={"Content-Type": "text/html"}
                )
            self.assertEqual(request.url.path, "/api/lessons/590656/tasks")
            return httpx.Response(200, json=fixture("homework"))

        async with self.client(responder) as client:
            api = self.api(client)
            schedule = await api.schedule(DAY)
            lesson = next(row for row in schedule["lessons"] if row["subject"] == "Окружающий мир")
            self.assertEqual(lesson["lesson_id"], 590656)
            self.assertIn("/course_lessons/1339404?", lesson["detail_path"])
            result = await api.progress(DAY, "homework", [lesson])
            self.assertEqual(len(result["lessons"]), 1)
        self.assertEqual(
            [request.url.path for request in self.requests],
            [
                "/api/calendar",
                "/groups/1339404",
                "/api/lessons/590656/tasks",
            ],
        )

    async def test_live_groups_of_hidden_or_other_day_lessons_are_not_requested(self):
        raw = fixture("calendar")
        raw["items"][1]["url"] = "/groups/1339404"
        raw["settings"]["hidden_disciplines"].append(65)
        async with self.client(lambda request: httpx.Response(200, json=raw)) as client:
            result = await self.api(client).schedule(DAY)
            self.assertNotIn("Окружающий мир", [row["subject"] for row in result["lessons"]])
        self.assertEqual(len(self.requests), 1)

    async def test_early_live_lesson_never_requests_its_webinar_page(self):
        raw = fixture("calendar")
        raw["items"][0]["url"] = "/groups/1343993"
        async with self.client(lambda request: httpx.Response(200, json=raw)) as client:
            result = await self.api(client).schedule(DAY)
        self.assertNotIn("07:00", [lesson["start"] for lesson in result["lessons"]])
        self.assertEqual(len(self.requests), 1)

    async def test_mismatched_group_and_detail_link_do_not_trigger_page_requests(self):
        raw = fixture("calendar")
        raw["items"][1]["url"] = "/groups/99999"
        async with self.client(lambda request: httpx.Response(200, json=raw)) as client:
            with self.assertRaises(UserError):
                await self.api(client).schedule(DAY)
        self.assertEqual(len(self.requests), 1)

    async def test_browser_era_cache_is_upgraded_before_api_report_without_republishing_schedule(
        self,
    ):
        current = parse_calendar(fixture("calendar"), CONFIG, DAY)
        old = copy.deepcopy(current)
        old["source"] = "computer_use"
        old["lessons"] = [
            {key: value for key, value in row.items() if key in {"subject", "start", "cancelled"}}
            for row in old["lessons"][:1]
        ]
        store = DayScheduleStore(CONFIG, Path(self.temp.name) / "schedules")
        store.save(old)
        self.assertEqual(classwork_due(CONFIG, store.load(DAY)).strftime("%H:%M"), "11:00")
        telegram = AsyncMock()
        async with self.client(
            lambda request: httpx.Response(200, json=fixture("calendar"))
        ) as client:
            schedules = SchedulePublisher(
                telegram,
                CONFIG,
                self.api(client).schedule,
                asyncio.Lock(),
                clock=lambda: datetime(2026, 12, 7, 13, tzinfo=ZoneInfo(CONFIG.timezone)),
                store=store,
                cache_source="api",
            )
            try:
                result = await schedules.get_schedule()
                self.assertEqual(result["source"], "api")
                self.assertEqual(len(result["lessons"]), 3)
                self.assertEqual(store.load(DAY)["source"], "api")
                telegram.call.assert_not_awaited()
                self.assertEqual(classwork_due(CONFIG, result).strftime("%H:%M"), "14:00")
                await schedules.get_schedule()
                self.assertEqual(len(self.requests), 1)
            finally:
                await schedules.aclose()

    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = FoxfordCookieStore(Path(self.temp.name) / "cookies")
        self.store.save(snapshot([cookie(), cookie("_csrf_token", "csrf-test")]))
        self.requests = []

    def client(self, responder):
        async def route(request):
            self.requests.append(request)
            self.assertEqual(request.url.host, "foxford.ru")
            self.assertEqual(request.method, "GET")
            self.assertIn("_fox_session=", request.headers["Cookie"])
            self.assertNotIn("Authorization", request.headers)
            return responder(request)

        return httpx.AsyncClient(transport=httpx.MockTransport(route))

    def api(self, client):
        return FoxfordAPI(CONFIG, client, store=self.store, cookie_wait=0)

    async def test_refresh_limit_shared_across_routes_one_alert_and_manual_access(self):
        clock = Mock(return_value=1000)
        telegram = AsyncMock()
        refresh = Mock(request=AsyncMock(return_value=True))
        blocked = True

        def responder(request):
            return httpx.Response(403) if blocked else httpx.Response(200, json=fixture("calendar"))

        async with self.client(responder) as client:
            api = FoxfordAPI(
                CONFIG,
                client,
                store=self.store,
                refresh=refresh,
                refresh_limit=RefreshLimit(
                    clock=clock, on_pause=lambda: notify_refresh_pause(telegram, CONFIG)
                ),
            )
            lesson = parse_calendar(fixture("calendar"), CONFIG, DAY)["lessons"][:1]
            for operation in (
                api.schedule(DAY),
                api.progress(DAY, "classwork", lesson),
                api.progress(DAY, "homework", lesson),
            ):
                with self.assertRaises(UserError) as error:
                    await operation
                self.assertEqual(error.exception.code, "FOXFORD_FORBIDDEN")
            self.assertFalse(api.refresh_limit.paused())
            telegram.call.assert_not_awaited()
            clock.return_value = 1100
            with self.assertLogs("gerasibot.foxford_api", level="WARNING"):
                errors = await asyncio.gather(
                    api.schedule(DAY), api.schedule(DAY), return_exceptions=True
                )
            self.assertTrue(all(e.code == "FOXFORD_REFRESH_PAUSED" for e in errors))
            self.assertTrue(api.refresh_limit.paused())
            self.assertEqual(refresh.request.await_count, 3)
            self.assertEqual(len(self.requests), 8)
            telegram.call.assert_awaited_once()
            method, alert = telegram.call.call_args.args
            self.assertEqual(method, "sendMessage")
            self.assertEqual(alert["chat_id"], CONFIG.schedule_error_user_id)
            self.assertIn("30 минут", alert["text"])
            blocked = False
            self.assertEqual((await api.schedule(DAY))["status"], "ok")
            blocked = True
            clock.return_value = 2899
            with self.assertRaises(UserError) as error:
                await api.schedule(DAY)
            self.assertEqual(error.exception.code, "FOXFORD_REFRESH_PAUSED")
            self.assertEqual(refresh.request.await_count, 3)
            telegram.call.assert_awaited_once()
            clock.return_value = 2900
            self.assertFalse(api.refresh_limit.paused())
            with self.assertRaises(UserError):
                await api.schedule(DAY)
            self.assertEqual(refresh.request.await_count, 4)

    async def test_rolling_window_counts_timeouts_and_expires_each_attempt_individually(self):
        clock = Mock()
        refresh = Mock(request=AsyncMock(return_value=False))
        notify = AsyncMock()
        async with self.client(lambda request: httpx.Response(403)) as client:
            api = FoxfordAPI(
                CONFIG,
                client,
                store=self.store,
                refresh=refresh,
                refresh_limit=RefreshLimit(clock=clock, on_pause=notify),
            )
            for moment in (0, 60, 120, 900):
                clock.return_value = moment
                with self.assertRaises(UserError) as error:
                    await api.schedule(DAY)
                self.assertEqual(error.exception.code, "FOXFORD_FORBIDDEN")
            self.assertEqual(refresh.request.await_count, 4)
            notify.assert_not_awaited()
            for moment in (901, 2701, 2702, 2703, 2704):
                clock.return_value = moment
                with self.assertRaises(UserError):
                    await api.schedule(DAY)
            self.assertEqual(refresh.request.await_count, 7)
            self.assertEqual(notify.await_count, 2)

    async def test_restart_preserves_attempts_and_pause_without_another_alert(self):
        state = Path(self.temp.name) / "refresh-limit.json"
        notify = AsyncMock()
        clock = Mock(return_value=1000)
        for _ in range(3):
            await RefreshLimit(state, clock=clock, on_pause=notify).reserve()
        with self.assertRaises(UserError):
            await RefreshLimit(state, clock=clock, on_pause=notify).reserve()
        restarted = RefreshLimit(state, clock=clock, on_pause=notify)
        self.assertTrue(restarted.paused())
        with self.assertRaises(UserError):
            await restarted.reserve()
        notify.assert_awaited_once()
        clock.return_value += 1800
        self.assertFalse(restarted.paused())
        await restarted.reserve()
        self.assertEqual(json.loads(state.read_text())["attempts"], [2800])

    async def test_403_retries_only_rejected_lesson_with_new_browser_cookies(self):
        lessons = parse_calendar(fixture("calendar"), CONFIG, DAY)["lessons"][:2]

        def responder(request):
            if len(self.requests) == 2:
                return httpx.Response(403, headers={"Set-Cookie": "_fox_session=blocked; Path=/"})
            return httpx.Response(200, json=colored_classwork())

        async def update():
            self.store.save(snapshot([cookie(value="new"), cookie("_csrf_token", "new-csrf")]))
            return True

        refresh = Mock(request=AsyncMock(side_effect=update))
        async with self.client(responder) as client:
            api = FoxfordAPI(CONFIG, client, store=self.store, refresh=refresh)
            result = await api.progress(DAY, "classwork", lessons)
        self.assertEqual(len(result["lessons"]), 2)
        refresh.request.assert_awaited_once()
        self.assertEqual(len(self.requests), 3)
        self.assertEqual(self.requests[1].url, self.requests[2].url)
        self.assertNotEqual(self.requests[0].url, self.requests[1].url)
        self.assertIn("_fox_session=new", self.requests[2].headers["Cookie"])
        self.assertNotIn("blocked", self.requests[2].headers["Cookie"])
        self.assertEqual(self.requests[2].headers["X-Csrf-Token"], "new-csrf")

    async def test_refresh_is_bounded_and_only_for_403(self):
        for status, refreshed, calls, code in [
            (403, True, 2, "FOXFORD_FORBIDDEN"),
            (403, False, 1, "FOXFORD_FORBIDDEN"),
            (401, True, 1, "FOXFORD_LOGIN"),
            (302, True, 1, "FOXFORD_LOGIN"),
            (500, True, 1, "FOXFORD_HTTP"),
        ]:
            self.requests.clear()
            refresh = Mock(request=AsyncMock(return_value=refreshed))
            async with self.client(
                lambda request, status=status: httpx.Response(
                    status, headers={"Set-Cookie": "_fox_session=blocked; Path=/"}
                )
            ) as client:
                api = FoxfordAPI(CONFIG, client, store=self.store, refresh=refresh)
                with (
                    self.subTest(status=status, refreshed=refreshed),
                    self.assertRaises(UserError) as error,
                ):
                    await api.schedule(DAY)
                self.assertEqual(error.exception.code, code)
            self.assertEqual(len(self.requests), calls)
            self.assertEqual(refresh.request.await_count, int(status == 403))
            self.assertNotIn("blocked", self.requests[-1].headers["Cookie"])

    async def test_schedule_requests_only_target_date_with_current_session(self):
        async with self.client(
            lambda request: httpx.Response(200, json=fixture("calendar"))
        ) as client:
            result = await self.api(client).schedule(DAY)
        request = self.requests[0]
        self.assertEqual(
            dict(request.url.params), {"date_from": DAY.isoformat(), "date_to": DAY.isoformat()}
        )
        self.assertEqual(request.headers["User-Agent"], "Yandex test agent")
        self.assertEqual(request.headers["X-Csrf-Token"], "csrf-test")
        self.assertNotIn("If-None-Match", request.headers)
        self.assertEqual(result["source"], "api")

    async def test_classwork_report_uses_counters_without_fetching_task_solutions(self):
        lessons = parse_calendar(fixture("calendar"), CONFIG, DAY)["lessons"][-2:]
        # Distinct real lessons can still share a subject and time; keep their IDs separate.
        for lesson in lessons:
            lesson.update(subject="Математика", start="11:00")
        async with self.client(
            lambda request: httpx.Response(200, json=colored_classwork())
        ) as client:
            value = await self.api(client).progress(DAY, "classwork", lessons)
        self.assertEqual(len(self.requests), 2)
        self.assertTrue(all("/api/user/calendar/items/" in str(req.url) for req in self.requests))
        text = format_progress(value, CONFIG)[0]
        self.assertIn("Ответы на 5 из 6", text)
        self.assertIn("🟢 Без ошибок: 2", text)
        self.assertIn("🟠 С ошибками: 1", text)
        self.assertIn("🔴 Неверно: 2", text)
        self.assertIn("⚪ Без ответа: 1", text)
        self.assertIn("Успеваемость: 42%", text)
        self.assertNotIn("№", text)
        for lesson in lessons:
            self.assertIn(lesson["topic"], text)
        broken = copy.deepcopy(value)
        broken["lessons"][0]["lesson_id"] = 99999
        with self.assertRaises(UserError):
            validate_progress(broken, value["request_id"], CONFIG, DAY, "classwork", lessons)

    async def test_classwork_report_keeps_foxford_counters_when_answers_exceed_total(self):
        lessons = parse_calendar(fixture("calendar"), CONFIG, DAY)["lessons"][-2:]
        for total, solved, partial, failed in [(0, 2, 1, 0), (4, 2, 1, 2)]:
            with self.subTest(total=total):
                raw = {
                    "classwork": {
                        "tasks_count": total,
                        "solved_tasks_count": solved,
                        "partially_tasks_count": partial,
                        "failed_tasks_count": failed,
                    }
                }

                def responder(request, raw=raw):
                    data = (
                        raw
                        if request.url.path == lessons[0]["detail_path"].split("?")[0]
                        else colored_classwork()
                    )
                    return httpx.Response(200, json=data)

                async with self.client(responder) as client:
                    value = await self.api(client).progress(DAY, "classwork", lessons)
                row = value["lessons"][0]
                self.assertEqual(row["total"], total)
                self.assertEqual(row["completed"], solved + partial + failed)
                self.assertEqual(
                    row["counts"],
                    {"excellent": solved, "mistakes": partial, "incorrect": failed, "pending": 0},
                )
                text = format_progress(value, CONFIG)[0]
                heading, first, second = text.split("\n\n")
                self.assertIn(f"Ответы на {solved + partial + failed} из {total}", first)
                self.assertIn("🟢 Без ошибок: 2", first)
                self.assertIn("🟠 С ошибками: 1", first)
                if failed:
                    self.assertIn(f"🔴 Неверно: {failed}", first)
                self.assertNotIn("Заданий на уроке нет", first)
                self.assertNotIn("Без ответа", first)
                self.assertNotIn("Успеваемость", first)
                self.assertNotIn("Успеваемость", heading)
                self.assertIn(lessons[1]["subject"], second)
                self.assertIn("Ответы на 5 из 6", second)
                self.assertIn("Успеваемость: 42%", second)

    async def test_api_classwork_validation_still_rejects_invalid_counters(self):
        lessons = parse_calendar(fixture("calendar"), CONFIG, DAY)["lessons"][:1]
        async with self.client(
            lambda request: httpx.Response(200, json=colored_classwork())
        ) as client:
            value = await self.api(client).progress(DAY, "classwork", lessons)
        for changes in [
            {"total": -1},
            {"total": True},
            {"total": 501},
            {"completed": 4},
            {"counts": {"excellent": 2, "mistakes": 1, "incorrect": 2, "pending": 2}},
        ]:
            broken = copy.deepcopy(value)
            broken["lessons"][0].update(changes)
            with self.subTest(changes=changes), self.assertRaises(UserError):
                validate_progress(broken, value["request_id"], CONFIG, DAY, "classwork", lessons)

    async def test_homework_report_keeps_our_score_formula_and_sections(self):
        lesson = parse_calendar(fixture("calendar"), CONFIG, DAY)["lessons"][1]
        async with self.client(
            lambda request: httpx.Response(200, json=fixture("homework"))
        ) as client:
            value = await self.api(client).progress(DAY, "homework", [lesson])
        self.assertEqual(self.requests[0].url.path, f"/api/lessons/{lesson['lesson_id']}/tasks")
        text = format_progress(value, CONFIG)[0]
        self.assertIn("Успеваемость: 50%", text)
        self.assertIn("Обязательные: ответы на 3 из 3 · 17%", text)
        self.assertIn("Дополнительные: ответы на 2 из 2 · 100%", text)

    async def test_empty_classwork_and_homework_are_successful_verified_results(self):
        lessons = parse_calendar(fixture("calendar"), CONFIG, DAY)["lessons"][:1]
        for kind, raw in [("classwork", fixture("classwork_empty")), ("homework", [])]:
            async with self.client(
                lambda request, raw=raw: httpx.Response(200, json=raw)
            ) as client:
                result = await self.api(client).progress(DAY, kind, lessons)
            self.assertNotIn("Успеваемость", format_progress(result, CONFIG)[0])

    async def test_started_homework_is_included_as_unanswered(self):
        lessons = parse_calendar(fixture("calendar"), CONFIG, DAY)["lessons"][1:2]
        task = {**fixture("homework")[0], "status": "started"}
        async with self.client(lambda request: httpx.Response(200, json=[task])) as client:
            value = await self.api(client).progress(DAY, "homework", lessons)
        text = format_progress(value, CONFIG)[0]
        self.assertIn("Обязательные: ответы на 0 из 1 · 0%", text)
        self.assertIn("⚪ Без ответа: 1", text)

    async def test_unavailable_homework_is_not_a_wrong_answer_and_does_not_lower_score(self):
        lessons = parse_calendar(fixture("calendar"), CONFIG, DAY)["lessons"][1:2]
        tasks = fixture("homework")
        for task in tasks:
            task["status"] = "unavailable"
        async with self.client(lambda request: httpx.Response(200, json=tasks)) as client:
            result = await self.api(client).progress(DAY, "homework", lessons)
        text = format_progress(result, CONFIG)[0]
        self.assertIn("🔒 Пока недоступно: 3", text)
        self.assertIn("🔒 Пока недоступно: 2", text)
        self.assertNotIn("Успеваемость", text)
        self.assertNotIn("Без ответа", text)
        self.assertNotIn("None%", text)
        tasks[0]["status"] = "solved"
        async with self.client(lambda request: httpx.Response(200, json=tasks)) as client:
            result = await self.api(client).progress(DAY, "homework", lessons)
        self.assertIn("Успеваемость: 100%", format_progress(result, CONFIG)[0])

    async def test_actual_homework_changes_from_locked_to_five_unstarted_required_tasks(self):
        lessons = parse_calendar(fixture("calendar"), CONFIG, DAY)["lessons"][1:2]
        available = fixture("homework_not_started")
        locked = [{**task, "status": "unavailable"} for task in available]
        responses = iter([locked, available])
        async with self.client(lambda request: httpx.Response(200, json=next(responses))) as client:
            api = self.api(client)
            before = format_progress(await api.progress(DAY, "homework", lessons), CONFIG)[0]
            after = format_progress(await api.progress(DAY, "homework", lessons), CONFIG)[0]
        self.assertIn("🔒 Пока недоступно: 5", before)
        self.assertNotIn("Успеваемость", before)
        self.assertIn("Обязательные: ответы на 0 из 5 · 0%", after)
        self.assertIn("⚪ Без ответа: 5", after)
        self.assertIn("Дополнительные: заданий нет", after)
        self.assertNotIn("🔒", after)

    async def test_response_cookie_rotation_is_retained_until_browser_session_changes(self):
        def responder(request):
            return httpx.Response(
                200,
                json=fixture("calendar"),
                headers={
                    "Set-Cookie": "_fox_session=api-rotated; Path=/; Secure; HttpOnly",
                },
            )

        async with self.client(responder) as client:
            api = self.api(client)
            await api.schedule(DAY)
            await api.schedule(DAY)
            self.assertIn("_fox_session=api-rotated", self.requests[-1].headers["Cookie"])
            self.store.save(
                snapshot([cookie(value="browser-new"), cookie("_csrf_token", "csrf-new")])
            )
            await api.schedule(DAY)
            self.assertIn("_fox_session=browser-new", self.requests[-1].headers["Cookie"])
            self.assertNotIn("api-rotated", self.requests[-1].headers["Cookie"])
            self.assertEqual(self.requests[-1].headers["X-Csrf-Token"], "csrf-new")

    async def test_logout_clears_the_api_cookie_jar_and_never_uses_old_session(self):
        async with self.client(
            lambda request: httpx.Response(200, json=fixture("calendar"))
        ) as client:
            api = self.api(client)
            await api.schedule(DAY)
            self.store.save({"version": 1, "user_agent": "Yandex", "cookies": []})
            with self.assertRaises(UserError) as error:
                await api.schedule(DAY)
            self.assertEqual(error.exception.code, "COOKIE_LOGIN")
        self.assertEqual(len(self.requests), 1)

    async def test_missing_or_stale_cookies_never_make_an_api_request(self):
        self.store.path.unlink()
        async with self.client(lambda request: self.fail("No request expected")) as client:
            with self.assertRaises(UserError) as error:
                await self.api(client).schedule(DAY)
            self.assertEqual(error.exception.code, "COOKIE_UNAVAILABLE")

    async def test_initial_request_can_wait_for_first_extension_snapshot(self):
        original = self.store.load()
        mocked = Mock(load=Mock(side_effect=[UserError("COOKIE_UNAVAILABLE", "Waiting"), original]))
        async with self.client(
            lambda request: httpx.Response(200, json=fixture("calendar"))
        ) as client:
            api = FoxfordAPI(CONFIG, client, store=mocked, cookie_wait=1)
            with patch("gerasibot.foxford_api.asyncio.sleep", new_callable=AsyncMock) as sleep:
                await api.schedule(DAY)
            sleep.assert_awaited_once()

    async def test_foreign_urls_and_unexpected_api_endpoints_are_never_requested(self):
        async with self.client(lambda request: self.fail("No request expected")) as client:
            for path in [
                "https://evil.test/api/calendar",
                "/api/user/delete",
                "/api/lessons/1/tasks/1",
            ]:
                with self.subTest(path=path), self.assertRaises(UserError):
                    await self.api(client).get_json(path)

    async def test_redirect_is_not_followed_even_if_injected_client_allows_redirects(self):
        async with self.client(
            lambda request: httpx.Response(302, headers={"Location": "https://evil.test/?secret=1"})
        ) as client:
            client.follow_redirects = True
            with self.assertRaises(UserError) as error:
                await self.api(client).schedule(DAY)
            self.assertEqual(error.exception.code, "FOXFORD_LOGIN")
            self.assertNotIn("secret", str(error.exception))
        self.assertEqual(len(self.requests), 1)

    async def test_html_bad_json_http_errors_and_network_errors_do_not_leak_data(self):
        for response, code in [
            (httpx.Response(401, text="private-response"), "FOXFORD_LOGIN"),
            (httpx.Response(403, text="private-response"), "FOXFORD_FORBIDDEN"),
            (httpx.Response(500, text="private-response"), "FOXFORD_HTTP"),
            (httpx.Response(200, text="<html>private-response</html>"), "FOXFORD_DATA"),
            (
                httpx.Response(
                    200,
                    content=b"invalid-json-private-response",
                    headers={"Content-Type": "application/json"},
                ),
                "FOXFORD_DATA",
            ),
        ]:
            async with self.client(lambda request, response=response: response) as client:
                with self.subTest(code=code), self.assertRaises(UserError) as error:
                    await self.api(client).schedule(DAY)
                self.assertEqual(error.exception.code, code)
                self.assertNotIn("private-response", str(error.exception))

        def fail(request):
            raise httpx.ConnectError("private-session private-response", request=request)

        async with self.client(fail) as client:
            with self.assertRaises(UserError) as error:
                await self.api(client).schedule(DAY)
            self.assertEqual(error.exception.code, "FOXFORD_NETWORK")
            self.assertNotIn("private-session", str(error.exception))

    async def test_manual_report_uses_api_ids_and_only_finished_lessons_and_publishes_to_family(
        self,
    ):
        moment = datetime(2026, 12, 7, 13, tzinfo=ZoneInfo(CONFIG.timezone))
        telegram = AsyncMock()

        def responder(request):
            return httpx.Response(
                200,
                json=fixture("calendar")
                if request.url.path == "/api/calendar"
                else colored_classwork(),
            )

        async with self.client(responder) as client:
            api = self.api(client)
            lock = asyncio.Lock()
            schedules = SchedulePublisher(
                telegram,
                CONFIG,
                api.schedule,
                lock,
                clock=lambda: moment,
                store=DayScheduleStore(CONFIG, Path(self.temp.name) / "schedules"),
            )
            progress = ProgressPublisher(
                telegram,
                CONFIG,
                schedules,
                lock,
                inspect=lambda _config, day, kind, lessons: api.progress(day, kind, lessons),
            )
            try:
                await progress.request("classwork")
                telegram.call.assert_awaited_once()
                _, params = telegram.call.call_args.args
                self.assertEqual(params["chat_id"], CONFIG.family_chat_id)
                self.assertEqual(params["text"].count("📘"), 2)
                self.assertNotIn("Физическая культура", params["text"])
                self.assertNotIn("Тренажеры", params["text"])
                self.assertNotIn("Русский язык", params["text"])
                self.assertEqual(len(self.requests), 3)
            finally:
                await progress.aclose()
                await schedules.aclose()

    async def test_failure_after_one_lesson_never_publishes_partial_report(self):
        moment = datetime(2026, 12, 7, 13, tzinfo=ZoneInfo(CONFIG.timezone))
        telegram = AsyncMock()

        def responder(request):
            if request.url.path == "/api/calendar":
                return httpx.Response(200, json=fixture("calendar"))
            if len(self.requests) == 3:
                return httpx.Response(403)
            return httpx.Response(200, json=colored_classwork())

        async with self.client(responder) as client:
            api = self.api(client)
            lock = asyncio.Lock()
            schedules = SchedulePublisher(
                telegram,
                CONFIG,
                api.schedule,
                lock,
                clock=lambda: moment,
                store=DayScheduleStore(CONFIG, Path(self.temp.name) / "schedules"),
            )
            progress = ProgressPublisher(
                telegram,
                CONFIG,
                schedules,
                lock,
                inspect=lambda _config, day, kind, lessons: api.progress(day, kind, lessons),
            )
            try:
                with self.assertRaises(UserError):
                    await progress.request("classwork")
                telegram.call.assert_not_awaited()
            finally:
                await progress.aclose()
                await schedules.aclose()
