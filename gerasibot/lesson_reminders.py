"""Send persistent lesson reminders independently of slow progress reports."""

import asyncio
import hashlib
import json
import logging
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from .config import Config, UserError
from .day_schedule import lesson_moment
from .schedule import filter_schedule, lesson_identity
from .schedule_delivery import DAILY_STATE, claim_daily, finish_daily, local_now

logger = logging.getLogger(__name__)
# Fetch before the earliest reminder (07:59), without publishing the daily timetable.
PRELOAD_TIME = time(7, 55)
REMINDER_LEAD = timedelta(minutes=1)


def reminder_lessons(config: Config, schedule: dict):
    day = datetime.fromisoformat(schedule["date"]).date()
    for lesson in filter_schedule(schedule)["lessons"]:
        if not lesson["cancelled"]:
            start = lesson_moment(config, day, lesson)
            yield lesson, start - REMINDER_LEAD, start


def reminder_delay(config: Config, moment: datetime, schedule=None, interval: float = 30) -> float:
    moment = moment.astimezone(ZoneInfo(config.timezone))
    deadlines = [datetime.combine(moment.date(), PRELOAD_TIME, tzinfo=moment.tzinfo)]
    if schedule is not None and schedule["date"] == moment.date().isoformat():
        deadlines.extend(due for _, due, _ in reminder_lessons(config, schedule))
    return min(
        [interval]
        + [max(0.1, due.timestamp() - moment.timestamp()) for due in deadlines if due > moment]
    )


async def process_lesson_reminders_once(
    config: Config, schedules, *, state_dir=DAILY_STATE, clock=None, preload_paused=None
):
    clock = clock or (lambda: local_now(config))
    moment = clock().astimezone(ZoneInfo(config.timezone))
    if moment.weekday() >= 5 or moment.time() < PRELOAD_TIME or schedules.is_holiday(moment.date()):
        return None
    schedule = await asyncio.to_thread(schedules.store.load, moment.date())
    if schedule is None:
        # Keep checking the local cache: a manual request can populate it during the pause.
        if preload_paused is not None and preload_paused():
            return None
        schedule = await schedules.get_schedule()
    if schedules.is_holiday(moment.date()):
        return None
    for lesson, due, start in reminder_lessons(config, schedule):
        moment = clock().astimezone(ZoneInfo(config.timezone))
        # Never catch up a reminder once its lesson has started, including after sleep.
        if not due <= moment < start:
            continue
        identity = json.dumps(lesson_identity(lesson), ensure_ascii=False).encode()
        stage = "lesson-" + hashlib.sha256(identity).hexdigest()[:32]
        receipt = await asyncio.to_thread(
            claim_daily, config, state_dir=state_dir, now=moment, stage=stage, due_at=due
        )
        if receipt is None:
            continue
        if schedules.is_holiday(moment.date()):
            await asyncio.to_thread(receipt.unlink)
            return None
        if clock().astimezone(ZoneInfo(config.timezone)) >= start:
            await asyncio.to_thread(finish_daily, receipt, "skipped")
            continue
        lines = [
            "🔔 Через минуту начнётся урок!",
            config.child_name,
            f"{lesson['start']} · {lesson['subject']}",
        ]
        if lesson.get("topic"):
            lines.append(lesson["topic"])
        try:
            await schedules.telegram.call(
                "sendMessage", {"chat_id": config.family_chat_id, "text": "\n".join(lines)}
            )
        except asyncio.CancelledError:
            # Telegram may already have accepted the message; retain the claim.
            raise
        except Exception as error:
            logger.warning("Не удалось отправить напоминание об уроке.")
            await asyncio.to_thread(finish_daily, receipt, "failed")
            detail = str(error) if isinstance(error, UserError) else "Внутренняя ошибка."
            await schedules.report_error(
                config.schedule_error_user_id,
                UserError(
                    "LESSON_REMINDER", f"Не удалось отправить напоминание об уроке. {detail}"
                ),
            )
        else:
            await asyncio.to_thread(finish_daily, receipt, "sent")
            logger.info("Напоминание об уроке отправлено в семейную группу.")
    return schedule


async def run_lesson_reminder_scheduler(
    config: Config,
    schedules,
    *,
    state_dir=DAILY_STATE,
    clock=None,
    sleep=asyncio.sleep,
    interval: float = 30,
    preload_paused=None,
):
    clock = clock or (lambda: local_now(config))
    alerted_day = None
    while True:
        schedule = None
        try:
            schedule = await process_lesson_reminders_once(
                config, schedules, state_dir=state_dir, clock=clock, preload_paused=preload_paused
            )
        except Exception as error:
            logger.error("Ошибка планировщика напоминаний об уроках.")
            day = clock().astimezone(ZoneInfo(config.timezone)).date()
            if alerted_day != day:
                await schedules.report_error(
                    config.schedule_error_user_id,
                    error
                    if isinstance(error, UserError)
                    else UserError(
                        "LESSON_REMINDER", "Не удалось подготовить напоминания об уроках."
                    ),
                )
                alerted_day = day
        await sleep(reminder_delay(config, clock(), schedule, interval))
