"""Persist the verified school timetable used by all of today's reports."""

import json
import os
import tempfile
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from .config import ROOT, Config, UserError
from .desktop import read_result
from .schedule import filter_schedule, is_ignored_lesson, validate_schedule

API_CACHE_VERSION = 1  # Earlier API schedules may be missing school consultations.


def require_weekday(moment: datetime) -> None:
    if moment.weekday() >= 5:
        raise UserError("NON_WORKDAY", "Проверки Фоксфорда доступны с понедельника по пятницу.")


def lesson_moment(config: Config, day, lesson: dict) -> datetime:
    return datetime.fromisoformat(f"{day.isoformat()}T{lesson['start']}").replace(
        tzinfo=ZoneInfo(config.timezone)
    )


def report_lessons(config: Config, schedule: dict, moment: datetime, *, manual: bool) -> list[dict]:
    day = moment.astimezone(ZoneInfo(config.timezone)).date()
    if schedule["date"] != day.isoformat():
        raise UserError("SCHEDULE_STALE", "Сохранённое расписание относится к другому дню.")
    return [
        lesson
        for lesson in schedule["lessons"]
        if not lesson["cancelled"]
        and not is_ignored_lesson(lesson)
        and (not manual or lesson_moment(config, day, lesson) + timedelta(minutes=45) <= moment)
    ]


def classwork_due(config: Config, schedule: dict) -> datetime | None:
    lessons = [
        lesson
        for lesson in schedule["lessons"]
        if not lesson["cancelled"] and not is_ignored_lesson(lesson)
    ]
    if not lessons:
        return None
    day = datetime.fromisoformat(schedule["date"]).date()
    return max(lesson_moment(config, day, lesson) for lesson in lessons) + timedelta(minutes=60)


class DayScheduleStore:
    def __init__(self, config: Config, directory: Path | None = None, *, bot_id: int = 0):
        self.config = config
        # Retain today's old timetable for scheduler deadlines during the API migration.
        # SchedulePublisher refreshes it from the API before using it for a report.
        self.directory = directory if directory is not None else ROOT / ".local" / "day-schedules"
        self.pin_directory = self.directory / f"pins-{bot_id}-{config.family_chat_id}"

    def record_pin(self, message_id: int) -> list[int]:
        """Track the new pin before returning older pins still awaiting removal."""
        self.pin_directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        (self.pin_directory / str(message_id)).touch(mode=0o600)
        pins = {
            int(path.name)
            for path in self.pin_directory.iterdir()
            if path.name.isascii() and path.name.isdecimal()
        }
        return sorted(pins - {0, message_id})

    def remove_pin(self, message_id: int) -> None:
        (self.pin_directory / str(message_id)).unlink(missing_ok=True)

    def load(self, day) -> dict | None:
        value = read_result(self.directory / f"{day.isoformat()}.json")
        if value is None:
            return None
        try:
            if isinstance(value, dict):
                version = value.pop("cache_version", None)
                if value.get("source") == "api" and version != API_CACHE_VERSION:
                    return None
            return filter_schedule(validate_schedule(value, value["request_id"], self.config, day))
        except (UserError, KeyError, TypeError):
            return None

    def save(self, schedule: dict) -> None:
        day = datetime.fromisoformat(schedule["date"]).date()
        validate_schedule(schedule, schedule["request_id"], self.config, day)
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd, temp = tempfile.mkstemp(dir=self.directory, prefix=".schedule-")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as file:
                json.dump(
                    {**schedule, "cache_version": API_CACHE_VERSION}, file, ensure_ascii=False
                )
            os.replace(temp, self.directory / f"{day.isoformat()}.json")
        finally:
            if os.path.exists(temp):
                os.unlink(temp)
