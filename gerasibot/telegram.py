import asyncio
import time
from collections.abc import Awaitable, Callable
from contextlib import suppress

import httpx

from .config import UserError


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
                raise UserError(
                    f"TELEGRAM_{body.get('error_code', response.status_code)}",
                    "Telegram отклонил запрос.",
                    retry_after=body.get("parameters", {}).get("retry_after", 0),
                )
            return body["result"]
        except (httpx.HTTPError, ValueError, KeyError, TypeError):
            # HTTPX errors contain the URL/token. Never expose their message or cause.
            raise UserError("TELEGRAM_NETWORK", "Не удалось связаться с Telegram.") from None


class AccountRequests:
    def __init__(
        self, inspect: Callable[[], Awaitable[dict]], cooldown: float, *, now=time.monotonic
    ):
        self._inspect = inspect
        self._cooldown = cooldown
        self._now = now
        self._active: asyncio.Task | None = None
        self._last_started = float("-inf")

    async def request(self) -> dict:
        if self._active is None or self._active.done():
            if self._now() - self._last_started < self._cooldown:
                raise UserError("COOLDOWN", "Подождите несколько секунд перед следующей проверкой.")
            self._last_started = self._now()
            self._active = asyncio.create_task(self._inspect())
            self._active.add_done_callback(self._consume_exception)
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
