"""Read-only Foxford API client using the current browser session."""

import asyncio
import json
import logging
import re
import time
import uuid
from collections.abc import Awaitable, Callable
from datetime import datetime
from html.parser import HTMLParser
from http.cookiejar import Cookie
from pathlib import Path
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

import httpx

from .config import Config, UserError
from .cookie_bridge import CookieRefresh, FoxfordCookieStore, _write_private
from .progress import OUTCOMES, validate_progress
from .schedule import MIN_LESSON_START, is_ignored_subject, validate_schedule

logger = logging.getLogger(__name__)

ORIGIN = "https://foxford.ru"
MAX_RESPONSE = 4 * 1024 * 1024
REFRESH_LIMIT = 3
REFRESH_WINDOW = 15 * 60
REFRESH_PAUSE = 30 * 60
# Foxford groups school consultations under this discipline, even when hidden in the UI.
SCHOOL_CONSULTATION_DISCIPLINE = 164
DETAIL_PATH = re.compile(
    r"/api/user/calendar/items/course_lessons/(?P<group_id>[1-9]\d*)\?user_id=[1-9]\d*\Z"
)
LESSON_URL = re.compile(r"/courses/[1-9]\d*/lessons/([1-9]\d*)\Z")
GROUP_URL = re.compile(r"/groups/([1-9]\d*)\Z")
TASK_PATH = re.compile(r"/api/lessons/[1-9]\d*/tasks\Z")
TASK_STATUSES = {
    "solved": "excellent",
    "partially": "mistakes",
    "failed": "incorrect",
    # Known states without a submitted answer; missing and unknown fields are errors.
    None: "pending",
    "new": "pending",
    "pending": "pending",
    "unanswered": "pending",
    "not_started": "pending",
    "started": "pending",
    "unavailable": "unavailable",
}


def invalid(message="Формат данных Фоксфорда изменился. Не удалось подтвердить полный отчёт."):
    return UserError("FOXFORD_DATA", message)


def integer(value, *, maximum=500) -> bool:
    return type(value) is int and 0 <= value <= maximum


class WebinarLessonLinkNeeded(UserError):
    def __init__(self, path: str):
        super().__init__("FOXFORD_DATA", "Не получена ссылка на занятие текущего вебинара.")
        self.path = path


class _WebinarProps(HTMLParser):
    def __init__(self):
        super().__init__()
        self.active = False
        self.parts = []
        self.links = set()

    def handle_starttag(self, tag, attrs):
        if tag == "script":
            attrs = dict(attrs)
            self.active = (
                attrs.get("type") == "application/json"
                and attrs.get("data-component-name") == "BaseApp"
            )
            self.parts = []

    def handle_data(self, data):
        if self.active:
            self.parts.append(data)

    def handle_endtag(self, tag):
        if tag == "script" and self.active:
            self.active = False
            try:
                props = json.loads("".join(self.parts))
            except (ValueError, RecursionError):
                return
            if isinstance(props, dict):
                link = props.get("backUrl")
                if isinstance(link, str) and LESSON_URL.fullmatch(link):
                    self.links.add(link)


def webinar_lesson_url(body: bytes) -> str:
    # Read the page's JSON bootstrap, never JavaScript, unrelated links or room tokens.
    parser = _WebinarProps()
    try:
        parser.feed(body.decode("utf-8"))
    except (UnicodeError, ValueError):
        raise invalid("Не удалось прочитать данные текущего вебинара.") from None
    if len(parser.links) != 1:
        raise invalid("Не удалось однозначно определить занятие текущего вебинара.")
    return next(iter(parser.links))


