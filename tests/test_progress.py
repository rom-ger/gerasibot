import copy
import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from test_schedule import CONFIG, DAY, SCHEDULE

from gerasibot.config import UserError
from gerasibot.day_schedule import DayScheduleStore, classwork_due, report_lessons, require_weekday
from gerasibot.haiku import SCHOOL_NEGATIVE, SCHOOL_POSITIVE
from gerasibot.progress import format_progress, performance_percent, validate_progress
from gerasibot.schedule import format_schedule


def task(number, status, title=""):
    return {"number": number, "title": title, "status": status}


def progress_value(kind="classwork", lessons=None):
    row = {"subject": "Математика", "start": "11:00", "topic": "Логические задачи"}
    if kind == "classwork":
        row.update(
            completed=4,
            total=4,
            tasks=[
                task(1, "mistakes"),
                task(2, "mistakes"),
                task(3, "excellent"),
                task(4, "excellent"),
            ],
        )
    else:
        row.update(
            required_verified=True,
            extra_verified=True,
            required=[
                task(1, "incorrect", "Масса"),
                task(2, "incorrect", "Больше массы"),
                task(3, "mistakes", "Единицы площади"),
            ],
            extra=[task(4, "pending", "Сложное взвешивание"), task(5, "pending", "Выбери ёмкости")],
        )
    return {
        "request_id": "job",
        "status": "ok",
        "kind": kind,
        "date": DAY.isoformat(),
        "timezone": CONFIG.timezone,
        "authorized": True,
        "date_verified": True,
        "school_only": True,
        "lessons": [row] if lessons is None else lessons,
        "message": "",
        "source": "computer_use",
    }


