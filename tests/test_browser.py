import tempfile
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from gerasibot.browser import (
    BrowserSession,
    _visible_texts,
    open_yandex,
    read_dashboard,
    resolve_cdp_endpoint,
)
from gerasibot.config import DASHBOARD_URL, Config, UserError


class BrowserTests(unittest.IsolatedAsyncioTestCase):
    async def test_auto_connects_to_main_browser_using_current_discovery_port(self):
        with tempfile.TemporaryDirectory() as temp:
            discovery = Path(temp) / "DevToolsActivePort"
            discovery.write_text("54138\n/devtools/browser/test-session\n")
            config = Config.from_env({"YANDEX_CDP_ENDPOINT": "auto", "YANDEX_USER_DATA_DIR": temp})
            context = object()
            browser = SimpleNamespace(contexts=[context], close=AsyncMock())
            browser_type = SimpleNamespace(
                connect_over_cdp=AsyncMock(return_value=browser),
                launch_persistent_context=AsyncMock(),
            )
            session = await open_yandex(config, browser_type)
            self.assertIs(session.context, context)
            browser_type.connect_over_cdp.assert_awaited_once_with(
                "ws://127.0.0.1:54138/devtools/browser/test-session", timeout=60_000
            )
            browser_type.launch_persistent_context.assert_not_awaited()
            await session.close()
            discovery.write_text("54139\n/devtools/browser/new-session\n")
            self.assertEqual(
                resolve_cdp_endpoint(config), "ws://127.0.0.1:54139/devtools/browser/new-session"
            )

    def test_auto_mode_requires_valid_local_discovery_file(self):
        with tempfile.TemporaryDirectory() as temp:
            config = Config.from_env({"YANDEX_CDP_ENDPOINT": "auto", "YANDEX_USER_DATA_DIR": temp})
            with self.assertRaises(UserError) as error:
                resolve_cdp_endpoint(config)
            self.assertEqual(error.exception.code, "BROWSER_CDP_DISABLED")
            for content in (
                "invalid",
                "70000\n/devtools/browser/id",
                "1234\n//evil.example/browser",
            ):
                (Path(temp) / "DevToolsActivePort").write_text(content)
                with self.assertRaises(UserError):
                    resolve_cdp_endpoint(config)

    async def test_only_visible_top_controls_are_used_for_profile_evidence(self):
        profile = SimpleNamespace(
            is_visible=AsyncMock(return_value=True),
            bounding_box=AsyncMock(return_value={"y": 90}),
            inner_text=AsyncMock(return_value="Тестовый ученик"),
        )
        teacher = SimpleNamespace(
            is_visible=AsyncMock(return_value=True),
            bounding_box=AsyncMock(return_value={"y": 600}),
            inner_text=AsyncMock(return_value="Тестовый учитель"),
        )
        hidden = SimpleNamespace(
            is_visible=AsyncMock(return_value=False),
            inner_text=AsyncMock(return_value="Скрытые данные"),
        )
        page = SimpleNamespace(
            locator=lambda _selector: SimpleNamespace(
                all=AsyncMock(return_value=[profile, teacher, hidden])
            )
        )
        text = await _visible_texts(page, "button", top_only=True)
        self.assertEqual(text, "Тестовый ученик")
        teacher.inner_text.assert_not_awaited()
        hidden.inner_text.assert_not_awaited()

    def mock_page(self, url=DASHBOARD_URL):
        page = AsyncMock()
        page.url = url
        page.goto.return_value = SimpleNamespace(status=200)
        page.get_by_text = lambda *_args: SimpleNamespace(
            first=SimpleNamespace(wait_for=AsyncMock())
        )
        page.locator = lambda *_args: SimpleNamespace(
            inner_text=AsyncMock(return_value="Тестовый ученик 4 класс")
        )
        page.title.return_value = "Фоксфорд"
        return page

    async def test_fixed_dashboard_and_cleanup(self):
        page = self.mock_page()
        close = AsyncMock()

        @asynccontextmanager
        async def session_factory(_config):
            try:
                yield BrowserSession(SimpleNamespace(new_page=AsyncMock(return_value=page)), close)
            finally:
                await close()

        with patch(
            "gerasibot.browser._visible_texts",
            new_callable=AsyncMock,
            return_value="Тестовый ученик 4 класс",
        ):
            result = await read_dashboard(Config.from_env({}), session_factory=session_factory)
        self.assertEqual(result["url"], DASHBOARD_URL)
        page.goto.assert_awaited_once_with(
            DASHBOARD_URL, wait_until="domcontentloaded", timeout=60_000
        )
        page.close.assert_awaited_once()
        close.assert_awaited_once()

    async def test_unrelated_redirect_rejected_and_page_closed(self):
        page = self.mock_page("https://foxford.ru.example.org/elementary/dashboard")

        @asynccontextmanager
        async def session_factory(_config):
            yield BrowserSession(
                SimpleNamespace(new_page=AsyncMock(return_value=page)), AsyncMock()
            )

        with self.assertRaises(UserError) as error:
            await read_dashboard(Config.from_env({}), session_factory=session_factory)
        self.assertEqual(error.exception.code, "SITE_REDIRECT")
        page.close.assert_awaited_once()

    async def test_http_403_is_reported_before_reading_any_account_data(self):
        page = self.mock_page()
        page.goto.return_value = SimpleNamespace(status=403)

        @asynccontextmanager
        async def session_factory(_config):
            yield BrowserSession(
                SimpleNamespace(new_page=AsyncMock(return_value=page)), AsyncMock()
            )

        with patch("gerasibot.browser._visible_texts", new_callable=AsyncMock) as read:
            with self.assertRaises(UserError) as error:
                await read_dashboard(Config.from_env({}), session_factory=session_factory)
            self.assertEqual(error.exception.code, "SITE_FORBIDDEN")
            read.assert_not_awaited()
        page.close.assert_awaited_once()

    async def test_other_http_errors_are_not_reported_as_missing_login(self):
        page = self.mock_page()
        page.goto.return_value = SimpleNamespace(status=503)

        @asynccontextmanager
        async def session_factory(_config):
            yield BrowserSession(
                SimpleNamespace(new_page=AsyncMock(return_value=page)), AsyncMock()
            )

        with self.assertRaises(UserError) as error:
            await read_dashboard(Config.from_env({}), session_factory=session_factory)
        self.assertEqual(error.exception.code, "SITE_HTTP")
        page.close.assert_awaited_once()

    async def test_cdp_reuses_context_and_disconnects_browser(self):
        context = object()
        browser = SimpleNamespace(contexts=[context], close=AsyncMock())
        browser_type = SimpleNamespace(
            connect_over_cdp=AsyncMock(return_value=browser), launch_persistent_context=AsyncMock()
        )
        config = Config.from_env({"YANDEX_CDP_ENDPOINT": "http://127.0.0.1:9222"})
        session = await open_yandex(config, browser_type)
        self.assertIs(session.context, context)
        await session.close()
        browser.close.assert_awaited_once()
        browser_type.launch_persistent_context.assert_not_awaited()

    async def test_busy_persistent_profile_returns_useful_error(self):
        with tempfile.TemporaryDirectory() as temp:
            executable = Path(temp) / "Yandex"
            executable.touch()
            config = Config.from_env(
                {"YANDEX_EXECUTABLE_PATH": str(executable), "YANDEX_USER_DATA_DIR": temp}
            )
            browser_type = SimpleNamespace(
                launch_persistent_context=AsyncMock(
                    side_effect=RuntimeError("ProcessSingleton: profile in use")
                )
            )
            with self.assertRaises(UserError) as error:
                await open_yandex(config, browser_type)
            self.assertEqual(error.exception.code, "BROWSER_BUSY")

    def test_remote_or_malformed_cdp_endpoint_rejected(self):
        for endpoint in (
            "http://remote.example.org:9222",
            "broken-url",
            "http://localhost:bad",
            "http://user:password@localhost:9222",
        ):
            with self.subTest(endpoint=endpoint), self.assertRaises(UserError) as error:
                Config.from_env({"YANDEX_CDP_ENDPOINT": endpoint})
            self.assertEqual(error.exception.code, "CONFIG")
