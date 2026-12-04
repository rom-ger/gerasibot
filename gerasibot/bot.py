import asyncio
import logging
import signal
import sys

import httpx

from .account import format_account
from .codex import assert_codex_login, inspect_account
from .config import BUTTON_TEXT, Config, UserError, load_environment
from .desktop import inspect_desktop_account
from .telegram import AccountRequests, Telegram

logger = logging.getLogger(__name__)
KEYBOARD = {"inline_keyboard": [[{"text": BUTTON_TEXT, "callback_data": "foxford_account"}]]}


class BotHandler:
    def __init__(self, telegram: Telegram, jobs: AccountRequests):
        self.telegram = telegram
        self.jobs = jobs
        self.deliveries: dict[int, asyncio.Task] = {}

    async def handle(self, update: dict) -> None:
        callback = update.get("callback_query")
        if callback:
            chat_id = callback.get("message", {}).get("chat", {}).get("id")
            supported = callback.get("data") == "foxford_account" and chat_id is not None
            accepted = supported and (chat_id in self.deliveries or len(self.deliveries) < 100)
            await self.telegram.call(
                "answerCallbackQuery",
                {
                    "callback_query_id": callback["id"],
                    "text": (
                        "Проверяю аккаунт…" if accepted else "Бот занят. Повторите запрос позже."
                    )
                    if supported
                    else "Откройте меню командой /start.",
                },
            )
            if accepted and chat_id not in self.deliveries:
                self.deliveries[chat_id] = asyncio.create_task(self._deliver(chat_id))
            return
        message = update.get("message", {})
        if message.get("text"):
            await self.telegram.call(
                "sendMessage",
                {
                    "chat_id": message["chat"]["id"],
                    "text": "Нажмите кнопку, чтобы проверить текущий аккаунт Фоксфорда в Яндекс Браузере на компьютере.",
                    "reply_markup": KEYBOARD,
                },
            )

    async def _deliver(self, chat_id: int) -> None:
        try:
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
            self.deliveries.pop(chat_id, None)

    async def aclose(self) -> None:
        await self.jobs.aclose()
        tasks = list(self.deliveries.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def run_bot(config: Config) -> None:
    config.require_token()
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
        jobs = AccountRequests(lambda: inspect(config), config.cooldown)
        handler = BotHandler(telegram, jobs)
        logger.info("Бот @%s запущен. Кнопка доступна всем пользователям.", me["username"])
        logger.info("Режим Codex: %s.", config.backend)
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