class ProgressTests(unittest.TestCase):
    def checked(self, value):
        return validate_progress(value, "job", CONFIG, DAY, value["kind"], SCHEDULE["lessons"])

    def test_classwork_report_matches_four_colored_bars(self):
        messages = format_progress(self.checked(progress_value()), CONFIG)
        self.assertEqual(len(messages), 1)
        report, poem = messages[0].rsplit("\n\n", 1)
        self.assertIn(poem, SCHOOL_POSITIVE)
        self.assertEqual(
            report,
            "📝 Задания на уроках · 04.12.2026\nИрэна\nУспеваемость: 75%\n\n"
            "📘 Математика\nУспеваемость: 75%\nОтветы на 4 из 4\n"
            "🟢 Без ошибок: 2\n🟠 С ошибками: 2",
        )

    def test_haiku_uses_attempts_and_ignores_locked_homework(self):
        data = progress_value("homework")
        row = data["lessons"][0]
        row["extra"] = [task(4, "unavailable")]
        text = format_progress(self.checked(data), CONFIG)[0]
        poem = text.rsplit("\n\n", 1)[1]
        self.assertIn(poem, SCHOOL_POSITIVE)
        self.assertNotIn(poem, format_progress(progress_value(), CONFIG)[0])
        row["required"] = []
        for extra in ([task(4, "unavailable")], []):
            row["extra"] = extra
            text = format_progress(self.checked(data), CONFIG)[0]
            self.assertEqual(text.count("\n\n"), 1)

    def test_homework_separates_required_attempts_from_optional_pending_tasks(self):
        text = format_progress(self.checked(progress_value("homework")), CONFIG)[0]
        self.assertIn("Успеваемость: 10%", text)
        self.assertIn("Обязательные: ответы на 3 из 3 · 17%", text)
        self.assertIn("Дополнительные: ответы на 0 из 2 · 0%", text)
        self.assertIn("🔴 Неверно: 2", text)
        self.assertIn("🟠 Частично верно: 1", text)
        self.assertIn("⚪ Без ответа: 2", text)
        self.assertNotIn("№", text)
        self.assertNotIn("МСК", text)

    def test_unknown_color_and_mismatched_counters_are_rejected(self):
        for field, value in (
            ("completed", 3),
            ("total", 5),
            ("tasks", [task(1, "unknown")]),
            ("tasks", [task(1, "excellent"), task(1, "incorrect")]),
        ):
            data = progress_value()
            data["lessons"][0][field] = value
            with self.subTest(field=field, value=value), self.assertRaises(UserError):
                self.checked(data)

    def test_reports_cannot_omit_lessons_or_use_another_day_or_program(self):
        for change in (
            {"request_id": "old"},
            {"date": "2026-12-03"},
            {"lessons": []},
            {"authorized": False},
            {"school_only": False},
            {"timezone": "UTC"},
        ):
            with self.subTest(change=change), self.assertRaises(UserError):
                self.checked({**progress_value(), **change})
        data = progress_value()
        data["lessons"][0]["start"] = "12:00"
        with self.assertRaises(UserError):
            self.checked(data)

    def test_homework_requires_both_sections_to_be_checked(self):
        data = progress_value("homework")
        data["lessons"][0]["extra_verified"] = False
        with self.assertRaises(UserError):
            self.checked(data)

    def test_unattempted_classwork_is_included_in_total(self):
        data = progress_value()
        data["lessons"][0]["tasks"][0]["status"] = "pending"
        data["lessons"][0]["completed"] = 3
        text = format_progress(self.checked(data), CONFIG)[0]
        self.assertIn("Ответы на 3 из 4", text)
        self.assertIn("Успеваемость: 63%", text)
        self.assertIn(text.rsplit("\n\n", 1)[1], SCHOOL_NEGATIVE)
        self.assertIn("⚪ Без ответа: 1", text)

    def test_different_lessons_of_one_subject_are_not_merged(self):
        data = progress_value()
        second = copy.deepcopy(data["lessons"][0])
        second["start"] = "12:00"
        data["lessons"].append(second)
        targets = SCHEDULE["lessons"] + [{**SCHEDULE["lessons"][0], "start": "12:00"}]
        checked = validate_progress(data, "job", CONFIG, DAY, "classwork", targets)
        text = format_progress(checked, CONFIG)[0]
        self.assertIn("Математика · 11:00", text)
        self.assertIn("Математика · 12:00", text)

    def test_long_report_splits_at_lesson_boundaries(self):
        rows = []
        for index in range(24):
            row = copy.deepcopy(progress_value("homework")["lessons"][0])
            row["subject"] = f"Предмет {index} " + "А" * 100
            row["start"] = f"{index:02}:00"
            rows.append(row)
        value = progress_value("homework", rows)
        messages = format_progress(value, CONFIG)
        self.assertGreater(len(messages), 1)
        self.assertTrue(all(len(message) <= 4000 for message in messages))
        self.assertEqual(sum(message.count("📘") for message in messages), 24)
        self.assertIn(messages[-1].rsplit("\n\n", 1)[1], SCHOOL_NEGATIVE)
        self.assertEqual(sum(message.count("\n\n") for message in messages), 25)

    def test_score_uses_quality_weights_and_counts_every_task(self):
        self.assertEqual(performance_percent([task(1, "excellent")]), 100)
        self.assertEqual(performance_percent([task(1, "mistakes")]), 50)
        self.assertEqual(performance_percent([task(1, "incorrect"), task(2, "pending")]), 0)
        self.assertEqual(
            performance_percent([task(1, "mistakes"), task(2, "incorrect"), task(3, "pending")]),
            17,
        )
        self.assertIsNone(performance_percent([]))

    def test_day_score_weights_lessons_by_task_count(self):
        full = progress_value()["lessons"][0]
        short = copy.deepcopy(full)
        short["start"] = "11:00"
        short["tasks"] = [task(1, "excellent")]
        short["completed"] = 1
        short["total"] = 1
        longer = copy.deepcopy(full)
        longer["subject"] = "Русский язык"
        longer["start"] = "12:00"
        longer["tasks"] = [task(1, "pending"), task(2, "pending"), task(3, "pending")]
        longer["completed"] = 0
        longer["total"] = 3
        text = format_progress(progress_value(lessons=[short, longer]), CONFIG)[0]
        self.assertIn("Успеваемость: 25%", text)
        self.assertIn("📘 Математика\nУспеваемость: 100%", text)
        self.assertIn("📘 Русский язык\nУспеваемость: 0%", text)


