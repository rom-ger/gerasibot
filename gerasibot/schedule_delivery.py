"""Shared publications and a persistent daily scheduler owned by the Python bot."""

import asyncio
import json
import logging
import os
from contextlib import suppress
from datetime import datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from .config import ROOT, Config, UserError
from .schedule import format_schedule
from .telegram import AccountRequests, Telegram

logger = logging.getLogger(__name__)
# Reuse the old directory so existing delivery receipts still prevent duplicates.
DAILY_STATE = ROOT / ".local" / "schedule-inbox"
DAILY_TIME = time(9, 0)


def local_now(config: Config) -> datetime:
    return datetime.now(ZoneInfo(config.timezone))


def claim_daily(
    config: Config, *, state_dir: Path = DAILY_STATE, now: datetime | None = None
) -> Path | None:
    moment = (now or local_now(config)).astimezone(ZoneInfo(config.timezone))
    if moment.time() < DAILY_TIME:
        return None
    day = moment.date().isoformat()
    if any((state_dir / f"{day}.{state}").exists() for state in ("working", "sent", "failed")):
        return None
    state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    receipt = state_dir / f"{day}.json"
    try:
        fd = os.open(receipt, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        return None
    with os.fdopen(fd, "w", encoding="utf-8") as file:
        json.dump({"date": day, "status": "working"}, file)
    return receipt


def finish_daily(receipt: Path, status: str) -> None:
    # Keep the same path for the entire attempt: O_EXCL must never see a gap.
    receipt.write_text(json.dumps({"date": receipt.stem, "status": status}), encoding="utf-8")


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
    return f"Не удалось получить или отправить расписание.\n{detail}"


class SchedulePublisher:
    def __init__(
        self, telegram: Telegram, config: Config, inspect, browser_lock: asyncio.Lock, *, clock=None
    ):
        self.telegram = telegram
        self.config = config
        self.inspect = inspect
        self.browser_lock = browser_lock
        self.clock = clock or (lambda: local_now(config))
        self.jobs = AccountRequests(self._publish, config.cooldown)

    def today(self):
        return self.clock().astimezone(ZoneInfo(self.config.timezone)).date()

    async def request(self):
        return await self.jobs.request()

    async def _publish(self) -> dict:
        day = self.today()
        try:
            async with self.browser_lock:
                day = self.today()
                result = await self.inspect(day)
            if self.today() != day:
                raise UserError(
                    "SCHEDULE_STALE", "За время проверки сменилась дата. Повторите запрос."
                )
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
        return sent

    async def report_error(self, user_id: int, error: Exception) -> None:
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
    receipt = await asyncio.to_thread(claim_daily, config, state_dir=state_dir, now=now)
    if receipt is None:
        return False
    try:
        await publisher.request()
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
):
    clock = clock or (lambda: local_now(config))
    alerted_day = None
    while True:
        try:
            await process_daily_once(config, publisher, state_dir=state_dir, now=clock())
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
