import asyncio
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from test_account import ACCOUNT, EVIDENCE

from gerasibot.codex import (
    assert_codex_login,
    check_tool_approvals,
    codex_args,
    codex_environment,
    inspect_account,
    run_process,
)
from gerasibot.config import ROOT, Config, UserError


class CodexTests(unittest.IsolatedAsyncioTestCase):
    def test_explicit_mcp_rejection_is_not_misreported_as_missing_browser_data(self):
        output = json.dumps(
            {
                "type": "item.completed",
                "item": {
                    "type": "mcp_tool_call",
                    "server": "foxford",
                    "tool": "foxford_open_dashboard",
                    "status": "failed",
                    "error": {
                        "message": "MCP tool call requires approval, but approval policy is never"
                    },
                },
            }
        ).encode()
        with self.assertRaises(UserError) as error:
            check_tool_approvals(output)
        self.assertEqual(error.exception.code, "CODEX_TOOL_APPROVAL")

    def test_successful_tool_result_is_not_treated_as_an_approval_failure(self):
        output = json.dumps(
            {
                "type": "item.completed",
                "item": {
                    "type": "mcp_tool_call",
                    "server": "foxford",
                    "tool": "foxford_open_dashboard",
                    "status": "completed",
                    "error": None,
                },
            }
        ).encode()
        check_tool_approvals(output)

    async def test_saved_chatgpt_auth_required(self):
        config = Config.from_env({})
        await assert_codex_login(
            config, execute=AsyncMock(return_value=(0, "Logged in using ChatGPT"))
        )
        with self.assertRaises(UserError) as error:
            await assert_codex_login(
                config, execute=AsyncMock(return_value=(0, "Logged in using an API key"))
            )
        self.assertEqual(error.exception.code, "CODEX_AUTH")

    async def test_result_validation_and_temporary_data_cleanup(self):
        directories = []

        async def run(_config, args):
            directory = Path(args[args.index("--cd") + 1])
            directories.append(directory)
            (directory / "answer.json").write_text(json.dumps(ACCOUNT))
            (directory / "evidence.json").write_text(json.dumps(EVIDENCE))
            return 0

        result = await inspect_account(Config.from_env({}), run=run)
        self.assertEqual(result, ACCOUNT)
        self.assertFalse(directories[0].exists())

    async def test_browser_error_survives_failed_codex_and_cleanup(self):
        directories = []

        async def run(_config, args):
            directory = Path(args[args.index("--cd") + 1])
            directories.append(directory)
            (directory / "evidence.json").write_text(
                json.dumps({"ok": False, "code": "BROWSER_BUSY", "message": "Закройте Яндекс."})
            )
            return 1

        with self.assertRaises(UserError) as error:
            await inspect_account(Config.from_env({}), run=run)
        self.assertEqual(error.exception.code, "BROWSER_BUSY")
        self.assertFalse(directories[0].exists())

    async def test_model_cannot_skip_browser_read(self):
        async def run(_config, args):
            directory = Path(args[args.index("--cd") + 1])
            (directory / "answer.json").write_text(json.dumps(ACCOUNT))
            return 0

        with self.assertRaises(UserError) as error:
            await inspect_account(Config.from_env({}), run=run)
        self.assertEqual(error.exception.code, "NO_BROWSER_EVIDENCE")

    async def test_cancelled_job_removes_temporary_data(self):
        directories = []

        async def run(_config, args):
            directories.append(Path(args[args.index("--cd") + 1]))
            raise asyncio.CancelledError

        with self.assertRaises(asyncio.CancelledError):
            await inspect_account(Config.from_env({}), run=run)
        self.assertFalse(directories[0].exists())

    async def test_timeout_stops_process_tree_without_starting_real_codex(self):
        process = AsyncMock()
        process.communicate.side_effect = TimeoutError
        with (
            patch("gerasibot.codex.asyncio.create_subprocess_exec", return_value=process),
            patch("gerasibot.codex._terminate_tree", new_callable=AsyncMock) as terminate,
        ):
            with self.assertRaises(UserError) as error:
                await run_process(Config.from_env({}), [])
            self.assertEqual(error.exception.code, "CODEX_TIMEOUT")
            terminate.assert_awaited_once_with(process)

    def test_secrets_are_not_forwarded(self):
        env = codex_environment(
            {
                "HOME": "/home/test",
                "CODEX_HOME": "/home/test/.codex",
                "TELEGRAM_BOT_TOKEN": "secret",
                "OPENAI_API_KEY": "secret",
                "CODEX_API_KEY": "secret",
            }
        )
        self.assertEqual(env, {"HOME": "/home/test", "CODEX_HOME": "/home/test/.codex"})

    def test_mcp_uses_same_python_even_with_temporary_working_directory(self):
        args = codex_args(Config.from_env({}), Path("/tmp/job with spaces"))
        self.assertIn(f"mcp_servers.foxford.command={json.dumps(sys.executable)}", args)
        self.assertIn(f"mcp_servers.foxford.args={json.dumps([str(ROOT / 'mcp_entry.py')])}", args)
        self.assertIn("features.shell_tool=false", args)
        self.assertIn("--ignore-user-config", args)
        self.assertIn(
            'mcp_servers.foxford.tools.foxford_open_dashboard.approval_mode="approve"', args
        )
        self.assertIn('approval_policy="never"', args)

    def test_shell_metacharacters_remain_literal_arguments(self):
        config = Config.from_env({"YANDEX_USER_DATA_DIR": "/tmp/test $profile/with spaces"})
        args = codex_args(config, Path("/tmp/job with spaces"))
        self.assertIn(
            f"mcp_servers.foxford.env.YANDEX_USER_DATA_DIR={json.dumps(str(config.user_data_dir))}",
            args,
        )
