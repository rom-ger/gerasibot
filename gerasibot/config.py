import os
import re
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
DASHBOARD_URL = "https://foxford.ru/elementary/dashboard"
BUTTON_TEXT = "Посмотреть аккаунт Фоксфорд"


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

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "Config":
        env = os.environ if env is None else env
        backend = env.get("CODEX_BACKEND") or "desktop"
        if backend not in {"desktop", "cli"}:
            raise UserError("CONFIG", "CODEX_BACKEND должен быть desktop или cli.")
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
