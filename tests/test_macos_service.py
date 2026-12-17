import plistlib
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, call, patch

from macos_service import LABEL, main, service_config


class MacOSServiceTests(unittest.TestCase):
    def test_service_restarts_and_keeps_paths_with_spaces(self):
        root = Path("/Users/example/My Bot & Family")
        config = service_config(root, "/Users/example/bin/uv", "/custom/bin:/usr/bin")
        restored = plistlib.loads(plistlib.dumps(config))
        self.assertTrue(restored["RunAtLoad"])
        self.assertTrue(restored["KeepAlive"])
        self.assertEqual(restored["ThrottleInterval"], 30)
        self.assertEqual(restored["WorkingDirectory"], str(root))
        self.assertEqual(restored["ProgramArguments"][-1], str(root / "start.py"))
        self.assertEqual(restored["EnvironmentVariables"], {"PATH": "/custom/bin:/usr/bin"})
        self.assertEqual(restored["StandardErrorPath"], str(root / ".local/bot.log"))
        self.assertEqual(restored["Umask"], 0o077)

    def test_install_writes_plist_and_loads_it_without_running_bot_directly(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            root = home / "My Bot & Family"
            root.mkdir()
            (root / ".env").write_text("TELEGRAM_BOT_TOKEN=secret-test-value\n")
            destination = home / "Library/LaunchAgents" / f"{LABEL}.plist"
            with (
                patch("macos_service.ROOT", root),
                patch("macos_service.Path.home", return_value=home),
                patch("macos_service.sys.platform", "darwin"),
                patch("macos_service.sys.argv", ["macos_service.py", "install"]),
                patch("macos_service.os.getuid", return_value=501),
                patch("macos_service.shutil.which", return_value="/custom/bin/uv"),
                patch("macos_service.launchctl", return_value=Mock(returncode=1)) as control,
                patch("builtins.print"),
            ):
                main()
            config = plistlib.loads(destination.read_bytes())
            self.assertNotIn(b"secret-test-value", destination.read_bytes())
            self.assertEqual(config["WorkingDirectory"], str(root))
            self.assertEqual(config["ProgramArguments"][-1], str(root / "start.py"))
            self.assertEqual(destination.stat().st_mode & 0o777, 0o600)
            control.assert_has_calls(
                [
                    call("enable", f"gui/501/{LABEL}"),
                    call("print", f"gui/501/{LABEL}", check=False, quiet=True),
                    call("bootstrap", "gui/501", str(destination)),
                ]
            )

    def test_stop_disables_restart_before_unloading(self):
        with (
            patch("macos_service.sys.platform", "darwin"),
            patch("macos_service.sys.argv", ["macos_service.py", "stop"]),
            patch("macos_service.os.getuid", return_value=501),
            patch("macos_service.launchctl", return_value=Mock(returncode=0)) as control,
            patch("builtins.print"),
        ):
            main()
        self.assertEqual(
            control.call_args_list,
            [
                call("disable", f"gui/501/{LABEL}"),
                call("print", f"gui/501/{LABEL}", check=False, quiet=True),
                call("bootout", f"gui/501/{LABEL}"),
            ],
        )
