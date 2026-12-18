"""Local-only extension receiver. No Telegram or Codex access is needed here."""

import argparse
import asyncio
import base64
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import shutil
import tempfile
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

from .config import ROOT, UserError

logger = logging.getLogger(__name__)
BRIDGE_DIR = ROOT / ".local/foxford-cookies"
EXTENSION_DIR = ROOT / ".local/foxford-cookie-extension"
TEMPLATE_DIR = ROOT / "browser-extension/foxford-cookies"
DEFAULT_PORT = 8767
MAX_BODY = 256 * 1024
MAX_AGE = 180
COOKIE_NAME = re.compile(r"[!#$%&'*+\-.^_`|~0-9A-Za-z]+\Z")


def _private_directory(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.chmod(0o700)


def _write_private(path: Path, content: str) -> None:
    _private_directory(path.parent)
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=".write-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            file.write(content)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


@dataclass(frozen=True)
class BridgeSettings:
    token: str = field(repr=False)
    extension_id: str
    port: int = DEFAULT_PORT

    @property
    def origin(self) -> str:
        return f"chrome-extension://{self.extension_id}"

    @classmethod
    def load(cls, directory: Path = BRIDGE_DIR) -> "BridgeSettings":
        try:
            raw = json.loads((directory / "bridge.json").read_text())
            if (
                not isinstance(raw, dict)
                or not isinstance(raw.get("token"), str)
                or not re.fullmatch(r"[A-Za-z0-9_-]{43,128}", raw["token"])
                or not isinstance(raw.get("extension_id"), str)
                or not re.fullmatch(r"[a-p]{32}", raw["extension_id"])
                or type(raw.get("port")) is not int
                or not 1024 <= raw["port"] <= 65535
            ):
                raise ValueError
            return cls(raw["token"], raw["extension_id"], raw["port"])
        except (OSError, ValueError, TypeError):
            raise UserError(
                "COOKIE_CONFIG", "Настройте мост cookies командой make cookies-setup."
            ) from None


def setup_bridge(
    directory: Path = BRIDGE_DIR, extension: Path = EXTENSION_DIR, *, port: int | None = None
) -> BridgeSettings:
    """Idempotently build a private extension; never bake credentials into Git sources."""
    manifest = json.loads((TEMPLATE_DIR / "manifest.json").read_text())
    digest = hashlib.sha256(base64.b64decode(manifest["key"])).hexdigest()[:32]
    extension_id = "".join(chr(ord("a") + int(char, 16)) for char in digest)
    if (directory / "bridge.json").exists():
        previous = BridgeSettings.load(directory)
        token = previous.token
        port = previous.port if port is None else port
    else:
        token = secrets.token_urlsafe(32)
        port = DEFAULT_PORT if port is None else port
    if type(port) is not int or not 1024 <= port <= 65535:
        raise UserError("COOKIE_CONFIG", "Порт моста должен быть от 1024 до 65535.")
    settings = BridgeSettings(token, extension_id, port)
    _write_private(
        directory / "bridge.json",
        json.dumps({"token": token, "extension_id": extension_id, "port": port}) + "\n",
    )
    _private_directory(extension)
    for source in TEMPLATE_DIR.iterdir():
        if source.is_file():
            shutil.copyfile(source, extension / source.name)
            (extension / source.name).chmod(0o600)
    _write_private(
        extension / "config.js",
        "const BRIDGE_CONFIG = Object.freeze("
        + json.dumps({"url": f"http://127.0.0.1:{port}/v1/cookies", "token": token})
        + ");\n",
    )
    return settings


def _header_value(value: object, limit: int) -> bool:
    return (
        isinstance(value, str)
        and len(value) <= limit
        and all(32 <= ord(char) <= 126 for char in value)
    )


def validate_snapshot(payload: object) -> dict:
    if (
        not isinstance(payload, dict)
        or type(payload.get("version")) is not int
        or payload["version"] != 1
    ):
        raise ValueError("Invalid snapshot")
    agent = payload.get("user_agent")
    cookies = payload.get("cookies")
    if not _header_value(agent, 1024) or not agent or not isinstance(cookies, list):
        raise ValueError("Invalid snapshot")
    if len(cookies) > 500:
        raise ValueError("Too many cookies")
    cleaned = []
    identities = set()
    for item in cookies:
        if not isinstance(item, dict):
            raise ValueError("Invalid cookie")
        name, value, domain, path = (item.get(k) for k in ("name", "value", "domain", "path"))
        if (
            not isinstance(name, str)
            or not COOKIE_NAME.fullmatch(name)
            or len(name) > 256
            or not _header_value(value, 16 * 1024)
            or ";" in value
            or not isinstance(domain, str)
            or domain not in {"foxford.ru", ".foxford.ru"}
            or not _header_value(path, 2048)
            or not path.startswith("/")
            or type(item.get("secure")) is not bool
            or type(item.get("hostOnly")) is not bool
            or type(item.get("httpOnly")) is not bool
            or item.get("partitionKey") is not None
        ):
            raise ValueError("Invalid cookie")
        expiry = item.get("expirationDate")
        if expiry is not None and (type(expiry) not in {int, float} or not 0 <= expiry <= 1e12):
            raise ValueError("Invalid expiration")
        identity = (name, domain, path)
        if identity in identities:
            raise ValueError("Duplicate cookie")
        identities.add(identity)
        cleaned.append(
            {
                "name": name,
                "value": value,
                "domain": domain,
                "path": path,
                "secure": item["secure"],
                "hostOnly": item["hostOnly"],
                "httpOnly": item["httpOnly"],
                "expirationDate": expiry,
            }
        )
    return {"version": 1, "user_agent": agent, "cookies": cleaned}


class FoxfordCookieStore:
    def __init__(self, directory: Path = BRIDGE_DIR):
        self.path = directory / "cookies.json"

    def save(self, payload: object) -> None:
        snapshot = validate_snapshot(payload)
        snapshot["received_at"] = time.time()
        _write_private(self.path, json.dumps(snapshot, ensure_ascii=False) + "\n")

    def load(self, *, max_age: int = MAX_AGE, now: float | None = None) -> dict:
        now = time.time() if now is None else now
        try:
            raw = json.loads(self.path.read_text())
            snapshot = validate_snapshot(raw)
            received = raw["received_at"]
            if type(received) not in {int, float} or not 0 <= received <= 1e12:
                raise ValueError
        except (OSError, ValueError, KeyError, TypeError):
            raise UserError(
                "COOKIE_UNAVAILABLE",
                "Cookies ещё не получены. Откройте Яндекс Браузер с расширением ГерасиБота.",
            ) from None
        if not 0 <= now - received <= max_age:
            raise UserError(
                "COOKIE_STALE",
                "Cookies давно не обновлялись. Откройте Яндекс Браузер и проверьте расширение ГерасиБота.",
            )
        snapshot["received_at"] = received
        return snapshot

    def request_headers(self, url: str, *, now: float | None = None) -> dict[str, str]:
        # Refuse to prepare credentials for any other host, port or transport.
        parsed = urlsplit(url)
        if (
            parsed.scheme != "https"
            or parsed.hostname != "foxford.ru"
            or parsed.port not in {None, 443}
            or parsed.username is not None
            or parsed.password is not None
        ):
            raise ValueError("Cookies are restricted to https://foxford.ru")
        now = time.time() if now is None else now
        snapshot = self.load(now=now)
        path = parsed.path or "/"
        cookies = sorted(snapshot["cookies"], key=lambda cookie: -len(cookie["path"]))
        matching = [
            cookie
            for cookie in cookies
            if (cookie["expirationDate"] is None or cookie["expirationDate"] > now)
            and (
                path == cookie["path"]
                or (
                    path.startswith(cookie["path"])
                    and (
                        cookie["path"].endswith("/") or path[len(cookie["path"]) :].startswith("/")
                    )
                )
            )
        ]
        if not any(
            cookie["name"] in {"_fox_session", "remember_user_token"} for cookie in matching
        ):
            raise UserError("COOKIE_LOGIN", "Войдите в Фоксфорд в Яндекс Браузере.")
        headers = {
            "Cookie": "; ".join(f"{cookie['name']}={cookie['value']}" for cookie in matching),
            "User-Agent": snapshot["user_agent"],
            "Accept": "application/json, text/plain, */*",
            "Referer": "https://foxford.ru/elementary/dashboard/calendar",
            "X-Referer": "https://foxford.ru/elementary/dashboard/calendar",
            "X-Requested-With": "XMLHttpRequest",
        }
        csrf = next(
            (cookie["value"] for cookie in matching if cookie["name"] == "_csrf_token"), None
        )
        if csrf:
            headers["X-Csrf-Token"] = csrf
        return headers


class CookieRefresh:
    """One outstanding request, shared by the API event loop and bridge threads."""

    def __init__(self, *, timeout: float = 65):
        self._timeout = timeout
        self._lock = threading.Lock()
        self._pending: asyncio.Future[bool] | None = None
        self._identifier = None
        self._issued = False
        self._connected = False

    async def request(self) -> bool:
        # FoxfordAPI serializes requests, including the wait and retry.
        pending = asyncio.get_running_loop().create_future()
        with self._lock:
            if self._pending is not None:
                return False
            self._pending = pending
            self._identifier = secrets.token_hex(16)
            self._issued = False
        try:
            return await asyncio.wait_for(pending, self._timeout)
        except TimeoutError:
            return False
        finally:
            with self._lock:
                self._pending = None
                self._identifier = None

    def receive(self, store: FoxfordCookieStore, payload: dict) -> str | None:
        with self._lock:
            pending = self._pending
            result = "refresh_id" in payload or "refresh_ok" in payload
            if result and (
                not self._issued
                or not self._identifier
                or payload.get("refresh_id") != self._identifier
                or type(payload.get("refresh_ok")) is not bool
            ):
                raise ValueError("Unexpected refresh result")
            # Persist the validated snapshot before waking the API client.
            store.save(payload)
            if not self._connected and payload.get("can_refresh") is True:
                self._connected = True
                logger.info("Подключено расширение Фоксфорда с поддержкой обновления при 403.")
            if pending is None or not self._identifier:
                return None
            if not result:
                if self._issued:
                    return None
                if payload.get("can_refresh") is True:
                    self._issued = True
                    return self._identifier
                # Older extensions only synchronize cookies. Fail without waiting.
            self._identifier = None

            def finish():
                if not pending.done():
                    pending.set_result(payload.get("refresh_ok", False))

            pending.get_loop().call_soon_threadsafe(finish)
            return None


def make_handler(settings: BridgeSettings, store: FoxfordCookieStore, refresh: CookieRefresh):
    class Handler(BaseHTTPRequestHandler):
        # Do not log request headers, paths, or exception details.
        def log_message(self, *_args) -> None:
            pass

        def setup(self) -> None:
            super().setup()
            self.connection.settimeout(5)

        def reply(self, status: int, *, cors: bool = False, body: bytes = b"") -> None:
            self.send_response(status)
            self.send_header("Content-Length", str(len(body)))
            if body:
                self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            if cors:
                self.send_header("Access-Control-Allow-Origin", settings.origin)
                self.send_header("Vary", "Origin")
                self.send_header("Access-Control-Allow-Methods", "POST")
                self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type")
                # Compatibility with browsers using Private Network Access preflight.
                self.send_header("Access-Control-Allow-Private-Network", "true")
            self.end_headers()
            if body:
                self.wfile.write(body)
            self.close_connection = True

        def trusted_origin(self) -> bool:
            return (
                self.headers.get("Host") == f"127.0.0.1:{self.server.server_port}"
                and self.headers.get("Origin") == settings.origin
            )

        def do_OPTIONS(self) -> None:
            valid = (
                self.path == "/v1/cookies"
                and self.trusted_origin()
                and self.headers.get("Access-Control-Request-Method") == "POST"
                and {
                    header.strip().lower()
                    for header in self.headers.get("Access-Control-Request-Headers", "").split(",")
                    if header.strip()
                }
                <= {"authorization", "content-type"}
            )
            self.reply(204 if valid else 403, cors=valid)

        def do_POST(self) -> None:
            if not self.trusted_origin():
                self.reply(403)
                return
            authorization = self.headers.get("Authorization", "")
            if not authorization.isascii() or not hmac.compare_digest(
                authorization, f"Bearer {settings.token}"
            ):
                self.reply(403, cors=True)
                return
            if self.path != "/v1/cookies":
                self.reply(404, cors=True)
                return
            if self.headers.get("Content-Type", "").split(";")[0].strip() != "application/json":
                self.reply(415, cors=True)
                return
            if self.headers.get("Transfer-Encoding"):
                self.reply(400, cors=True)
                return
            try:
                length = int(self.headers.get("Content-Length", ""))
            except ValueError:
                self.reply(411, cors=True)
                return
            if not 0 < length <= MAX_BODY:
                self.reply(413, cors=True)
                return
            try:
                body = self.rfile.read(length)
                if len(body) != length:
                    raise ValueError
                payload = json.loads(body)
                if not isinstance(payload, dict):
                    raise ValueError
                command = refresh.receive(store, payload)
            except (ValueError, UnicodeError, RecursionError):
                self.reply(400, cors=True)
                return
            except OSError:
                self.reply(500, cors=True)
                return
            if command:
                self.reply(200, cors=True, body=json.dumps({"refresh_id": command}).encode())
            else:
                self.reply(204, cors=True)

    return Handler


@contextmanager
def cookie_bridge(directory: Path = BRIDGE_DIR) -> Iterator[CookieRefresh | None]:
    """Start only when set up, and share the bot's lifetime; never bind to the LAN."""
    if not (directory / "bridge.json").exists():
        yield None
        return
    settings = BridgeSettings.load(directory)
    refresh = CookieRefresh()
    try:
        server = ThreadingHTTPServer(
            ("127.0.0.1", settings.port),
            make_handler(settings, FoxfordCookieStore(directory), refresh),
        )
    except OSError:
        raise UserError(
            "COOKIE_PORT", "Порт моста cookies занят. Остановите отдельный make cookies-serve."
        ) from None
    server.daemon_threads = True
    # Avoid tracebacks which could include details of a malformed request.
    server.handle_error = lambda *_args: None
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    logger.info("Локальный мост cookies Фоксфорда включён на 127.0.0.1:%s.", settings.port)
    try:
        yield refresh
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def main() -> None:
    parser = argparse.ArgumentParser(description="Cookies Фоксфорда из Яндекс Браузера")
    parser.add_argument("command", choices=["setup", "status", "serve"])
    parser.add_argument("--port", type=int, default=None)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    try:
        if args.command == "setup":
            settings = setup_bridge(port=args.port)
            print(f"Папка расширения: {EXTENSION_DIR}")
            print(f"ID расширения: {settings.extension_id}")
            print("Загрузите эту папку в browser://extensions через режим разработчика.")
        elif args.command == "status":
            BridgeSettings.load()
            snapshot = FoxfordCookieStore().load()
            age = max(0, int(time.time() - snapshot["received_at"]))
            print(f"Получено cookies: {len(snapshot['cookies'])}. Обновлено {age} с назад.")
            print("Значения скрыты. Авторизацию нужно проверять запросом к API.")
        else:
            BridgeSettings.load()
            with cookie_bridge():
                try:
                    threading.Event().wait()
                except KeyboardInterrupt:
                    pass
    except UserError as error:
        parser.exit(1, f"{error}\n")