def parse_calendar(data: object, config: Config, day, *, lesson_urls: dict | None = None) -> dict:
    if not isinstance(data, dict):
        raise invalid()
    items, long_items, settings = (data.get(key) for key in ("items", "long_items", "settings"))
    if (
        not isinstance(items, list)
        or not isinstance(long_items, list)
        or not isinstance(settings, dict)
    ):
        raise invalid()
    hidden, extra = settings.get("hidden_disciplines"), settings.get("extra_disciplines")
    if any(not isinstance(value, list) for value in (hidden, extra)) or any(
        not integer(value, maximum=10**9) for value in [*hidden, *extra]
    ):
        raise invalid("Не удалось подтвердить фильтры школьного расписания.")
    excluded = (set(hidden) - {SCHOOL_CONSULTATION_DISCIPLINE}) | set(extra)
    lessons = []
    for row in [*items, *long_items]:
        if not isinstance(row, dict):
            raise invalid()
        if row.get("type") in {"ExtraExternshipLesson", "CustomEvent"}:
            continue
        if row.get("type") != "BaseExternshipLesson":
            raise invalid("В календаре появился неизвестный тип занятия.")
        if is_ignored_subject(row.get("discipline_name")):
            continue
        try:
            moment = datetime.fromisoformat(row["starts_at"].replace("Z", "+00:00"))
            if moment.tzinfo is None:
                raise ValueError
            moment = moment.astimezone(ZoneInfo(config.timezone))
        except (KeyError, AttributeError, TypeError, ValueError):
            raise invalid("Не удалось определить дату и время занятия.") from None
        if moment.date() != day or moment.strftime("%H:%M") < MIN_LESSON_START:
            continue
        discipline = row.get("discipline_id")
        if not integer(discipline, maximum=10**9):
            raise invalid()
        if discipline in excluded:
            continue
        page = row.get("url")
        match = LESSON_URL.fullmatch(page) if isinstance(page, str) else None
        detail = row.get("detail_info_url")
        detail_match = DETAIL_PATH.fullmatch(detail) if isinstance(detail, str) else None
        group = GROUP_URL.fullmatch(page) if isinstance(page, str) else None
        if group and detail_match and group.group(1) == detail_match.group("group_id"):
            resolved = (lesson_urls or {}).get(page)
            if resolved is None:
                raise WebinarLessonLinkNeeded(page)
            match = LESSON_URL.fullmatch(resolved) if isinstance(resolved, str) else None
        if not match or not detail_match:
            raise invalid("Не удалось получить ссылки на подробности школьного урока.")
        title, subject = row.get("title"), row.get("discipline_name")
        if not isinstance(title, str) or not isinstance(subject, str):
            raise invalid()
        for flag in ("cancelled", "is_cancelled"):
            if flag in row and type(row[flag]) is not bool:
                raise invalid()
        cancelled = (
            row.get("cancelled", False)
            or row.get("is_cancelled", False)
            or row.get("webinar_status") in {"cancelled", "canceled"}
        )
        lessons.append(
            {
                "subject": subject.strip(),
                "start": moment.strftime("%H:%M"),
                "cancelled": cancelled,
                "lesson_id": int(match.group(1)),
                "detail_path": detail,
                "topic": title.strip()[:160],
            }
        )
    request_id = uuid.uuid4().hex
    result = {
        "request_id": request_id,
        "status": "ok",
        "date": day.isoformat(),
        "timezone": config.timezone,
        "authorized": True,
        "date_verified": True,
        "school_only": True,
        "date_label": day.isoformat(),
        "filter_label": "Школьная программа",
        "lessons": lessons,
        "message": "",
        "source": "api",
    }
    return validate_schedule(result, request_id, config, day)


def classwork_counts(data: object) -> dict[str, int]:
    if not isinstance(data, dict) or not isinstance(data.get("classwork"), dict):
        raise invalid("Не получены результаты заданий на уроке.")
    values = data["classwork"]
    total, solved, partial, failed = (
        values.get(key)
        for key in (
            "tasks_count",
            "solved_tasks_count",
            "partially_tasks_count",
            "failed_tasks_count",
        )
    )
    if any(not integer(value) for value in (total, solved, partial, failed)):
        raise invalid("Не удалось прочитать счётчики заданий на уроке.")
    # Foxford can return results while tasks_count is still zero or too small.
    # Keep those results; an unavailable remainder must not become a negative count.
    pending = max(0, total - solved - partial - failed)
    return dict(zip(OUTCOMES, (solved, partial, failed, pending), strict=True))


