import asyncio
import logging
import signal
import sys

import httpx

from .chores import Chores
from .config import SCHEDULE_BUTTON_TEXT, Config, UserError, load_environment
from .cookie_bridge import BRIDGE_DIR, CookieRefresh, cookie_bridge
from .foxford_api import FoxfordAPI, RefreshLimit
from .holiday_menu import HOLIDAYS_BUTTON, HolidayMenu
from .lesson_reminders import run_lesson_reminder_scheduler
from .photo_requests import PhotoRequests
from .progress_delivery import ProgressPublisher
from .schedule_delivery import (
    SchedulePublisher,
    format_schedule_error,
    run_daily_scheduler,
    stop_scheduler,
)
from .telegram import Telegram

logger = logging.getLogger(__name__)
FOXFORD_ROWS = [
    [{"text": SCHEDULE_BUTTON_TEXT, "callback_data": "foxford_schedule"}],
    [{"text": "Задания на уроках за сегодня", "callback_data": "foxford_classwork"}],
    [{"text": "Домашка за сегодня", "callback_data": "foxford_homework"}],
]
CHORES_BUTTON = {"text": "Отправить список дел на сегодня", "callback_data": "chores_today"}


class BotHandler:
    def __init__(
        self,
        telegram: Telegram,
        config: Config,
        publisher: SchedulePublisher,
        progress: ProgressPublisher | None = None,
        photos: PhotoRequests | None = None,
        chores: Chores | None = None,
    ):
        self.telegram = telegram
        self.config = config
        self.publisher = publisher
        self.progress = progress
        self.photos = photos
        self.chores = chores
        self.holidays = HolidayMenu(telegram, chores) if chores is not None else None
        self.deliveries: dict[tuple[str, int], asyncio.Task] = {}

    async def handle(self, update: dict) -> None:
        if self.chores is not None and await self.chores.handle(update):
            return
        callback = update.get("callback_query")
        message = callback.get("message", {}) if callback else update.get("message", {})
        sender = callback.get("from", {}) if callback else message.get("from", {})
        chat = message.get("chat", {})
        if (
            not callback
            and chat.get("type") == "private"
            and type(sender.get("id")) is int
            and chat.get("id") == sender["id"]
            and sender["id"] in self.config.admin_ids | self.config.photo_user_ids
        ):
            try:
                if self.photos is not None and await self.photos.handle(message):
                    return
            except Exception:
                logger.error("Не удалось принять сообщение для проверки фото.")
                try:
                    await self.telegram.call(
                        "sendMessage",
                        {
                            "chat_id": self.config.schedule_error_user_id,
                            "text": "Не удалось принять заявку на проверку фото. Проверьте свободное место и повторите отправку фотографий.",
                        },
                    )
                except Exception:
                    logger.error("Не удалось уведомить родителя об ошибке приёма фото.")
                return
            if sender["id"] not in self.config.admin_ids:
                if message.get("text") or message.get("photo"):
                    await self.telegram.call(
                        "sendMessage",
                        {
                            "chat_id": chat["id"],
                            "text": "Пришли фото или альбом с подписью «проверь» — я проверю домашнюю работу. Если я задам вопрос, ответь именно на сообщение с этим вопросом в течение 30 минут.",
                        },
                    )
                return
        # The private menu is for administrators only.
        if (
            chat.get("type") != "private"
            or chat.get("id") == self.config.family_chat_id
            or chat.get("id") != sender.get("id")
            or type(sender.get("id")) is not int
            or sender.get("is_bot")
            or sender["id"] not in self.config.admin_ids
        ):
            return
        if callback:
            chat_id = chat.get("id")
            action = callback.get("data")
            if self.holidays and isinstance(action, str) and action.startswith("holiday:"):
                await self.holidays.callback(chat_id, callback)
                return
            if action == CHORES_BUTTON["callback_data"] and self.chores is not None:
                self.chores.request_list(callback["id"])
                await self.telegram.call(
                    "answerCallbackQuery",
                    {
                        "callback_query_id": callback["id"],
                        "text": "Отправлю список в семейный чат.",
                    },
                )
                return
            key = (action, chat_id)
            supported = (
                action in {"foxford_schedule", "foxford_classwork", "foxford_homework"}
                and chat_id is not None
            )
            accepted = supported and (key in self.deliveries or len(self.deliveries) < 100)
            await self.telegram.call(
                "answerCallbackQuery",
                {
                    "callback_query_id": callback["id"],
                    "text": (
                        "Проверяю. Ответ придёт в семейный чат."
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
            if self.holidays and await self.holidays.message(sender["id"], message):
                return
            rows = FOXFORD_ROWS.copy()
            if self.chores is not None:
                rows.append([CHORES_BUTTON])
                rows.append([HOLIDAYS_BUTTON])
            await self.telegram.call(
                "sendMessage",
                {
                    "chat_id": message["chat"]["id"],
                    "text": "Выберите действие. Для ручных отчётов учитываются уроки, с начала которых прошло 45 минут.",
                    "reply_markup": {"inline_keyboard": rows},
                },
            )

    async def _deliver(self, chat_id: int, action: str) -> None:
        try:
            await self._deliver_schedule(chat_id, action)
        except Exception:
            logger.error("Не удалось доставить ответ Telegram.")
        finally:
            self.deliveries.pop((action, chat_id), None)

    async def _deliver_schedule(self, chat_id: int, action: str = "foxford_schedule") -> None:
        label = {
            "foxford_schedule": "расписание",
            "foxford_classwork": "задания на уроках",
            "foxford_homework": "домашнюю работу",
        }[action]
        status = await self.telegram.call(
            "sendMessage",
            {
                "chat_id": chat_id,
                "text": f"Запрос принят. Получаю {label} в Фоксфорде. Результат отправлю в семейный чат.",
            },
        )
        try:
            if action == "foxford_schedule":
                await self.publisher.request()
            elif self.progress is not None:
                await self.progress.request(
                    "classwork" if action == "foxford_classwork" else "homework", manual=True
                )
            else:
                raise UserError("PROGRESS_UNAVAILABLE", "Отчёты пока недоступны.")
        except UserError as error:
            logger.warning("Проверка Фоксфорда не завершена: %s.", error.code)
            text = (
                str(error)
                if error.code in {"COOLDOWN", "NON_WORKDAY", "NO_FINISHED_LESSONS"}
                else format_schedule_error(error)
            )
        except Exception as error:
            logger.error("Не удалось завершить проверку Фоксфорда.")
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
        if self.photos is not None:
            await self.photos.aclose()
        tasks = list(self.deliveries.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await self.publisher.aclose()
        if self.progress is not None:
            await self.progress.aclose()


async def notify_refresh_pause(telegram: Telegram, config: Config) -> None:
    try:
        await telegram.call(
            "sendMessage",
            {
                "chat_id": config.schedule_error_user_id,
                "text": (
                    "Фоксфорд снова вернул 403. За последние 15 минут бот уже трижды "
                    "запрашивал обновление календаря. Приостанавливаю автообновление на 30 минут. "
                    "Можно открыть календарь в Яндекс Браузере и повторить запрос кнопкой."
                ),
            },
        )
    except UserError:
        logger.error("Не удалось отправить личное уведомление о паузе Фоксфорда.")


async def run_bot(config: Config, refresh: CookieRefresh | None = None) -> None:
    config.require_token()
    config.require_family_settings()
    async with (
        httpx.AsyncClient() as client,
        httpx.AsyncClient(follow_redirects=False) as api_client,
    ):
        telegram = Telegram(config.token, client)
        refresh_limit = RefreshLimit(
            BRIDGE_DIR / "refresh-limit.json",
            on_pause=lambda: notify_refresh_pause(telegram, config),
        )
        foxford = FoxfordAPI(config, api_client, refresh=refresh, refresh_limit=refresh_limit)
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

        photos = PhotoRequests(telegram, config)
        await photos.start()
        chores = None
        if config.chores_child_id is not None:
            if not me.get("can_read_all_group_messages"):
                try:
                    membership = await telegram.call(
                        "getChatMember", {"chat_id": config.family_chat_id, "user_id": me["id"]}
                    )
                except UserError:
                    membership = {}
                if membership.get("status") not in {"administrator", "creator"}:
                    logger.warning(
                        "Для фото с подписью «Дело» и обычных сообщений об оценках дайте "
                        "боту права администратора семейного чата или отключите Privacy Mode."
                    )
            chores = Chores(telegram, config, bot_id=me["id"])
        publisher = SchedulePublisher(
            telegram,
            config,
            foxford.schedule,
            browser_lock,
            bot_id=me["id"],
            cache_source="api",
            is_holiday=chores.is_holiday if chores is not None else None,
        )
        progress = ProgressPublisher(
            telegram,
            config,
            publisher,
            browser_lock,
            inspect=lambda _config, day, kind, lessons: foxford.progress(day, kind, lessons),
            on_homework_complete=chores.mark_interactives if chores is not None else None,
        )
        handler = BotHandler(telegram, config, publisher, progress, photos, chores)
        schedulers = [
            asyncio.create_task(run_daily_scheduler(config, publisher, progress=progress)),
            asyncio.create_task(
                run_lesson_reminder_scheduler(
                    config, publisher, preload_paused=refresh_limit.paused
                )
            ),
        ]
        if chores is not None:
            schedulers.append(asyncio.create_task(chores.run()))
        logger.info(
            "Бот @%s запущен. Управление Фоксфордом для администраторов в личных сообщениях.",
            me["username"],
        )
        logger.info("Источник данных Фоксфорда: API.")
        logger.info(
            "Проверка фото в личных сообщениях: подпись «проверь»; ожидание уточнения — 30 минут."
        )
        logger.info(
            "Будни вне каникул, %s: уроки с 08:00; расписание 09:00; напоминания за минуту до урока; "
            "задания через 60 минут после начала последнего урока; домашка 17:30.",
            config.timezone,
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
                            "allowed_updates": ["message", "edited_message", "callback_query"],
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
            await asyncio.gather(*(stop_scheduler(scheduler) for scheduler in schedulers))
            try:
                await handler.aclose()
            finally:
                if chores is not None:
                    chores.close()


async def _main() -> None:
    config = Config.from_env()
    with cookie_bridge() as refresh:
        await _run_until_stopped(config, refresh)


async def _run_until_stopped(config: Config, refresh: CookieRefresh | None = None) -> None:
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    installed = []
    for event in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(event, stop.set)
            installed.append(event)
        except NotImplementedError:
            pass
    task = asyncio.create_task(run_bot(config, refresh))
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
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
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
