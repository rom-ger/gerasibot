import asyncio
import logging
import os
import re
import time
from collections.abc import Awaitable, Callable
from contextlib import suppress
from pathlib import Path

import httpx

from .config import UserError

logger = logging.getLogger(__name__)


class Telegram:
    def __init__(self, token: str, client: httpx.AsyncClient):
        self._token = token
        self._client = client

    async def call(self, method: str, params: dict | None = None):
        try:
            response = await self._client.post(
                f"https://api.telegram.org/bot{self._token}/{method}",
                json=params or {},
                timeout=45,
            )
            body = response.json()
            if not isinstance(body, dict):
                raise ValueError("Invalid Telegram response")
            if not body.get("ok"):
                if body.get("error_code") == 400:
                    description = str(body.get("description", "")).lower()
                    if method == "editMessageText" and description.startswith(
                        "bad request: message is not modified"
                    ):
                        return True
                    if (
                        method == "unpinChatMessage"
                        and description == "bad request: message to unpin not found"
                    ):
                        return True
                raise UserError(
                    f"TELEGRAM_{body.get('error_code', response.status_code)}",
                    "Telegram отклонил запрос.",
                    retry_after=body.get("parameters", {}).get("retry_after", 0),
                )
            return body["result"]
        except (httpx.HTTPError, ValueError, KeyError, TypeError):
            # HTTPX errors contain the URL/token. Never expose their message or cause.
            raise UserError("TELEGRAM_NETWORK", "Не удалось связаться с Telegram.") from None

    async def download_photo(self, file_id: str, destination: Path) -> None:
        limit = 20 * 1024 * 1024
        info = await self.call("getFile", {"file_id": file_id})
        path = info.get("file_path") if isinstance(info, dict) else None
        if (
            not isinstance(path, str)
            or not re.fullmatch(r"[A-Za-z0-9_./-]+", path)
            or path.startswith("/")
            or any(part in {".", "..", ""} for part in path.split("/"))
            or type(info.get("file_size", 0)) is not int
            or not 0 <= info.get("file_size", 0) <= limit
        ):
            raise UserError("PHOTO_FILE", "Не удалось получить фотографию размером до 20 МБ.")
        try:
            async with self._client.stream(
                "GET",
                f"https://api.telegram.org/file/bot{self._token}/{path}",
                timeout=45,
                follow_redirects=False,
            ) as response:
                response.raise_for_status()
                fd = os.open(destination, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                with os.fdopen(fd, "wb") as file:
                    size = 0
                    async for chunk in response.aiter_bytes():
                        size += len(chunk)
                        if size > limit:
                            raise UserError(
                                "PHOTO_SIZE", "Фотография слишком большая: максимум 20 МБ."
                            )
                        file.write(chunk)
                with destination.open("rb") as file:
                    signature = file.read(8)
                if not (signature.startswith(b"\xff\xd8\xff") or signature == b"\x89PNG\r\n\x1a\n"):
                    raise UserError("PHOTO_FORMAT", "Отправьте фотографию в формате JPEG или PNG.")
        except (httpx.HTTPError, OSError):
            await asyncio.to_thread(destination.unlink, missing_ok=True)
            raise UserError(
                "PHOTO_DOWNLOAD", "Не удалось скачать фотографию из Telegram."
            ) from None
        except BaseException:
            await asyncio.to_thread(destination.unlink, missing_ok=True)
            raise


async def pin_message(telegram: Telegram, chat_id: int, message_id: int | None) -> bool:
    if type(message_id) is not int or message_id <= 0:
        logger.warning("Не удалось закрепить сообщение: Telegram не вернул ID сообщения.")
        return False
    try:
        pinned = await telegram.call(
            "pinChatMessage",
            {"chat_id": chat_id, "message_id": message_id, "disable_notification": True},
        )
    except UserError as error:
        logger.warning(
            "Не удалось закрепить сообщение %s в чате %s (%s).", message_id, chat_id, error.code
        )
        return False
    if pinned is not True:
        logger.warning(
            "Telegram не подтвердил закрепление сообщения %s в чате %s.", message_id, chat_id
        )
        return False
    return True


class AccountRequests:
    def __init__(
        self, inspect: Callable[[], Awaitable[dict]], cooldown: float, *, now=time.monotonic
    ):
        self._inspect = inspect
        self._cooldown = cooldown
        self._now = now
        self._active: asyncio.Task | None = None
        self._last_started = float("-inf")
        self.manual_requested = False

    async def request(self, *, manual: bool = True) -> dict:
        if self._active is None or self._active.done():
            if self._now() - self._last_started < self._cooldown:
                raise UserError("COOLDOWN", "Подождите несколько секунд перед следующей проверкой.")
            self._last_started = self._now()
            self.manual_requested = manual
            self._active = asyncio.create_task(self._inspect())
            self._active.add_done_callback(self._consume_exception)
        elif manual:
            # A parent can join an automatic request while it is reading Foxford.
            self.manual_requested = True
        # A cancelled Telegram delivery must not cancel the job shared by other users.
        return await asyncio.shield(self._active)

    @staticmethod
    def _consume_exception(task: asyncio.Task) -> None:
        if not task.cancelled():
            task.exception()

    async def aclose(self) -> None:
        if self._active is not None:
            self._active.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await self._active
