import asyncio
import logging
import signal
import sys

import httpx

from .account import format_account
from .codex import assert_codex_login, inspect_account
from .config import BUTTON_TEXT, SCHEDULE_BUTTON_TEXT, Config, UserError, load_environment
from .desktop import inspect_desktop_account
from .schedule import inspect_desktop_schedule
from .schedule_delivery import (
    SchedulePublisher,
    format_schedule_error,
    run_daily_scheduler,
    stop_scheduler,
)
from .telegram import AccountRequests, Telegram

logger = logging.getLogger(__name__)
KEYBOARD = {
    "inline_keyboard": [
        [{"text": SCHEDULE_BUTTON_TEXT, "callback_data": "foxford_schedule"}],
        [{"text": BUTTON_TEXT, "callback_data": "foxford_account"}],
    ]
}


class BotHandler:
    def __init__(
        self,
        telegram: Telegram,
        jobs: AccountRequests,
        config: Config,
        publisher: SchedulePublisher,
    ):
        self.telegram = telegram
        self.jobs = jobs
        self.config = config
        self.publisher = publisher
        self.deliveries: dict[tuple[str, int], asyncio.Task] = {}

    async def handle(self, update: dict) -> None:
        callback = update.get("callback_query")
        message = callback.get("message", {}) if callback else update.get("message", {})
        sender = callback.get("from", {}) if callback else message.get("from", {})
        chat = message.get("chat", {})
        # Fail closed for all group messages/callbacks, non-admins and missing sender data.
        if (
            chat.get("type") != "private"
            or chat.get("id") == self.config.family_chat_id
            or type(sender.get("id")) is not int
            or sender["id"] not in self.config.admin_ids
        ):
            return
        if callback:
            chat_id = chat.get("id")
            action = callback.get("data")
            key = (action, chat_id)
            supported = action in {"foxford_account", "foxford_schedule"} and chat_id is not None
            accepted = supported and (key in self.deliveries or len(self.deliveries) < 100)
            await self.telegram.call(
                "answerCallbackQuery",
                {
                    "callback_query_id": callback["id"],
                    "text": (
                        (
                            "Проверяю расписание. Ответ придёт в семейный чат."
                            if action == "foxford_schedule"
                            else "Проверяю аккаунт…"
                        )
                        if accepted
                        else "Бот занят. Повторите запрос позже."
                    )
                    if supported
                    else "Откройте меню командой /start.",
                },
            )
            if accepted and key not in self.deliveries:
                logger.info("Принят запрос %s от администратора %s.", action, sender["id"])
                self.deliveries[key] = asyncio.create_task(self._deliver(chat_id, action))
            return
        if message.get("text"):
            await self.telegram.call(
                "sendMessage",
                {
                    "chat_id": message["chat"]["id"],
                    "text": "Расписание на сегодня отправляется в семейный чат. Выберите действие.",
                    "reply_markup": KEYBOARD,
                },
            )

    async def _deliver(self, chat_id: int, action: str) -> None:
        try:
            if action == "foxford_schedule":
                await self._deliver_schedule(chat_id)
                return
            try:
                text = format_account(await self.jobs.request())
            except UserError as error:
                text = str(error)
            except Exception:
                text = "Не удалось проверить аккаунт. Повторите запрос позже."
            await self.telegram.call(
                "sendMessage",
                {
                    "chat_id": chat_id,
                    "text": text,
                    "reply_markup": KEYBOARD,
                },
            )
        except Exception:
            logger.error("Не удалось доставить ответ Telegram.")
        finally:
            self.deliveries.pop((action, chat_id), None)

    async def _deliver_schedule(self, chat_id: int) -> None:
        status = await self.telegram.call(
            "sendMessage",
            {
                "chat_id": chat_id,
                "text": "Запрос принят. Проверяю расписание в Фоксфорде — это может занять несколько минут. Результат отправлю в семейный чат.",
            },
        )
        try:
            await self.publisher.request()
        except UserError as error:
            logger.warning("Запрос расписания не завершён: %s.", error.code)
            text = str(error) if error.code == "COOLDOWN" else format_schedule_error(error)
        except Exception as error:
            logger.error("Не удалось завершить отправку расписания.")
            text = format_schedule_error(error)
        else:
            text = "Проверка завершена. Результат отправлен в семейный чат."
        message_id = status.get("message_id") if isinstance(status, dict) else None
        if message_id is not None:
            await self.telegram.call(
                "editMessageText", {"chat_id": chat_id, "message_id": message_id, "text": text}
            )
        else:
            await self.telegram.call("sendMessage", {"chat_id": chat_id, "text": text})

    async def aclose(self) -> None:
        await self.jobs.aclose()
        tasks = list(self.deliveries.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await self.publisher.aclose()


async def run_bot(config: Config) -> None:
    config.require_token()
    config.require_family_settings()
    if config.backend == "desktop":
        config.require_desktop_thread()
        inspect = inspect_desktop_account
    else:
        await assert_codex_login(config)
        inspect = inspect_account
    async with httpx.AsyncClient() as client:
        telegram = Telegram(config.token, client)
        me = await telegram.call("getMe")
        webhook = await telegram.call("getWebhookInfo")
        if webhook.get("url"):
            raise UserError(
                "WEBHOOK",
                "У бота установлен webhook. Уберите его перед запуском этой версии с long polling.",
            )
        family = await telegram.call("getChat", {"chat_id": config.family_chat_id})
        if (
            family.get("type") not in {"group", "supergroup"}
            or family.get("id") != config.family_chat_id
        ):
            raise UserError(
                "FAMILY_CHAT", "FAMILY_CHAT_ID не указывает на доступную семейную группу."
            )
        browser_lock = asyncio.Lock()

        async def inspect_locked():
            async with browser_lock:
                return await inspect(config)

        jobs = AccountRequests(inspect_locked, config.cooldown)
        publisher = SchedulePublisher(
            telegram, config, lambda day: inspect_desktop_schedule(config, day), browser_lock
        )
        handler = BotHandler(telegram, jobs, config, publisher)
        scheduler = asyncio.create_task(run_daily_scheduler(config, publisher))
        logger.info(
            "Бот @%s запущен. Управление только для указанных администраторов в личных сообщениях.",
            me["username"],
        )
        logger.info("Режим Codex: %s.", config.backend)
        logger.info(
            "Ежедневное расписание: 09:00, %s. Планировщик работает внутри бота.", config.timezone
        )
        offset = 0
        try:
            while True:
                try:
                    updates = await telegram.call(
                        "getUpdates",
                        {
                            "offset": offset,
                            "timeout": 30,
                            "limit": 50,
                            "allowed_updates": ["message", "callback_query"],
                        },
                    )
                    for update in updates:
                        offset = update["update_id"] + 1
                        try:
                            await handler.handle(update)
                        except UserError as error:
                            logger.error("Ошибка обработки Telegram: %s.", error.code)
                except UserError as error:
                    if error.code in {"TELEGRAM_401", "TELEGRAM_409"}:
                        message = (
                            "Telegram отклонил токен."
                            if error.code == "TELEGRAM_401"
                            else "Уже работает другой экземпляр бота или включён webhook."
                        )
                        raise UserError(error.code, message) from None
                    logger.error("Ошибка Telegram: %s. Повторяю подключение.", error.code)
                    await asyncio.sleep(error.retry_after or 3)
        finally:
            await stop_scheduler(scheduler)
            await handler.aclose()


async def _main() -> None:
    config = Config.from_env()
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    installed = []
    for event in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(event, stop.set)
            installed.append(event)
        except NotImplementedError:
            pass
    task = asyncio.create_task(run_bot(config))
    stopping = asyncio.create_task(stop.wait())
    try:
        done, _ = await asyncio.wait({task, stopping}, return_when=asyncio.FIRST_COMPLETED)
        if task in done:
            await task
    finally:
        for pending in (stopping, task):
            pending.cancel()
        await asyncio.gather(stopping, task, return_exceptions=True)
        for event in installed:
            loop.remove_signal_handler(event)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    # HTTP client request logs would contain the bot token in the URL.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    load_environment()
    try:
        asyncio.run(_main())
    except UserError as error:
        logger.error("%s", error)
        sys.exit(1)
    except KeyboardInterrupt:
        pass
    except Exception:
        logger.error("Ошибка запуска бота. Проверьте настройки .env.")
        sys.exit(1)
