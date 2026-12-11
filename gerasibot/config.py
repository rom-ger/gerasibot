import os
import re
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import time
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
DASHBOARD_URL = "https://foxford.ru/elementary/dashboard"
SCHEDULE_BUTTON_TEXT = "Отправить расписание на сегодня в семейный чат"


class UserError(Exception):
    def __init__(self, code: str, message: str, *, retry_after: int = 0):
        super().__init__(message)
        self.code = code
        self.retry_after = retry_after


def load_environment() -> None:
    # Explicit path makes launching from outside the repository work as well.
    load_dotenv(ROOT / ".env", override=False)


def _seconds(env: Mapping[str, str], name: str, fallback: int) -> int:
    try:
        value = int(env.get(name) or fallback)
        if not 1 <= value <= 3600:
            raise ValueError
    except ValueError:
        raise UserError("CONFIG", f"{name}: ожидается целое число от 1 до 3600.") from None
    return value


@dataclass(frozen=True)
class Config:
    token: str
    codex_bin: str
    model: str
    codex_timeout: int
    executable_path: Path
    user_data_dir: Path
    profile_directory: str
    headless: bool
    cdp_endpoint: str
    cooldown: int
    backend: str = "desktop"
    desktop_thread_id: str = ""
    desktop_timeout: int = 300
    admin_ids: frozenset[int] = frozenset()
    family_chat_id: int = 0
    timezone: str = "Europe/Moscow"
    child_name: str = "Ирэна"
    schedule_error_user_id: int = 189815350
    progress_timeout: int = 900
    api_timeout: int = 30
    photo_timeout: int = 300
    photo_user_ids: frozenset[int] = frozenset({5911631138})
    chores_child_id: int | None = None
    chores_morning_time: time = time(8)

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "Config":
        env = os.environ if env is None else env
        backend = env.get("CODEX_BACKEND") or "desktop"
        if backend not in {"desktop", "cli"}:
            raise UserError("CONFIG", "CODEX_BACKEND должен быть desktop или cli.")
        try:
            admin_ids = frozenset(
                int(value.strip())
                for value in (env.get("ADMIN_USER_IDS") or "").split(",")
                if value.strip()
            )
            photo_user_ids = frozenset(
                int(value.strip())
                for value in env.get("PHOTO_REVIEW_USER_IDS", "5911631138").split(",")
                if value.strip()
            )
            family_chat_id = int(env.get("FAMILY_CHAT_ID") or 0)
            schedule_error_user_id = int(env.get("SCHEDULE_ERROR_USER_ID") or 189815350)
            if any(value <= 0 for value in admin_ids | photo_user_ids):
                raise ValueError
            if schedule_error_user_id <= 0:
                raise ValueError
        except ValueError:
            raise UserError(
                "CONFIG",
                "ADMIN_USER_IDS, PHOTO_REVIEW_USER_IDS и SCHEDULE_ERROR_USER_ID: положительные ID; FAMILY_CHAT_ID: целое число.",
            ) from None
        try:
            raw_child_id = (env.get("CHORES_CHILD_ID") or "").strip()
            chores_child_id = int(raw_child_id) if raw_child_id else None
            if chores_child_id is not None and (
                chores_child_id <= 0 or chores_child_id in admin_ids
            ):
                raise ValueError
        except ValueError:
            raise UserError(
                "CONFIG", "CHORES_CHILD_ID должен быть положительным ID ребёнка."
            ) from None
        try:
            raw_morning = env.get("CHORES_MORNING_TIME") or "08:00"
            if not re.fullmatch(r"[0-9]{2}:[0-9]{2}", raw_morning):
                raise ValueError
            chores_morning_time = time.fromisoformat(raw_morning)
            if chores_morning_time >= time(18):
                raise ValueError
        except ValueError:
            raise UserError(
                "CONFIG", "CHORES_MORNING_TIME: ожидается время до 18:00 в формате ЧЧ:ММ."
            ) from None
        timezone = env.get("SCHEDULE_TIMEZONE") or "Europe/Moscow"
        try:
            ZoneInfo(timezone)
        except (ValueError, ZoneInfoNotFoundError):
            raise UserError("CONFIG", "Неизвестный часовой пояс SCHEDULE_TIMEZONE.") from None
        raw_headless = env.get("YANDEX_HEADLESS") or "true"
        if raw_headless not in {"true", "false"}:
            raise UserError("CONFIG", "YANDEX_HEADLESS должен быть true или false.")
        cdp_endpoint = env.get("YANDEX_CDP_ENDPOINT") or ""
        if cdp_endpoint and cdp_endpoint != "auto":
            try:
                url = urlsplit(cdp_endpoint)
                valid = (
                    url.scheme in {"http", "https", "ws", "wss"}
                    and url.hostname in {"localhost", "127.0.0.1", "::1"}
                    and not url.username
                    and not url.password
                )
                _ = url.port
            except ValueError:
                valid = False
            if not valid:
                raise UserError(
                    "CONFIG",
                    "YANDEX_CDP_ENDPOINT должен быть auto или локальным HTTP/WebSocket-адресом CDP.",
                )
        profile = env.get("YANDEX_PROFILE_DIRECTORY") or "Default"
        if not re.fullmatch(r"[\w .-]+", profile) or profile in {".", ".."}:
            raise UserError("CONFIG", "YANDEX_PROFILE_DIRECTORY: некорректное имя профиля.")
        return cls(
            token=env.get("TELEGRAM_BOT_TOKEN") or "",
            codex_bin=env.get("CODEX_BIN") or "codex",
            model=env.get("CODEX_MODEL") or "",
            codex_timeout=_seconds(env, "CODEX_TIMEOUT_SECONDS", 180),
            executable_path=Path(
                env.get("YANDEX_EXECUTABLE_PATH")
                or "/Applications/Yandex.app/Contents/MacOS/Yandex"
            )
            .expanduser()
            .resolve(),
            user_data_dir=Path(
                env.get("YANDEX_USER_DATA_DIR")
                or Path.home() / "Library/Application Support/Yandex/YandexBrowser"
            )
            .expanduser()
            .resolve(),
            profile_directory=profile,
            headless=raw_headless == "true",
            cdp_endpoint=cdp_endpoint,
            cooldown=_seconds(env, "REQUEST_COOLDOWN_SECONDS", 10),
            backend=backend,
            desktop_thread_id=env.get("CODEX_DESKTOP_THREAD_ID") or "",
            desktop_timeout=_seconds(env, "CODEX_DESKTOP_TIMEOUT_SECONDS", 300),
            admin_ids=admin_ids,
            family_chat_id=family_chat_id,
            timezone=timezone,
            child_name=env.get("CHILD_NAME") or "Ирэна",
            schedule_error_user_id=schedule_error_user_id,
            progress_timeout=_seconds(env, "CODEX_PROGRESS_TIMEOUT_SECONDS", 900),
            api_timeout=_seconds(env, "FOXFORD_API_TIMEOUT_SECONDS", 30),
            photo_timeout=_seconds(env, "PHOTO_REVIEW_TIMEOUT_SECONDS", 300),
            photo_user_ids=photo_user_ids,
            chores_child_id=chores_child_id,
            chores_morning_time=chores_morning_time,
        )

    def require_family_settings(self) -> None:
        if not self.admin_ids:
            raise UserError(
                "ADMINS",
                "Укажите ADMIN_USER_IDS в .env. Без списка администраторов бот недоступен.",
            )
        if self.family_chat_id >= 0:
            raise UserError(
                "FAMILY_CHAT", "Укажите отрицательный Bot API ID семейной группы в FAMILY_CHAT_ID."
            )

    def require_desktop_thread(self) -> None:
        try:
            uuid.UUID(self.desktop_thread_id)
        except ValueError:
            raise UserError(
                "DESKTOP_THREAD",
                "Укажите UUID тестового чата настольного Codex в CODEX_DESKTOP_THREAD_ID внутри .env.",
            ) from None

    def require_token(self) -> None:
        if not re.fullmatch(r"\d+:[A-Za-z0-9_-]+", self.token):
            raise UserError("TOKEN", "Заполните TELEGRAM_BOT_TOKEN в .env.")
