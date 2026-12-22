"""Shared publications and a persistent daily scheduler owned by the Python bot."""

import asyncio
import json
import logging
import os
from collections.abc import Callable
from contextlib import suppress
from datetime import date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from .config import ROOT, Config, UserError
from .day_schedule import DayScheduleStore, classwork_due, require_weekday
from .schedule import filter_schedule, format_schedule
from .telegram import AccountRequests, Telegram, pin_message

logger = logging.getLogger(__name__)
# Reuse the old directory so existing delivery receipts still prevent duplicates.
DAILY_STATE = ROOT / ".local" / "schedule-inbox"
DAILY_TIME = time(9, 0)


def local_now(config: Config) -> datetime:
    return datetime.now(ZoneInfo(config.timezone))


def claim_daily(
    config: Config,
    *,
    state_dir: Path = DAILY_STATE,
    now: datetime | None = None,
    stage: str = "schedule",
    due_at: datetime | None = None,
) -> Path | None:
    moment = (now or local_now(config)).astimezone(ZoneInfo(config.timezone))
    if moment.weekday() >= 5:
        return None
    if due_at is not None and (due_at.date() != moment.date() or moment < due_at):
        return None
    if due_at is None and moment.time() < DAILY_TIME:
        return None
    day = moment.date().isoformat()
    prefix = day if stage == "schedule" else f"{day}-{stage}"
    if any((state_dir / f"{prefix}.{state}").exists() for state in ("working", "sent", "failed")):
        return None
    state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    receipt = state_dir / f"{prefix}.json"
    try:
        fd = os.open(receipt, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        return None
    with os.fdopen(fd, "w", encoding="utf-8") as file:
        json.dump({"date": day, "status": "working"}, file)
    return receipt


def finish_daily(receipt: Path, status: str) -> None:
    # Keep the same path for the entire attempt: O_EXCL must never see a gap.
    receipt.write_text(json.dumps({"date": receipt.stem[:10], "status": status}), encoding="utf-8")


def scheduler_delay(config: Config, moment: datetime, interval: float = 30) -> float:
    local = moment.astimezone(ZoneInfo(config.timezone))
    next_run = datetime.combine(local.date(), DAILY_TIME, tzinfo=local.tzinfo)
    if local >= next_run:
        next_run = datetime.combine(
            local.date() + timedelta(days=1), DAILY_TIME, tzinfo=local.tzinfo
        )
    return min(interval, max(0.1, next_run.timestamp() - local.timestamp()))


def format_schedule_error(error: Exception) -> str:
    detail = str(error) if isinstance(error, UserError) else "Внутренняя ошибка. Попробуйте позже."
    return f"Не удалось выполнить проверку Фоксфорда.\n{detail}"


class SchedulePublisher:
    def __init__(
        self,
        telegram: Telegram,
        config: Config,
        inspect,
        browser_lock: asyncio.Lock,
        *,
        clock=None,
        store=None,
        bot_id: int = 0,
        cache_source: str | None = None,
        is_holiday: Callable[[date], bool] | None = None,
    ):
        self.telegram = telegram
        self.config = config
        self.inspect = inspect
        self.browser_lock = browser_lock
        self.clock = clock or (lambda: local_now(config))
        self.jobs = AccountRequests(self._publish, config.cooldown)
        self.store = store if store is not None else DayScheduleStore(config, bot_id=bot_id)
        self.cache_source = cache_source
        self.is_holiday = is_holiday or (lambda day: False)
        self._schedule_lock = asyncio.Lock()

    def today(self):
        return self.clock().astimezone(ZoneInfo(self.config.timezone)).date()

    async def request(self, *, manual: bool = True):
        require_weekday(self.clock().astimezone(ZoneInfo(self.config.timezone)))
        if not manual and self.is_holiday(self.today()):
            return {"deferred": True}
        return await self.jobs.request(manual=manual)

    async def get_schedule(self, *, refresh: bool = False) -> dict:
        async with self._schedule_lock:
            require_weekday(self.clock().astimezone(ZoneInfo(self.config.timezone)))
            day = self.today()
            cached = None if refresh else await asyncio.to_thread(self.store.load, day)
            if cached is not None and (
                self.cache_source is None or cached.get("source") == self.cache_source
            ):
                return cached
            async with self.browser_lock:
                result = filter_schedule(await self.inspect(day))
            if self.today() != day:
                raise UserError(
                    "SCHEDULE_STALE", "За время проверки сменилась дата. Повторите запрос."
                )
            await asyncio.to_thread(self.store.save, result)
            return result

    async def _publish(self) -> dict:
        try:
            result = await self.get_schedule(refresh=True)
            if not self.jobs.manual_requested and self.is_holiday(self.today()):
                return {"deferred": True}
            text = format_schedule(result, self.config)
            sent = await self.telegram.call(
                "sendMessage", {"chat_id": self.config.family_chat_id, "text": text}
            )
        except UserError as error:
            logger.warning("Проверка расписания не завершена: %s.", error.code)
            raise
        except Exception:
            logger.error("Неожиданная ошибка проверки расписания.")
            raise UserError("SCHEDULE_FAILED", "Внутренняя ошибка. Попробуйте позже.") from None
        logger.info("Сообщение с расписанием отправлено в семейную группу.")
        message_id = sent.get("message_id") if isinstance(sent, dict) else None
        if await pin_message(self.telegram, self.config.family_chat_id, message_id):
            await self._replace_previous_pins(message_id)
        return sent

    async def _replace_previous_pins(self, message_id: int) -> None:
        try:
            previous = await asyncio.to_thread(self.store.record_pin, message_id)
        except OSError:
            logger.warning("Не удалось сохранить закрепление расписания %s.", message_id)
            return
        for old_id in previous:
            try:
                removed = await self.telegram.call(
                    "unpinChatMessage",
                    {"chat_id": self.config.family_chat_id, "message_id": old_id},
                )
                if removed is True:
                    await asyncio.to_thread(self.store.remove_pin, old_id)
                else:
                    logger.warning("Telegram не подтвердил открепление расписания %s.", old_id)
            except UserError as error:
                logger.warning("Не удалось открепить расписание %s (%s).", old_id, error.code)
            except OSError:
                logger.warning("Не удалось сохранить открепление расписания %s.", old_id)

    async def report_error(self, user_id: int, error: Exception) -> None:
        if isinstance(error, UserError) and error.code == "FOXFORD_REFRESH_PAUSED":
            # The transition to this pause already produced a private notification.
            return
        try:
            await self.telegram.call(
                "sendMessage", {"chat_id": user_id, "text": format_schedule_error(error)}
            )
        except Exception:
            logger.error("Не удалось доставить уведомление об ошибке в личные сообщения.")

    async def aclose(self):
        await self.jobs.aclose()


async def process_daily_once(
    config: Config,
    publisher: SchedulePublisher,
    *,
    state_dir: Path = DAILY_STATE,
    now: datetime | None = None,
) -> bool:
    moment = (now or local_now(config)).astimezone(ZoneInfo(config.timezone))
    if publisher.is_holiday(moment.date()):
        return False
    receipt = await asyncio.to_thread(claim_daily, config, state_dir=state_dir, now=moment)
    if receipt is None:
        return False
    try:
        result = await publisher.request(manual=False)
    except asyncio.CancelledError:
        # Keep status=working: Telegram might already have accepted the send.
        raise
    except Exception as error:
        logger.error(
            "Утренний запрос не доставлен. Автоповтор отключён, чтобы не продублировать сообщение; используйте кнопку."
        )
        try:
            await asyncio.to_thread(finish_daily, receipt, "failed")
        except OSError:
            logger.error("Не удалось записать статус ошибки утреннего расписания.")
        await publisher.report_error(config.schedule_error_user_id, error)
    else:
        if isinstance(result, dict) and result.get("deferred"):
            await asyncio.to_thread(receipt.unlink)
            return False
        try:
            await asyncio.to_thread(finish_daily, receipt, "sent")
        except OSError:
            logger.error("Не удалось сохранить статус доставки утреннего расписания.")
            await publisher.report_error(
                config.schedule_error_user_id,
                UserError(
                    "SCHEDULE_STATE",
                    "Расписание отправлено, но не удалось сохранить статус доставки.",
                ),
            )
    return True


async def run_daily_scheduler(
    config: Config,
    publisher: SchedulePublisher,
    *,
    state_dir: Path = DAILY_STATE,
    clock=None,
    sleep=asyncio.sleep,
    interval: float = 30,
    progress=None,
):
    clock = clock or (lambda: local_now(config))
    alerted_day = None
    while True:
        try:
            await process_daily_once(config, publisher, state_dir=state_dir, now=clock())
            if progress is not None:
                await process_progress_once(
                    config, publisher, progress, state_dir=state_dir, now=clock()
                )
        except Exception as error:
            logger.error("Ошибка планировщика утреннего расписания.")
            day = clock().astimezone(ZoneInfo(config.timezone)).date()
            if alerted_day != day:
                await publisher.report_error(
                    config.schedule_error_user_id,
                    UserError(
                        "SCHEDULE_STATE", "Не удалось сохранить состояние утреннего расписания."
                    )
                    if isinstance(error, OSError)
                    else error,
                )
                alerted_day = day
        await sleep(scheduler_delay(config, clock(), interval))


async def stop_scheduler(task: asyncio.Task) -> None:
    task.cancel()
    with suppress(asyncio.CancelledError):
        await task


async def process_progress_once(
    config: Config,
    schedules: SchedulePublisher,
    progress,
    *,
    state_dir: Path = DAILY_STATE,
    now: datetime | None = None,
):
    moment = (now or local_now(config)).astimezone(ZoneInfo(config.timezone))
    if moment.weekday() >= 5 or schedules.is_holiday(moment.date()):
        return
    cached = await asyncio.to_thread(schedules.store.load, moment.date())
    class_due = classwork_due(config, cached) if cached is not None else None
    homework_due = datetime.combine(moment.date(), time(17, 30), tzinfo=moment.tzinfo)
    for kind, due in (("classwork", class_due), ("homework", homework_due)):
        if schedules.is_holiday(moment.date()):
            return
        if due is None:
            continue
        receipt = await asyncio.to_thread(
            claim_daily, config, state_dir=state_dir, now=moment, stage=kind, due_at=due
        )
        if receipt is None:
            continue
        try:
            result = await progress.request(kind, manual=False)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            try:
                await asyncio.to_thread(finish_daily, receipt, "failed")
            except OSError:
                logger.error("Не удалось сохранить статус отчёта успеваемости.")
            await schedules.report_error(config.schedule_error_user_id, error)
        else:
            if isinstance(result, dict) and result.get("deferred"):
                await asyncio.to_thread(receipt.unlink)
                continue
            state = "skipped" if isinstance(result, dict) and result.get("skipped") else "sent"
            try:
                await asyncio.to_thread(finish_daily, receipt, state)
            except OSError:
                await schedules.report_error(
                    config.schedule_error_user_id,
                    UserError("PROGRESS_STATE", "Не удалось сохранить статус отправки отчёта."),
                )
