import asyncio
import re
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from urllib.parse import urlsplit

from playwright.async_api import BrowserContext, BrowserType, Page, async_playwright
from playwright.async_api import TimeoutError as PlaywrightTimeout

from .config import DASHBOARD_URL, Config, UserError


@dataclass
class BrowserSession:
    context: BrowserContext
    # CDP sessions disconnect from the user's browser instead of closing its context.
    close: Callable[[], Awaitable[None]]


def resolve_cdp_endpoint(config: Config) -> str:
    if config.cdp_endpoint != "auto":
        return config.cdp_endpoint
    try:
        lines = (
            (config.user_data_dir / "DevToolsActivePort").read_text(encoding="utf-8").splitlines()
        )
        port = int(lines[0])
        if not 1 <= port <= 65535 or not re.fullmatch(
            r"/devtools/browser/[A-Za-z0-9_-]+", lines[1]
        ):
            raise ValueError
    except (OSError, ValueError, IndexError):
        raise UserError(
            "BROWSER_CDP_DISABLED",
            "Не найден адрес основной сессии Яндекса. Откройте browser://inspect/#remote-debugging в нужном браузере и включите Allow remote debugging for this browser instance. Проверьте YANDEX_USER_DATA_DIR.",
        ) from None
    # The browser's consent-based server has no /json/version HTTP endpoint.
    return f"ws://127.0.0.1:{port}{lines[1]}"


async def open_yandex(config: Config, browser_type: BrowserType) -> BrowserSession:
    if config.cdp_endpoint:
        endpoint = resolve_cdp_endpoint(config)
        try:
            browser = await browser_type.connect_over_cdp(
                endpoint, timeout=60_000 if config.cdp_endpoint == "auto" else 15_000
            )
        except Exception:
            raise UserError(
                "BROWSER_CDP",
                "Не удалось подключиться к Яндексу через CDP. Оставьте браузер открытым и разрешите запрос подключения, если он появился. Проверьте настройки через make browser-login.",
            ) from None
        if not browser.contexts:
            await browser.close()
            raise UserError("BROWSER_CDP", "В Яндекс Браузере нет доступного контекста.")
        return BrowserSession(browser.contexts[0], browser.close)
    if not config.executable_path.is_file() or not config.user_data_dir.is_dir():
        raise UserError(
            "BROWSER_PATH",
            "Не найден Яндекс Браузер или папка профиля. Проверьте YANDEX_EXECUTABLE_PATH и YANDEX_USER_DATA_DIR в .env.",
        )
    try:
        context = await browser_type.launch_persistent_context(
            str(config.user_data_dir),
            executable_path=str(config.executable_path),
            headless=config.headless,
            args=[f"--profile-directory={config.profile_directory}"],
            viewport={"width": 1440, "height": 1000},
            timeout=30_000,
            accept_downloads=False,
        )
        return BrowserSession(context, context.close)
    except Exception as error:
        if re.search(
            r"ProcessSingleton|SingletonLock|profile.*in use|already running|Opening in existing browser session",
            str(error),
            re.I,
        ):
            raise UserError(
                "BROWSER_BUSY",
                "Профиль Яндекса уже используется. Полностью завершите Яндекс Браузер (⌘Q) и повторите запрос либо настройте YANDEX_CDP_ENDPOINT.",
            ) from None
        raise UserError(
            "BROWSER_LAUNCH",
            "Яндекс Браузер не запустился. Полностью закройте его (⌘Q), проверьте профиль и попробуйте YANDEX_HEADLESS=false.",
        ) from None


@asynccontextmanager
async def yandex_session(config: Config) -> AsyncIterator[BrowserSession]:
    async with async_playwright() as playwright:
        session = await open_yandex(config, playwright.chromium)
        try:
            yield session
        finally:
            with suppress(Exception):
                await session.close()


async def _visible_texts(page: Page, selector: str, *, top_only: bool = False) -> str:
    elements = await page.locator(selector).all()

    async def read(element) -> str:
        try:
            if not await element.is_visible():
                return ""
            if top_only:
                box = await element.bounding_box()
                if not box or not 0 <= box["y"] < 350:
                    return ""
            text = (await element.inner_text(timeout=2_000)).strip()
            return text or (await element.get_attribute("aria-label") or "")
        except Exception:
            return ""

    # Bound page work and concurrency; only visible text, no JS evaluation or hidden state.
    texts = []
    for offset in range(0, min(len(elements), 300), 20):
        texts.extend(await asyncio.gather(*(read(el) for el in elements[offset : offset + 20])))
    return "\n".join(text for text in texts if text)[:8_000]


async def read_dashboard(config: Config, *, session_factory=yandex_session) -> dict:
    async with session_factory(config) as session:
        page = None
        try:
            page = await session.context.new_page()
            response = await page.goto(DASHBOARD_URL, wait_until="domcontentloaded", timeout=60_000)
            if response is not None and response.status == 403:
                raise UserError(
                    "SITE_FORBIDDEN",
                    "Фоксфорд запретил доступ к странице (HTTP 403). Это не отсутствие входа. Проверьте сайт вручную в отдельном Яндексе, открытом через make browser-login. Если ошибка остаётся, обратитесь в поддержку Фоксфорда.",
                )
            if response is not None and response.status >= 400:
                raise UserError(
                    "SITE_HTTP",
                    f"Фоксфорд вернул HTTP {response.status}. Проверить аккаунт сейчас невозможно.",
                )
            # Wait for the SPA's account area or login form, then read the rendered page.
            with suppress(PlaywrightTimeout):
                await page.get_by_text(
                    re.compile(r"\d+\s*класс|Войти в Фоксфорд|Войти другим способом")
                ).first.wait_for(timeout=15_000)
            with suppress(PlaywrightTimeout):
                await page.wait_for_load_state("networkidle", timeout=5_000)
            url = urlsplit(page.url)
            if url.scheme != "https" or not (
                url.hostname == "foxford.ru" or (url.hostname or "").endswith(".foxford.ru")
            ):
                raise UserError(
                    "SITE_REDIRECT",
                    "Фоксфорд перенаправил на другой сайт. Проверьте авторизацию вручную.",
                )
            return {
                "url": page.url,
                "checked_at": datetime.now(UTC).isoformat(),
                "title": await page.title(),
                "header_text": await _visible_texts(page, 'header, [role="banner"], nav'),
                "top_controls": await _visible_texts(
                    page, 'button, a, [role="button"]', top_only=True
                ),
                "top_area_text": await _visible_texts(
                    page,
                    "xpath=//body//*[not(self::script or self::style or self::noscript) and text()[normalize-space()]]",
                    top_only=True,
                ),
                "visible_text": (await page.locator("body").inner_text(timeout=10_000))[:18_000],
            }
        except UserError:
            raise
        except Exception:
            raise UserError(
                "SITE_READ",
                "Не удалось прочитать страницу Фоксфорда. Проверьте доступность сайта и вход в выбранном профиле Яндекса.",
            ) from None
        finally:
            if page is not None:
                with suppress(Exception):
                    await page.close()