def homework_tasks(data: object) -> tuple[list[dict], list[dict]]:
    if not isinstance(data, list) or len(data) > 100:
        raise invalid("Не получен полный список домашнего задания.")
    required, extra = [], []
    seen_numbers, seen_ids = set(), set()
    for row in data:
        if not isinstance(row, dict):
            raise invalid()
        number, identifier, name = (row.get(key) for key in ("number", "id", "name"))
        status = row.get("status")
        if (
            not integer(number)
            or number == 0
            or number in seen_numbers
            or not integer(identifier, maximum=10**15)
            or identifier == 0
            or identifier in seen_ids
            or not isinstance(name, str)
            or not name.strip()
            or type(row.get("task_required")) is not bool
            or "status" not in row
            or not isinstance(status, (str, type(None)))
            or status not in TASK_STATUSES
        ):
            raise invalid("У домашнего задания неизвестный статус или неполные данные.")
        seen_numbers.add(number)
        seen_ids.add(identifier)
        target = required if row["task_required"] else extra
        target.append(
            {"number": number, "title": name.strip()[:120], "status": TASK_STATUSES[status]}
        )
    return required, extra


class RefreshLimit:
    """Rolling limit shared by every route and restored after a service restart."""

    def __init__(
        self,
        path: Path | None = None,
        *,
        clock=time.time,
        on_pause: Callable[[], Awaitable[None]] | None = None,
    ):
        self.path = path
        self.clock = clock
        self.on_pause = on_pause
        self.attempts: list[float] = []
        self.paused_until = 0.0
        if path is not None:
            try:
                state = json.loads(path.read_text(encoding="utf-8"))
                attempts, until = state["attempts"], state["paused_until"]
                if (
                    not isinstance(attempts, list)
                    or len(attempts) > REFRESH_LIMIT
                    or any(
                        type(t) not in (int, float) or not 0 <= t < 1e12 for t in [*attempts, until]
                    )
                ):
                    raise ValueError
                self.attempts = attempts
                self.paused_until = until
            except FileNotFoundError:
                pass
            except (OSError, ValueError, KeyError, TypeError, RecursionError):
                logger.warning("Не удалось прочитать состояние лимита обновлений Фоксфорда.")

    def paused(self) -> bool:
        return self.clock() < self.paused_until

    async def reserve(self) -> None:
        # Called under the API lock. Failed and timed-out commands count too.
        now = self.clock()
        if now >= self.paused_until:
            self.attempts = [stamp for stamp in self.attempts if stamp > now - REFRESH_WINDOW]
            if len(self.attempts) < REFRESH_LIMIT:
                self.attempts.append(now)
                await self._save()
                return
            self.paused_until = now + REFRESH_PAUSE
            await self._save()
            logger.warning("Достигнут лимит обновлений Фоксфорда. Пауза на 30 минут.")
            if self.on_pause is not None:
                await self.on_pause()
        raise UserError(
            "FOXFORD_REFRESH_PAUSED",
            "Фоксфорд вернул 403. Автообновление на паузе. "
            "Откройте календарь в Яндекс Браузере и повторите запрос кнопкой.",
        )

    async def _save(self):
        if self.path is not None:
            data = json.dumps({"attempts": self.attempts, "paused_until": self.paused_until})
            try:
                await asyncio.to_thread(_write_private, self.path, data)
            except OSError:
                logger.warning("Лимит обновлений Фоксфорда действует только до перезапуска.")