class DayScheduleTests(unittest.TestCase):
    def test_early_cached_lessons_are_excluded_everywhere_but_eight_is_included(self):
        early = {"subject": "Физкультура", "start": "07:59", "cancelled": False}
        eight = {"subject": "Чтение", "start": "08:00", "cancelled": False}
        schedule = {**SCHEDULE, "lessons": [early, eight]}
        with tempfile.TemporaryDirectory() as temp:
            store = DayScheduleStore(CONFIG, Path(temp))
            store.save(schedule)
            self.assertEqual(store.load(DAY)["lessons"], [eight])
        for manual in (True, False):
            moment = datetime(2026, 12, 4, 12, tzinfo=ZoneInfo(CONFIG.timezone))
            self.assertEqual(report_lessons(CONFIG, schedule, moment, manual=manual), [eight])
        self.assertNotIn("07:59", format_schedule(schedule, CONFIG))
        self.assertIn("08:00 · Чтение", format_schedule(schedule, CONFIG))
        self.assertEqual(classwork_due(CONFIG, schedule).strftime("%H:%M"), "09:00")
        early_only = {**SCHEDULE, "lessons": [early]}
        self.assertIsNone(classwork_due(CONFIG, early_only))
        self.assertIn("уроков по школьной программе нет", format_schedule(early_only, CONFIG))

    def test_cached_trainers_are_excluded_from_both_reports_schedule_and_daily_deadline(self):
        for name in ("Тренажеры", "Тренажёры", "  ТРЕНАЖЕРЫ  "):
            schedule = {
                **SCHEDULE,
                "lessons": SCHEDULE["lessons"]
                + [
                    {"subject": name, "start": "18:00", "cancelled": False},
                ],
            }
            with self.subTest(name=name), tempfile.TemporaryDirectory() as temp:
                store = DayScheduleStore(CONFIG, Path(temp))
                store.save(schedule)
                cached = store.load(DAY)
                self.assertEqual(cached["lessons"], SCHEDULE["lessons"])
                self.assertEqual(classwork_due(CONFIG, schedule).strftime("%H:%M"), "12:00")
                moment = datetime(2026, 12, 4, 19, tzinfo=ZoneInfo(CONFIG.timezone))
                for manual in (True, False):
                    self.assertEqual(
                        report_lessons(CONFIG, schedule, moment, manual=manual), SCHEDULE["lessons"]
                    )
                self.assertNotIn("18:00", format_schedule(schedule, CONFIG))

    def test_saved_timetable_survives_new_store_instance_and_keeps_date(self):
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            DayScheduleStore(CONFIG, directory).save(SCHEDULE)
            self.assertEqual(
                DayScheduleStore(CONFIG, directory).load(DAY)["lessons"], SCHEDULE["lessons"]
            )
            self.assertIsNone(DayScheduleStore(CONFIG, directory).load(DAY.replace(day=3)))
            self.assertEqual((directory / "2026-12-04.json").stat().st_mode & 0o777, 0o600)

    def test_invalid_cached_timetable_is_not_used(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "2026-12-04.json"
            path.write_text(json.dumps({**SCHEDULE, "date": "2026-12-03"}))
            self.assertIsNone(DayScheduleStore(CONFIG, Path(temp)).load(DAY))

    def test_manual_cutoff_is_exactly_45_minutes_and_cancelled_lessons_are_excluded(self):
        before = datetime(2026, 12, 4, 11, 44, 59, tzinfo=ZoneInfo(CONFIG.timezone))
        self.assertEqual(report_lessons(CONFIG, SCHEDULE, before, manual=True), [])
        due = before.replace(minute=45, second=0)
        self.assertEqual(report_lessons(CONFIG, SCHEDULE, due, manual=True), SCHEDULE["lessons"])
        cancelled = {**SCHEDULE, "lessons": [{**SCHEDULE["lessons"][0], "cancelled": True}]}
        self.assertEqual(report_lessons(CONFIG, cancelled, due, manual=False), [])

    def test_automatic_classwork_time_uses_last_uncancelled_start(self):
        schedule = {
            **SCHEDULE,
            "lessons": SCHEDULE["lessons"]
            + [
                {"subject": "Русский язык", "start": "13:00", "cancelled": False},
                {"subject": "Изо", "start": "15:00", "cancelled": True},
            ],
        }
        self.assertEqual(classwork_due(CONFIG, schedule).strftime("%H:%M"), "14:00")
        self.assertIsNone(classwork_due(CONFIG, {**SCHEDULE, "lessons": []}))

    def test_weekends_are_not_workdays(self):
        for day in (5, 6):
            with self.assertRaises(UserError):
                require_weekday(datetime(2026, 12, day, 9, tzinfo=ZoneInfo(CONFIG.timezone)))
