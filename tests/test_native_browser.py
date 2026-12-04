import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from gerasibot.config import DASHBOARD_URL, Config, UserError
from gerasibot.native_browser import native_browser_args, open_login_browser


class NativeBrowserTests(unittest.IsolatedAsyncioTestCase):
    def test_native_command_has_separate_profile_and_no_automation_launch_flags(self):
        config = Config.from_env(
            {
                "YANDEX_CDP_ENDPOINT": "http://127.0.0.1:9222",
                "YANDEX_USER_DATA_DIR": "/tmp/bot profile $literal",
            }
        )
        args = native_browser_args(config)
        self.assertIn(f"--user-data-dir={config.user_data_dir}", args)
        self.assertIn("--remote-debugging-address=127.0.0.1", args)
        self.assertIn("--remote-debugging-port=9222", args)
        self.assertEqual(args[-1], DASHBOARD_URL)
        self.assertFalse(any("automation" in arg or "headless" in arg for arg in args))

    async def test_existing_cdp_browser_is_not_launched_or_closed(self):
        with tempfile.TemporaryDirectory() as temp:
            executable = Path(temp) / "Yandex"
            executable.touch()
            config = Config.from_env(
                {
                    "YANDEX_EXECUTABLE_PATH": str(executable),
                    "YANDEX_USER_DATA_DIR": str(Path(temp) / "profile"),
                    "YANDEX_CDP_ENDPOINT": "http://127.0.0.1:9222",
                }
            )
            with (
                patch(
                    "gerasibot.native_browser._cdp_ready", new_callable=AsyncMock, return_value=True
                ),
                patch("gerasibot.native_browser._spawn_browser") as spawn,
            ):
                self.assertTrue(await open_login_browser(config))
                spawn.assert_not_called()

    async def test_native_login_starts_browser_and_returns_when_cdp_is_ready(self):
        with tempfile.TemporaryDirectory() as temp:
            executable = Path(temp) / "Yandex"
            executable.touch()
            config = Config.from_env(
                {
                    "YANDEX_EXECUTABLE_PATH": str(executable),
                    "YANDEX_USER_DATA_DIR": str(Path(temp) / "profile"),
                    "YANDEX_CDP_ENDPOINT": "http://127.0.0.1:9222",
                }
            )
            with (
                patch(
                    "gerasibot.native_browser._cdp_ready",
                    new_callable=AsyncMock,
                    side_effect=[False, True],
                ),
                patch("gerasibot.native_browser._spawn_browser") as spawn,
            ):
                self.assertFalse(await open_login_browser(config))
                spawn.assert_called_once()
                spawn.return_value.terminate.assert_not_called()
                self.assertTrue(config.user_data_dir.is_dir())

    def test_login_requires_explicit_cdp_port(self):
        with self.assertRaises(UserError) as error:
            native_browser_args(Config.from_env({}))
        self.assertEqual(error.exception.code, "CONFIG")
