"""Share report requests, serialize session access, publish successful reports only."""

import asyncio
import logging
from collections.abc import Callable
from datetime import date
from zoneinfo import ZoneInfo

from .config import Config, UserError
from .day_schedule import classwork_due, report_lessons, require_weekday
from .progress import KINDS, format_progress, homework_is_complete
from .schedule import lesson_identity
from .telegram import AccountRequests

logger = logging.getLogger(__name__)


class ProgressPublisher:
    def __init__(
        self,
        telegram,
        config: Config,
        schedules,
        browser_lock: asyncio.Lock,
        *,
        inspect,
        clock=None,
        on_homework_complete: Callable[[date], None] | None = None,
    ):
        self.telegram = telegram
        self.config = config
        self.schedules = schedules
        self.browser_lock = browser_lock
        self.inspect = inspect
        self.clock = clock or schedules.clock
        self.on_homework_complete = on_homework_complete
        self.jobs = {}

    async def request(self, kind: str, *, manual: bool = True):
        if kind not in KINDS:
            raise UserError("PROGRESS_REQUEST", "Неизвестный вид отчёта.")
        moment = self.clock().astimezone(ZoneInfo(self.config.timezone))
        require_weekday(moment)
        if not manual and self.schedules.is_holiday(moment.date()):
            return {"deferred": True}
        schedule = await self.schedules.get_schedule()
        moment = self.clock().astimezone(ZoneInfo(self.config.timezone))
        if kind == "classwork" and not manual:
            due = classwork_due(self.config, schedule)
            if due is not None and moment < due:
                return {"deferred": True}
        targets = report_lessons(self.config, schedule, moment, manual=manual)
        if not targets:
            if manual:
                raise UserError(
                    "NO_FINISHED_LESSONS",
                    "Пока нет уроков за сегодня, с начала которых прошло 45 минут.",
                )
            return {"skipped": True}
        day = moment.date()
        key = (kind, day, tuple(lesson_identity(row) for row in targets))
        self.jobs = {
            k: v
            for k, v in self.jobs.items()
            if k[1] == day or (v._active is not None and not v._active.done())
        }
        if key not in self.jobs:
            self.jobs[key] = AccountRequests(
                lambda: self._publish(key, targets), self.config.cooldown
            )
        delivery = await self.jobs[key].request(manual=manual)
        if delivery.get("deferred"):
            return delivery
        if not manual and delivery["homework_complete"] and self.on_homework_complete is not None:
            try:
                self.on_homework_complete(day)
            except Exception:
                logger.error("Отчёт отправлен, но не удалось сохранить отметку за интерактивы.")
        return delivery["sent"]

    async def _publish(self, key, targets: list[dict]):
        kind, day, _ = key
        job = self.jobs[key]
        async with self.browser_lock:
            if not job.manual_requested and self.schedules.is_holiday(day):
                return {"deferred": True}
            if self.clock().astimezone(ZoneInfo(self.config.timezone)).date() != day:
                raise UserError("PROGRESS_STALE", "Сменилась дата отчёта. Повторите запрос.")
            value = await self.inspect(self.config, day, kind, targets)
        if self.clock().astimezone(ZoneInfo(self.config.timezone)).date() != day:
            raise UserError("PROGRESS_STALE", "Сменилась дата отчёта. Повторите запрос.")
        messages = format_progress(value, self.config)
        if not messages:
            raise UserError("PROGRESS_RESULT", "Отчёт не содержит результатов выбранных уроков.")
        sent = None
        for text in messages:
            if not job.manual_requested and self.schedules.is_holiday(day):
                if sent is None:
                    return {"deferred": True}
                # Never resend the first part after a change to the calendar.
                return {"sent": sent, "homework_complete": False}
            sent = await self.telegram.call(
                "sendMessage", {"chat_id": self.config.family_chat_id, "text": text}
            )
        logger.info("Отчёт %s отправлен в семейную группу (%s сообщ.).", kind, len(messages))
        return {
            "sent": sent,
            "homework_complete": kind == "homework" and homework_is_complete(value),
        }

    async def aclose(self):
        await asyncio.gather(*(job.aclose() for job in self.jobs.values()))
