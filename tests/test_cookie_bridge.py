import asyncio
import json
import stat
import tempfile
import threading
import time
import unittest
from copy import deepcopy
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from gerasibot.config import UserError
from gerasibot.cookie_bridge import (
    MAX_BODY,
    TEMPLATE_DIR,
    BridgeSettings,
    CookieRefresh,
    FoxfordCookieStore,
    cookie_bridge,
    make_handler,
    setup_bridge,
    validate_snapshot,
)


def cookie(name="_fox_session", value="private-session", **overrides):
    return {
        "name": name,
        "value": value,
        "domain": ".foxford.ru",
        "path": "/",
        "secure": True,
        "hostOnly": False,
        "httpOnly": True,
        **overrides,
    }


def snapshot(cookies=None):
    return {"version": 1, "user_agent": "Yandex test agent", "cookies": cookies or [cookie()]}


class CookieStoreTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.directory = Path(self.temporary.name) / "private"
        self.store = FoxfordCookieStore(self.directory)

    def test_setup_is_private_idempotent_and_matches_manifest_key(self):
        extension = Path(self.temporary.name) / "extension"
        first = setup_bridge(self.directory, extension)
        second = setup_bridge(self.directory, extension)
        self.assertEqual(first, second)
        self.assertEqual(BridgeSettings.load(self.directory), first)
        self.assertNotIn(first.token, repr(first))
        self.assertRegex(first.extension_id, r"^[a-p]{32}$")
        manifest = json.loads((extension / "manifest.json").read_text())
        self.assertEqual(set(manifest["permissions"]), {"cookies", "alarms", "storage"})
        self.assertEqual(
            set(manifest["host_permissions"]), {"https://foxford.ru/*", "http://127.0.0.1/*"}
        )
        self.assertNotIn("tabs", manifest["permissions"])
        self.assertIn(first.token, (extension / "config.js").read_text())
        self.assertFalse((TEMPLATE_DIR / "config.js").exists())
        for path in [self.directory, extension]:
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o700)
        for path in [self.directory / "bridge.json", extension / "config.js"]:
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)

    def test_missing_and_invalid_settings_do_not_expose_details(self):
        self.directory.mkdir()
        path = self.directory / "bridge.json"
        for content in [None, "not-json", "[]", '{"token":"private-secret"}']:
            if content is not None:
                path.write_text(content)
            with self.assertRaises(UserError) as error:
                BridgeSettings.load(self.directory)
            self.assertEqual(error.exception.code, "COOKIE_CONFIG")
            self.assertNotIn("private-secret", str(error.exception))

    def test_http_only_cookies_and_csrf_form_headers_without_losing_metadata(self):
        self.store.save(snapshot([cookie(), cookie("_csrf_token", "csrf-value")]))
        headers = self.store.request_headers("https://foxford.ru/api/calendar")
        self.assertEqual(headers["Cookie"], "_fox_session=private-session; _csrf_token=csrf-value")
        self.assertEqual(headers["X-Csrf-Token"], "csrf-value")
        self.assertTrue(self.store.load()["cookies"][0]["httpOnly"])
        self.assertEqual(stat.S_IMODE(self.store.path.stat().st_mode), 0o600)

    def test_rejects_stale_missing_and_future_snapshots(self):
        with self.assertRaises(UserError) as error:
            self.store.load()
        self.assertEqual(error.exception.code, "COOKIE_UNAVAILABLE")
        with patch("gerasibot.cookie_bridge.time.time", return_value=1000):
            self.store.save(snapshot())
        for now in [999, 1181]:
            with self.subTest(now=now), self.assertRaises(UserError) as error:
                self.store.load(now=now)
            self.assertEqual(error.exception.code, "COOKIE_STALE")
        self.assertEqual(len(self.store.load(now=1180)["cookies"]), 1)

    def test_empty_snapshot_clears_previous_session_on_logout(self):
        self.store.save(snapshot())
        self.store.save({"version": 1, "user_agent": "Yandex test agent", "cookies": []})
        self.assertEqual(self.store.load()["cookies"], [])
        with self.assertRaises(UserError) as error:
            self.store.request_headers("https://foxford.ru/api/calendar")
        self.assertEqual(error.exception.code, "COOKIE_LOGIN")

    def test_domain_and_header_injection_are_rejected_without_overwriting_good_snapshot(self):
        self.store.save(snapshot())
        before = self.store.path.read_bytes()
        bad = [
            {"domain": "other.ru"},
            {"domain": "child.foxford.ru"},
            {"domain": {}},
            {"value": "session\r\nInjected: bad"},
            {"value": "session; injected=1"},
            {"name": "bad=name"},
            {"path": "api"},
            {"secure": "true"},
            {"expirationDate": float("nan")},
            {"expirationDate": 10**400},
            {"partitionKey": {"topLevelSite": "https://other.ru"}},
        ]
        for change in bad:
            with self.subTest(change=list(change)), self.assertRaises(ValueError):
                self.store.save(snapshot([cookie(**change)]))
            self.assertEqual(self.store.path.read_bytes(), before)
        with self.assertRaises(ValueError):
            validate_snapshot(snapshot([cookie(), cookie()]))

    def test_never_prepares_credentials_for_other_hosts_or_http(self):
        self.store.save(snapshot())
        for url in [
            "http://foxford.ru/api/calendar",
            "https://foxford.ru.evil.test/",
            "https://sub.foxford.ru/",
            "https://foxford.ru:8443/",
            "https://user@foxford.ru/",
            "https://other.ru/",
        ]:
            with self.subTest(url=url), self.assertRaises(ValueError):
                self.store.request_headers(url)

    def test_expired_and_unmatched_path_cookies_are_not_sent(self):
        now = time.time()
        self.store.save(
            snapshot(
                [
                    cookie(),
                    cookie("expired", "no", expirationDate=now - 1),
                    cookie("api", "yes", path="/api"),
                    cookie("page", "no", path="/apiary"),
                    cookie("trailing", "yes", path="/api/"),
                    cookie("slashes", "no", path="/api///"),
                ]
            )
        )
        headers = self.store.request_headers("https://foxford.ru/api/calendar", now=now + 1)
        self.assertEqual(headers["Cookie"], "trailing=yes; api=yes; _fox_session=private-session")

    def test_multiple_paths_preserve_cookie_order(self):
        self.store.save(snapshot([cookie(), cookie("_fox_session", "api-session", path="/api")]))
        header = self.store.request_headers("https://foxford.ru/api/calendar")["Cookie"]
        self.assertEqual(header, "_fox_session=api-session; _fox_session=private-session")

    def test_bridge_does_nothing_until_configured(self):
        with patch("gerasibot.cookie_bridge.ThreadingHTTPServer") as server:
            with cookie_bridge(self.directory):
                pass
        server.assert_not_called()


class CookieReceiverTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.store = FoxfordCookieStore(Path(self.temporary.name) / "private")
        self.settings = BridgeSettings("a" * 43, "a" * 32)
        self.refresh = CookieRefresh(timeout=2)
        self.server = ThreadingHTTPServer(
            ("127.0.0.1", 0), make_handler(self.settings, self.store, self.refresh)
        )
        self.thread = threading.Thread(
            target=lambda: self.server.serve_forever(poll_interval=0.01), daemon=True
        )
        self.thread.start()
        self.addCleanup(self.close_server)

    def close_server(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)

    def request(self, method="POST", path="/v1/cookies", body=None, **changes):
        headers = {
            "Origin": self.settings.origin,
            "Authorization": f"Bearer {self.settings.token}",
            "Content-Type": "application/json",
        }
        headers.update(changes)
        connection = HTTPConnection("127.0.0.1", self.server.server_port, timeout=2)
        try:
            connection.request(method, path, body=body, headers=headers)
            response = connection.getresponse()
            return response.status, dict(response.getheaders()), response.read()
        finally:
            connection.close()

    def test_authenticated_extension_can_send_http_only_snapshot(self):
        status, headers, body = self.request(body=json.dumps(snapshot()))
        self.assertEqual(status, 204)
        self.assertEqual(body, b"")
        self.assertEqual(headers["Access-Control-Allow-Origin"], self.settings.origin)
        self.assertEqual(self.store.load()["cookies"][0]["value"], "private-session")

    async def test_only_authenticated_matching_result_finishes_refresh_after_save(self):
        wait = asyncio.create_task(self.refresh.request())
        await asyncio.sleep(0)
        initial = json.dumps({**snapshot(), "can_refresh": True})
        self.assertEqual(self.request(body=initial, Authorization="Bearer bad")[0], 403)
        status, headers, body = await asyncio.to_thread(self.request, body=initial)
        self.assertEqual(status, 200)
        self.assertEqual(headers["Content-Type"], "application/json")
        command = json.loads(body)
        self.assertEqual(list(command), ["refresh_id"])
        self.assertRegex(command["refresh_id"], r"^[a-f0-9]{32}$")
        self.assertEqual(self.request(body=initial)[0], 204)
        ack = {**snapshot([cookie(value="refreshed")]), **command, "refresh_ok": True}
        for change in ({"refresh_id": "wrong"}, {"refresh_ok": 1}, {"cookies": [{}]}):
            self.assertEqual(self.request(body=json.dumps({**ack, **change}))[0], 400)
        await asyncio.sleep(0)
        self.assertFalse(wait.done())
        self.assertEqual(self.store.load()["cookies"][0]["value"], "private-session")
        self.assertEqual(self.request(body=json.dumps(ack))[0], 204)
        self.assertTrue(await wait)
        self.assertEqual(self.store.load()["cookies"][0]["value"], "refreshed")
        self.assertEqual(self.request(body=json.dumps(ack))[0], 400)

    async def test_timeout_cancel_legacy_and_failed_refresh_do_not_leave_commands(self):
        initial = json.dumps({**snapshot(), "can_refresh": True})
        self.assertFalse(await CookieRefresh(timeout=0).request())
        self.assertEqual(self.request(body=initial)[0], 204)
        wait = asyncio.create_task(self.refresh.request())
        await asyncio.sleep(0)
        old = json.loads(self.request(body=initial)[2])
        wait.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await wait
        wait = asyncio.create_task(self.refresh.request())
        await asyncio.sleep(0)
        new = json.loads(self.request(body=initial)[2])
        self.assertNotEqual(old, new)
        late = {**snapshot(), **old, "refresh_ok": True}
        self.assertEqual(self.request(body=json.dumps(late))[0], 400)
        failure = {**snapshot(), **new, "refresh_ok": False}
        self.assertEqual(self.request(body=json.dumps(failure))[0], 204)
        self.assertFalse(await wait)
        wait = asyncio.create_task(self.refresh.request())
        await asyncio.sleep(0)
        self.assertEqual(self.request(body=json.dumps(snapshot()))[0], 204)
        self.assertFalse(await wait)

    def test_website_wrong_extension_wrong_token_and_wrong_host_cannot_write(self):
        changes = [
            {"Origin": "https://foxford.ru"},
            {"Origin": "chrome-extension://" + "b" * 32},
            {"Origin": "null"},
            {"Origin": ""},
            {"Authorization": "Bearer wrong"},
            {"Host": "evil.test"},
        ]
        for change in changes:
            with self.subTest(change=change):
                status, _, _ = self.request(body=json.dumps(snapshot()), **change)
                self.assertEqual(status, 403)
                self.assertFalse(self.store.path.exists())

    def test_preflight_only_accepts_paired_extension_and_expected_headers(self):
        params = {
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "authorization,content-type",
        }
        status, headers, _ = self.request("OPTIONS", **params)
        self.assertEqual(status, 204)
        self.assertNotIn("*", headers["Access-Control-Allow-Origin"])
        params["Origin"] = "https://other.test"
        self.assertEqual(self.request("OPTIONS", **params)[0], 403)
        params["Origin"] = self.settings.origin
        params["Access-Control-Request-Headers"] = "authorization,other"
        self.assertEqual(self.request("OPTIONS", **params)[0], 403)

    def test_invalid_requests_never_persist_values_or_echo_secrets(self):
        cases = [
            {"body": "not-json"},
            {"body": json.dumps({"version": 1, "user_agent": "bad\r\nsecret", "cookies": []})},
            {"body": json.dumps(snapshot([cookie(domain="other.test")]))},
            {"body": "x" * (MAX_BODY + 1)},
            {"body": "{}", "Content-Type": "text/plain"},
            {"path": "/other", "body": json.dumps(snapshot())},
        ]
        for case in cases:
            with self.subTest(case=list(case)):
                status, _, body = self.request(**deepcopy(case))
                self.assertGreaterEqual(status, 400)
                self.assertEqual(body, b"")
                self.assertFalse(self.store.path.exists())