class FoxfordAPI:
    def __init__(
        self,
        config: Config,
        client: httpx.AsyncClient,
        *,
        store=None,
        cookie_wait: float = 65,
        refresh: CookieRefresh | None = None,
        refresh_limit: RefreshLimit | None = None,
    ):
        self.config = config
        self.client = client
        self.store = store if store is not None else FoxfordCookieStore()
        self.cookie_wait = cookie_wait
        self.refresh = refresh
        self.refresh_limit = refresh_limit if refresh_limit is not None else RefreshLimit()
        self._browser_cookies = None
        self._lock = asyncio.Lock()

    async def _snapshot(self) -> dict:
        deadline = asyncio.get_running_loop().time() + self.cookie_wait
        while True:
            try:
                return await asyncio.to_thread(self.store.load)
            except UserError as error:
                if error.code not in {"COOKIE_UNAVAILABLE", "COOKIE_STALE"}:
                    raise
                remaining = deadline - asyncio.get_running_loop().time()
                if remaining <= 0:
                    raise
                await asyncio.sleep(min(1, remaining))

    def _prepare(self, snapshot: dict, url: str) -> httpx.Request:
        signature = json.dumps(snapshot["cookies"], sort_keys=True)
        if signature != self._browser_cookies:
            self.client.cookies.clear()
            for row in snapshot["cookies"]:
                expires = row["expirationDate"]
                if expires is not None and expires <= time.time():
                    continue
                self.client.cookies.jar.set_cookie(
                    Cookie(
                        version=0,
                        name=row["name"],
                        value=row["value"],
                        port=None,
                        port_specified=False,
                        domain=row["domain"],
                        domain_specified=not row["hostOnly"],
                        domain_initial_dot=row["domain"].startswith("."),
                        path=row["path"],
                        path_specified=True,
                        secure=row["secure"],
                        expires=int(expires) if expires is not None else None,
                        discard=expires is None,
                        comment=None,
                        comment_url=None,
                        rest={},
                    )
                )
            self._browser_cookies = signature
        request = self.client.build_request(
            "GET",
            url,
            headers={
                "User-Agent": snapshot["user_agent"],
                "Accept": "application/json, text/plain, */*",
                "Accept-Language": "ru,en;q=0.9",
                "Cache-Control": "no-cache",
                "Referer": ORIGIN + "/elementary/dashboard/calendar",
                "X-Referer": ORIGIN + "/elementary/dashboard/calendar",
                "X-Requested-With": "XMLHttpRequest",
            },
            timeout=self.config.api_timeout,
        )
        pairs = [
            part.strip().split("=", 1)
            for part in request.headers.get("cookie", "").split(";")
            if "=" in part
        ]
        if not any(
            name in {"_fox_session", "remember_user_token"} and value for name, value in pairs
        ):
            raise UserError("COOKIE_LOGIN", "Войдите в Фоксфорд в Яндекс Браузере.")
        csrf = next((value for name, value in pairs if name == "_csrf_token"), None)
        if csrf:
            request.headers["X-Csrf-Token"] = csrf
        return request

    async def _get_body(self, path: str, *, html: bool = False) -> bytes:
        # All URLs from the site are untrusted; only these read-only endpoints are allowed.
        api_path = (
            re.fullmatch(
                r"/api/calendar\?date_from=\d{4}-\d{2}-\d{2}&date_to=\d{4}-\d{2}-\d{2}", path
            )
            or DETAIL_PATH.fullmatch(path)
            or TASK_PATH.fullmatch(path)
        )
        if not (GROUP_URL.fullmatch(path) if html else api_path):
            raise invalid("Фоксфорд вернул неподдерживаемую ссылку на данные урока.")
        async with self._lock:
            try:
                return await self._fetch(path, html)
            except UserError as error:
                if error.code != "FOXFORD_FORBIDDEN" or self.refresh is None:
                    raise
            await self.refresh_limit.reserve()
            logger.info("Фоксфорд вернул 403. Запрашиваю обновление календаря в расширении.")
            if not await self.refresh.request():
                raise UserError(
                    "FOXFORD_FORBIDDEN",
                    "Фоксфорд вернул 403. Расширение не подтвердило обновление. "
                    "Откройте календарь в Яндекс Браузере и проверьте расширение ГерасиБота.",
                )
            logger.info("Расширение обновило календарь. Повторяю запрос Фоксфорда один раз.")
            return await self._fetch(path, html)

    async def _fetch(self, path: str, html: bool) -> bytes:
        snapshot = await self._snapshot()
        request = self._prepare(snapshot, ORIGIN + path)
        if html:
            request.headers["Accept"] = "text/html"
        try:
            response = await self.client.send(request, stream=True, follow_redirects=False)
            try:
                status = response.status_code
                if status == 401 or status in {301, 302, 303, 307, 308}:
                    raise UserError(
                        "FOXFORD_LOGIN",
                        "Фоксфорд запросил повторный вход. Войдите в сайт в Яндекс Браузере.",
                    )
                if status == 403:
                    # Discard cookies from the rejected response even if the snapshot is unchanged.
                    self._browser_cookies = None
                    raise UserError(
                        "FOXFORD_FORBIDDEN",
                        "Фоксфорд отклонил запрос (403). Откройте календарь в Яндекс Браузере "
                        "и проверьте доступ к сайту.",
                    )
                if status != 200:
                    raise UserError(
                        "FOXFORD_HTTP",
                        f"Не удалось получить данные Фоксфорда (HTTP {status}). Повторите запрос позже.",
                    )
                expected_type = "text/html" if html else "application/json"
                if expected_type not in response.headers.get("Content-Type", "").lower():
                    raise invalid(
                        "Вместо данных Фоксфорд вернул страницу входа или проверки доступа."
                    )
                body = bytearray()
                async for chunk in response.aiter_bytes():
                    body.extend(chunk)
                    if len(body) > MAX_RESPONSE:
                        raise invalid("Ответ Фоксфорда слишком большой.")
                return bytes(body)
            finally:
                await response.aclose()
        except httpx.HTTPError:
            raise UserError(
                "FOXFORD_NETWORK",
                "Не удалось подключиться к Фоксфорду. Повторите запрос позже.",
            ) from None

    async def get_json(self, path: str) -> object:
        body = await self._get_body(path)
        try:
            return json.loads(body)
        except (ValueError, UnicodeError, RecursionError):
            raise invalid() from None

    async def schedule(self, day) -> dict:
        query = urlencode({"date_from": day.isoformat(), "date_to": day.isoformat()})
        data = await self.get_json("/api/calendar?" + query)
        lesson_urls = {}
        # A live lesson points to /groups/ID; its JSON bootstrap links back to the course.
        # Resolve only the selected day's visible school lessons, through the same parser.
        for _ in range(25):
            try:
                return parse_calendar(data, self.config, day, lesson_urls=lesson_urls)
            except WebinarLessonLinkNeeded as missing:
                lesson_urls[missing.path] = webinar_lesson_url(
                    await self._get_body(missing.path, html=True)
                )
        raise invalid("В календаре слишком много текущих вебинаров.")

    async def progress(self, day, kind: str, lessons: list[dict]) -> dict:
        if kind not in {"classwork", "homework"}:
            raise invalid()
        rows = []
        for lesson in lessons:
            identifier = lesson.get("lesson_id")
            if not integer(identifier, maximum=10**15) or identifier == 0:
                raise invalid("Обновите расписание: не найден API-идентификатор урока.")
            row = {key: lesson[key] for key in ("subject", "start", "topic", "lesson_id")}
            if kind == "classwork":
                path = lesson.get("detail_path")
                if not isinstance(path, str) or not DETAIL_PATH.fullmatch(path):
                    raise invalid()
                data = await self.get_json(path)
                counts = classwork_counts(data)
                row.update(
                    counts=counts,
                    total=data["classwork"]["tasks_count"],
                    completed=sum(counts.values()) - counts["pending"],
                )
            else:
                required, extra = homework_tasks(
                    await self.get_json(f"/api/lessons/{identifier}/tasks")
                )
                row.update(
                    required=required, extra=extra, required_verified=True, extra_verified=True
                )
            rows.append(row)
        request_id = uuid.uuid4().hex
        result = {
            "request_id": request_id,
            "status": "ok",
            "kind": kind,
            "date": day.isoformat(),
            "timezone": self.config.timezone,
            "authorized": True,
            "date_verified": True,
            "school_only": True,
            "lessons": rows,
            "message": "",
            "source": "api",
        }
        return validate_progress(result, request_id, self.config, day, kind, lessons)
