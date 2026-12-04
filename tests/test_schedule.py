import asyncio
import copy
import json
import re
import tempfile
import unittest
from dataclasses import replace
from datetime import date
from pathlib import Path

from gerasibot.config import Config, UserError
from gerasibot.schedule import (
    build_schedule_prompt,
    format_schedule,
    inspect_desktop_schedule,
    validate_schedule,
)

DAY = date(2026, 12, 4)
CONFIG = Config.from_env(
    {
        "ADMIN_USER_IDS": "123,456",
        "FAMILY_CHAT_ID": "-100123456",
        "CODEX_DESKTOP_THREAD_ID": "11111111-2222-4333-8444-555555555555",
    }
)
SCHEDULE = {
    "request_id": "job",
    "status": "ok",
    "date": DAY.isoformat(),
    "timezone": "Europe/Moscow",
    "authorized": True,
    "date_verified": True,
    "school_only": True,
    "date_label": "Пт · 4 декабря",
    "filter_label": "Школьная программа",
    "lessons": [{"subject": "Математика", "start": "11:00", "cancelled": False}],
    "message": "",
    "source": "computer_use",
}


class ScheduleTests(unittest.TestCase):
    def test_orders_lesson_start_times_and_marks_cancelled_without_timezone_footer(self):
        value = copy.deepcopy(SCHEDULE)
        value["lessons"].append({"subject": "Русский язык", "start": "09:00", "cancelled": True})
        checked = validate_schedule(value, "job", CONFIG, DAY)
        text = format_schedule(checked, CONFIG)
        self.assertIn("04.12.2026, пятница", text)
        self.assertIn("Ирэна", text)
        self.assertLess(text.index("09:00"), text.index("11:00"))
        self.assertIn("09:00 · Русский язык — отменён", text)
        self.assertIn("11:00 · Математика", text)
        self.assertNotIn("МСК", text)
        self.assertNotIn("Часовой пояс", text)
        self.assertEqual(text.splitlines()[-1], "11:00 · Математика")

    def test_empty_day_requires_same_evidence_as_a_day_with_lessons(self):
        empty = {**SCHEDULE, "lessons": []}
        self.assertIn(
            "уроков по школьной программе нет",
            format_schedule(validate_schedule(empty, "job", CONFIG, DAY), CONFIG),
        )
        for field in ("authorized", "date_verified", "school_only"):
            with self.subTest(field=field), self.assertRaises(UserError):
                validate_schedule({**empty, field: False}, "job", CONFIG, DAY)

    def test_wrong_date_authorization_filter_timezone_and_request_are_rejected(self):
        for change in (
            {"date": "2026-12-05"},
            {"request_id": "previous"},
            {"authorized": False},
            {"authorized": 1},
            {"filter_label": "Все программы"},
            {"school_only": 1},
            {"timezone": "UTC"},
            {"source": "http"},
            {"date_label": ""},
            {"extra": "not allowed"},
        ):
            with self.subTest(change=change), self.assertRaises(UserError):
                validate_schedule({**SCHEDULE, **change}, "job", CONFIG, DAY)

    def test_bad_times_duplicate_lessons_and_malformed_subjects_are_rejected(self):
        for change in (
            {"start": "9:00"},
            {"start": "24:00"},
            {"start": "11:65"},
            {"subject": ""},
            {"cancelled": "false"},
            {"start": None},
        ):
            value = {**SCHEDULE, "lessons": [{**SCHEDULE["lessons"][0], **change}]}
            with self.subTest(change=change), self.assertRaises(UserError):
                validate_schedule(value, "job", CONFIG, DAY)
        with self.assertRaises(UserError):
            validate_schedule({**SCHEDULE, "lessons": SCHEDULE["lessons"] * 2}, "job", CONFIG, DAY)

    def test_login_or_permission_failure_does_not_become_empty_schedule(self):
        with self.assertRaises(UserError) as error:
            validate_schedule(
                {**SCHEDULE, "status": "needs_user_action", "message": "Нужен вход."},
                "job",
                CONFIG,
                DAY,
            )
        self.assertEqual(error.exception.code, "SCHEDULE_NEEDS_USER")
        self.assertIn("Нужен вход", str(error.exception))

    def test_authorized_schedule_needs_no_profile_name_or_grade(self):
        self.assertNotIn("profile_name", SCHEDULE)
        self.assertNotIn("profile_grade", SCHEDULE)
        self.assertTrue(validate_schedule(SCHEDULE, "job", CONFIG, DAY)["authorized"])

    def test_prompt_is_fixed_to_date_authorization_and_school_program(self):
        prompt = build_schedule_prompt(CONFIG, DAY, "job", Path("/tmp/job/result.json"))
        for required in (
            "2026-12-04",
            "Europe/Moscow",
            "пользователь авторизован",
            "школьную программу",
            "включая уже прошедшие",
            "CANCELLED",
            "EXPIRED",
            "Не переключай аккаунты",
        ):
            self.assertIn(required, prompt)
        for obsolete in ("лилия", "3 класс", "profile_name", "profile_grade"):
            self.assertNotIn(obsolete, prompt)

    def test_access_config_fails_closed(self):
        with self.assertRaises(UserError):
            Config.from_env({}).require_family_settings()
        for change in (
            {"ADMIN_USER_IDS": "-123"},
            {"ADMIN_USER_IDS": "abc"},
            {"SCHEDULE_TIMEZONE": "Invalid/Zone"},
            {"SCHEDULE_ERROR_USER_ID": "-100123456"},
        ):
            with self.subTest(change=change), self.assertRaises(UserError):
                Config.from_env(change)
        with self.assertRaises(UserError):
            replace(CONFIG, family_chat_id=123).require_family_settings()


class ScheduleBridgeTests(unittest.IsolatedAsyncioTestCase):
    async def test_schedule_result_passes_through_actual_desktop_job_protocol(self):
        with tempfile.TemporaryDirectory() as temp:

            async def queue(_config, prompt):
                request_id = re.search(r"Идентификатор: ([0-9a-f]{32})", prompt).group(1)
                path = Path(re.search(r"JSON без Markdown в (.+/result.json):", prompt).group(1))
                await asyncio.to_thread(
                    path.write_text, json.dumps({**SCHEDULE, "request_id": request_id})
                )

            result = await inspect_desktop_schedule(CONFIG, DAY, queue=queue, jobs_dir=Path(temp))
            self.assertEqual(result["lessons"], SCHEDULE["lessons"])
            entries = await asyncio.to_thread(lambda: list(Path(temp).iterdir()))
            self.assertEqual(entries, [])

    async def test_no_silent_fallback_to_cli_backend(self):
        with self.assertRaises(UserError) as error:
            await inspect_desktop_schedule(replace(CONFIG, backend="cli"), DAY)
        self.assertEqual(error.exception.code, "SCHEDULE_BACKEND")
