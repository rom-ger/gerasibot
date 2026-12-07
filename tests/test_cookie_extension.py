import shutil
import subprocess
import unittest
from pathlib import Path


class CookieExtensionTests(unittest.TestCase):
    @unittest.skipUnless(
        shutil.which("node"), "Node нужен только для проверки браузерного расширения"
    )
    def test_worker_with_mock_browser_and_no_network(self):
        script = Path(__file__).with_name("cookie_extension_test.cjs")
        result = subprocess.run(
            [shutil.which("node"), str(script)], capture_output=True, text=True, timeout=10
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
