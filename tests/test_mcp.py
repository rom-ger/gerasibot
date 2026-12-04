import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from test_account import EVIDENCE

from gerasibot.config import UserError
from gerasibot.foxford_mcp import foxford_open_dashboard, mcp


class McpTests(unittest.IsolatedAsyncioTestCase):
    async def test_only_fixed_dashboard_tool_is_exposed(self):
        tools = await mcp.list_tools()
        self.assertEqual([tool.name for tool in tools], ["foxford_open_dashboard"])
        self.assertFalse(tools[0].inputSchema.get("properties"))
        self.assertTrue(tools[0].annotations.readOnlyHint)
        self.assertFalse(tools[0].annotations.destructiveHint)
        self.assertTrue(tools[0].annotations.openWorldHint)

    async def test_browser_read_is_recorded_with_private_permissions(self):
        with tempfile.TemporaryDirectory() as temp:
            evidence_path = Path(temp) / "evidence.json"
            with (
                patch.dict(os.environ, {"FOXFORD_EVIDENCE_PATH": str(evidence_path)}),
                patch(
                    "gerasibot.foxford_mcp.read_dashboard",
                    new_callable=AsyncMock,
                    return_value=EVIDENCE["snapshot"],
                ),
            ):
                result = await foxford_open_dashboard()
            self.assertFalse(result.isError)
            self.assertEqual(json.loads(evidence_path.read_text()), EVIDENCE)
            self.assertEqual(evidence_path.stat().st_mode & 0o777, 0o600)

    async def test_browser_error_is_preserved_in_tool_result(self):
        with tempfile.TemporaryDirectory() as temp:
            evidence_path = Path(temp) / "evidence.json"
            with (
                patch.dict(os.environ, {"FOXFORD_EVIDENCE_PATH": str(evidence_path)}),
                patch(
                    "gerasibot.foxford_mcp.read_dashboard",
                    new_callable=AsyncMock,
                    side_effect=UserError("BROWSER_BUSY", "Закройте Яндекс."),
                ),
            ):
                result = await foxford_open_dashboard()
            self.assertTrue(result.isError)
            self.assertEqual(json.loads(result.content[0].text)["code"], "BROWSER_BUSY")
