"""Start the installed browser normally; Playwright connects separately over CDP."""

import asyncio
import subprocess
from urllib.parse import urlsplit

import httpx

from .codex import codex_environment
from .config import DASHBOARD_URL, Config, UserError


def native_browser_args(config: Config) -> list[str]:
    url = urlsplit(config.cdp_endpoint)
    if url.scheme != "http" or not url.port:
        raise UserError(
            "CONFIG",
            "Для make browser-login задайте YANDEX_CDP_ENDPOINT=http://127.0.0.1:9222 в .env.",
        )
    return [
        str(config.executable_path),
        f"--user-data-dir={config.user_data_dir}",
        f"--profile-directory={config.profile_directory}",
        "--remote-debugging-address=127.0.0.1",
        f"--remote-debugging-port={url.port}",
        DASHBOARD_URL,
    ]


async def _cdp_ready(client: httpx.AsyncClient, endpoint: str) -> bool:
    try:
        response = await client.get(f"{endpoint.rstrip('/')}/json/version", timeout=1)
        return response.status_code == 200 and bool(response.json().get("webSocketDebuggerUrl"))
    except (httpx.HTTPError, ValueError, AttributeError):
        return False


def _spawn_browser(config: Config, args: list[str]) -> subprocess.Popen:
    # No Playwright launch flags, headless mode, or changes to navigator/user agent.
    return subprocess.Popen(
        args,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env=codex_environment(),
        start_new_session=True,
    )


async def open_login_browser(config: Config) -> bool:
    """Return True if already running. Leave the native browser open for the user."""
    args = native_browser_args(config)
    if not config.executable_path.is_file():
        raise UserError(
            "BROWSER_PATH", "Не найден Яндекс Браузер. Проверьте YANDEX_EXECUTABLE_PATH."
        )
    config.user_data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    async with httpx.AsyncClient(trust_env=False) as client:
        if await _cdp_ready(client, config.cdp_endpoint):
            return True
        try:
            process = await asyncio.to_thread(_spawn_browser, config, args)
        except OSError:
            raise UserError(
                "BROWSER_LAUNCH", "Не удалось запустить Яндекс. Проверьте путь к браузеру."
            ) from None
        deadline = asyncio.get_running_loop().time() + 30
        while asyncio.get_running_loop().time() < deadline:
            if await _cdp_ready(client, config.cdp_endpoint):
                return False
            if process.poll() is not None:
                break
            await asyncio.sleep(0.25)
    raise UserError(
        "BROWSER_CDP",
        "Яндекс не открыл порт CDP. Закройте окно отдельного профиля бота и повторите make browser-login. Обычный Яндекс с другим профилем можно оставить открытым.",
    )
