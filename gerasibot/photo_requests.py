"""Private photo requests with album collection, exact-reply routing and durable waits."""

import asyncio
import hashlib
import json
import logging
import math
import os
import re
import time
import uuid
from pathlib import Path

from .config import ROOT, Config, UserError
from .cookie_bridge import _private_directory, _write_private
from .photo_review import PhotoReviewer

logger = logging.getLogger(__name__)
MAX_PHOTOS = 20
REPLY_TIMEOUT = 30 * 60


def wants_review(message: dict) -> bool:
    text = message.get("caption") or message.get("text") or ""
    return isinstance(text, str) and bool(re.search(r"(?<!\w)проверь(?!\w)", text, re.IGNORECASE))


def payload(message: dict) -> dict:
    photos = [
        photo
        for photo in message.get("photo", [])
        if isinstance(photo, dict) and isinstance(photo.get("file_id"), str)
    ]
    best = max(photos, key=lambda p: p.get("width", 0) * p.get("height", 0), default=None)
    text = message.get("caption") or message.get("text") or ""
    return {
        "message_id": message["message_id"],
        "text": text if isinstance(text, str) else "",
        "file_id": best["file_id"] if best else None,
    }


class PhotoRequests:
    def __init__(
        self,
        telegram,
        config: Config,
        *,
        reviewer=None,
        directory: Path | None = None,
        clock=time.time,
        reply_timeout: float = REPLY_TIMEOUT,
        album_delay: float = 2,
    ):
        self.telegram = telegram
        self.config = config
        self.reviewer = reviewer if reviewer is not None else PhotoReviewer(config)
        self.directory = directory if directory is not None else ROOT / ".local/photo-reviews"
        self.clock = clock
        self.reply_timeout = reply_timeout
        self.album_delay = album_delay
        self.jobs: dict[str, dict] = {}
        self.questions: dict[tuple[int, int], str] = {}
        self.known_questions: set[tuple[int, int]] = set()
        self.albums: dict[tuple[int, str], dict] = {}
        self.tasks: set[asyncio.Task] = set()
        self.timers: dict[str, asyncio.Task] = {}
        self.model_slot = asyncio.Semaphore(1)

    def _spawn(self, coroutine):
        task = asyncio.create_task(coroutine)
        self.tasks.add(task)

        def finished(done):
            self.tasks.discard(done)
            if not done.cancelled() and done.exception() is not None:
                logger.error("Не удалось завершить служебную задачу проверки фото.")

        task.add_done_callback(finished)
        return task

    def _path(self, job) -> Path:
        return self.directory / job["id"]

    def _save(self, job) -> None:
        _write_private(self._path(job) / "state.json", json.dumps(job, ensure_ascii=False))

    async def start(self) -> None:
        if not self.directory.exists():
            return
        for path in self.directory.glob("*/state.json"):
            try:
                if path.is_symlink() or path.stat().st_size > 512 * 1024:
                    continue
                job = json.loads(path.read_text())
                if (
                    not isinstance(job, dict)
                    or job.get("id") != path.parent.name
                    or not re.fullmatch(r"[a-f0-9]{32}", job["id"])
                ):
                    continue
                if job.get(
                    "chat_id"
                ) not in self.config.admin_ids | self.config.photo_user_ids or job.get(
                    "requester_id"
                ) != job.get("chat_id"):
                    # Group-era requests cannot continue in a different chat. Retire without posting there.
                    if job.get("state") not in {"complete", "expired", "failed"}:
                        self._close(job, "failed")
                    continue
                self.known_questions.update(
                    (job["chat_id"], q) for q in job.get("question_ids", [])
                )
                if job.get("state") in {"complete", "expired", "failed"}:
                    continue
                self.jobs[job["id"]] = job
                if (
                    job.get("state") == "waiting"
                    and type(job.get("question_id")) is int
                    and type(job.get("deadline")) in {int, float}
                    and math.isfinite(job["deadline"])
                    and isinstance(job.get("history"), list)
                    and all(re.fullmatch(r"[a-f0-9]{32}\.jpg", n) for n in job.get("images", []))
                ):
                    self.questions[(job["chat_id"], job["question_id"])] = job["id"]
                    if self.clock() >= job["deadline"]:
                        await self._expire(job)
                    else:
                        self._arm_timer(job)
                else:
                    await self._fail(
                        job,
                        UserError(
                            "PHOTO_INTERRUPTED",
                            "Проверка фото прервалась при перезапуске. Отправьте фотографии заново.",
                        ),
                    )
            except (OSError, ValueError, KeyError, TypeError):
                logger.warning("Не удалось восстановить одну из проверок фотографий.")

    async def handle(self, message: dict) -> bool:
        chat, sender = message.get("chat", {}), message.get("from", {})
        if (
            chat.get("type") != "private"
            or type(sender.get("id")) is not int
            or chat.get("id") != sender["id"]
            or sender["id"] not in self.config.admin_ids | self.config.photo_user_ids
            or sender.get("is_bot")
            or type(message.get("message_id")) is not int
        ):
            return False
        reply_id = message.get("reply_to_message", {}).get("message_id")
        reply_key = (chat["id"], reply_id)
        album_id = message.get("media_group_id")
        album_key = (chat["id"], album_id)
        album = self.albums.get(album_key) if isinstance(album_id, str) else None
        if (
            message.get("photo")
            and isinstance(album_id, str)
            and album is None
            and len(self.albums) >= 50
        ):
            return True
        if (
            album is not None
            and album.get("job") is not None
            and album["job"].get("state") == "reply_collecting"
            and reply_id == album["job"].get("question_id")
        ):
            self._collect_album(album_key, message, album["job"])
            return True
        job = None
        if reply_key in self.known_questions:
            job_id = self.questions.get(reply_key)
            job = self.jobs.get(job_id)
            if job is None or job["state"] != "waiting":
                return True
            if self.clock() >= job["deadline"]:
                await self._expire(job)
                return True
            part = payload(message)
            if not part["text"].strip() and not part["file_id"]:
                return True
            # Claim the first timely answer before any await, including an album's first part.
            job["state"] = "reply_collecting"
            self.questions.pop(reply_key, None)
            self._cancel_timer(job)
            self._save(job)
        if message.get("photo") and isinstance(album_id, str):
            self._collect_album(album_key, message, job)
            return True
        if job is not None:
            job["pending"] = [payload(message)]
            job["state"] = "queued"
            self._save(job)
            self._spawn(self._run(job))
            return True
        elif message.get("photo") and wants_review(message):
            await self._new([message], f"message:{message['message_id']}")
            return True
        return False

    def _collect_album(self, key: tuple[int, str], message: dict, job: dict | None) -> None:
        album = self.albums.get(key)
        if album is None:
            if len(self.albums) >= 50:
                return
            album = {
                "messages": {},
                "first": self.clock(),
                "job": job,
                "sender": message["from"]["id"],
            }
            self.albums[key] = album
        if album["sender"] != message["from"]["id"]:
            return
        if job is not None:
            album["job"] = job
        album["messages"][message["message_id"]] = message
        if album["job"] is not None:
            album["job"]["pending"] = [payload(m) for m in album["messages"].values()]
            self._save(album["job"])
        if album.get("task"):
            album["task"].cancel()
        delay = max(0, min(self.album_delay, album["first"] + 8 - self.clock()))
        album["task"] = self._spawn(self._flush_album(key, delay))

    async def _flush_album(self, key: tuple[int, str], delay: float) -> None:
        await asyncio.sleep(delay)
        album = self.albums.pop(key, None)
        if album is None:
            return
        messages = sorted(album["messages"].values(), key=lambda m: m["message_id"])
        job = album["job"]
        if job is not None:
            job["pending"] = [payload(message) for message in messages]
            job["state"] = "queued"
            self._save(job)
            self._spawn(self._run(job))
        elif any(wants_review(m) for m in messages):
            await self._new(messages, "album:" + key[1])

    async def _new(self, messages: list[dict], key: str) -> None:
        chat_id = messages[0]["chat"]["id"]
        identifier = hashlib.sha256(f"{chat_id}:{key}".encode()).hexdigest()[:32]
        path = self.directory / identifier
        if (path / "state.json").exists():
            return
        if len(self.jobs) >= 5:
            await self.telegram.call(
                "sendMessage",
                {
                    "chat_id": chat_id,
                    "text": "Сейчас уже открыто пять проверок фото. Дождитесь завершения одной из них.",
                    "reply_parameters": {
                        "message_id": messages[0]["message_id"],
                        "allow_sending_without_reply": True,
                    },
                },
            )
            return
        trigger = next(m for m in messages if wants_review(m))
        job = {
            "id": identifier,
            "chat_id": chat_id,
            "source_id": trigger["message_id"],
            "requester_id": trigger["from"]["id"],
            "topic_id": trigger.get("message_thread_id"),
            "state": "queued",
            "history": [],
            "images": [],
            "question_ids": [],
            "pending": [payload(message) for message in messages],
            "created_at": self.clock(),
        }
        _private_directory(path)
        # Claim before an acknowledgment or model call, including after a restart.
        try:
            fd = os.open(path / "state.json", os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            return
        with os.fdopen(fd, "w") as stream:
            json.dump(job, stream, ensure_ascii=False)
        self.jobs[identifier] = job
        self._spawn(self._run(job))

    async def _send(self, job, text: str, *, question: bool = False) -> int:
        params = {
            "chat_id": job["chat_id"],
            "text": text,
            "reply_parameters": {
                "message_id": job["source_id"],
                "allow_sending_without_reply": True,
            },
        }
        if type(job.get("topic_id")) is int:
            params["message_thread_id"] = job["topic_id"]
        if question:
            params["reply_markup"] = {"force_reply": True, "selective": False}
        response = await self.telegram.call("sendMessage", params)
        if not isinstance(response, dict) or type(response.get("message_id")) is not int:
            raise UserError(
                "PHOTO_SEND", "Не удалось подтвердить отправку сообщения проверки фото."
            )
        return response["message_id"]

    async def _status(self, job, text: str) -> None:
        if not job.get("ack_id"):
            return
        try:
            await self.telegram.call(
                "editMessageText",
                {
                    "chat_id": job["chat_id"],
                    "message_id": job["ack_id"],
                    "text": text,
                },
            )
        except Exception:
            logger.warning("Не удалось обновить состояние проверки фото.")

    async def _run(self, job) -> None:
        try:
            job["state"] = "running"
            self._save(job)
            if not job.get("ack_id"):
                job["ack_id"] = await self._send(
                    job, "📷 Фотографии приняты. Проверяю домашнюю работу…"
                )
                self._save(job)
            else:
                await self._status(job, "📷 Ответ получен. Продолжаю проверку домашней работы…")
            texts, attached = [], []
            for part in job.pop("pending", []):
                if part["text"].strip():
                    texts.append(part["text"].strip())
                if part["file_id"]:
                    if len(job["images"]) >= MAX_PHOTOS:
                        raise UserError(
                            "PHOTO_COUNT",
                            "Для одной проверки можно прислать не больше 20 фотографий.",
                        )
                    name = uuid.uuid4().hex + ".jpg"
                    await self.telegram.download_photo(part["file_id"], self._path(job) / name)
                    job["images"].append(name)
                    attached.append(name)
            if (
                sum((self._path(job) / name).stat().st_size for name in job["images"])
                > 100 * 1024 * 1024
            ):
                raise UserError(
                    "PHOTO_SIZE", "Для одной проверки фотографии должны занимать не больше 100 МБ."
                )
            job["history"].append({"role": "user", "text": "\n\n".join(texts), "photos": attached})
            self._save(job)
            async with self.model_slot:
                result = await self.reviewer.check(
                    self._path(job),
                    job["history"],
                    [self._path(job) / name for name in job["images"]],
                )
            job["history"].append({"role": "assistant", "text": result["message"]})
            if result["status"] == "needs_clarification":
                question_id = await self._send(
                    job,
                    "❓ "
                    + result["message"]
                    + "\n\nОтветьте именно на это сообщение. Я подожду 30 минут.",
                    question=True,
                )
                job.update(
                    state="waiting",
                    question_id=question_id,
                    deadline=self.clock() + self.reply_timeout,
                )
                job["question_ids"].append(question_id)
                self.questions[(job["chat_id"], question_id)] = job["id"]
                self.known_questions.add((job["chat_id"], question_id))
                self._save(job)
                self._arm_timer(job)
                await self._status(
                    job, "⏸ Проверка приостановлена. Жду ответ на уточняющий вопрос."
                )
            else:
                await self._send(job, "📝 Проверка домашней работы\n\n" + result["message"])
                await self._status(job, "✅ Проверка домашней работы завершена.")
                self._close(job, "complete")
        except asyncio.CancelledError:
            raise
        except Exception as error:
            await self._fail(job, error)

    def _cancel_timer(self, job) -> None:
        task = self.timers.pop(job["id"], None)
        if task is not None and task is not asyncio.current_task():
            task.cancel()

    def _arm_timer(self, job) -> None:
        self._cancel_timer(job)
        self.timers[job["id"]] = self._spawn(self._wait(job))

    async def _wait(self, job) -> None:
        await asyncio.sleep(max(0, job["deadline"] - self.clock()))
        if job.get("state") == "waiting" and self.clock() < job["deadline"]:
            self._arm_timer(job)
        else:
            await self._expire(job)

    async def _expire(self, job) -> None:
        if job.get("state") != "waiting" or self.clock() < job["deadline"]:
            return
        self._close(job, "expired")
        try:
            await self._send(
                job,
                "⏳ Проверка домашней работы закрыта: за 30 минут не получил ответ на уточнение. Для новой проверки пришлите фото с подписью «проверь».",
            )
            await self._status(job, "⏳ Проверка закрыта: время ожидания ответа истекло.")
        except Exception:
            logger.warning("Не удалось сообщить о закрытии проверки фото.")

    def _close(self, job, state: str) -> None:
        self._cancel_timer(job)
        self.jobs.pop(job["id"], None)
        for question_id in job.get("question_ids", []):
            self.questions.pop((job["chat_id"], question_id), None)
        job["state"] = state
        summary = {
            k: job[k]
            for k in ("id", "chat_id", "source_id", "requester_id", "state", "question_ids")
        }
        summary["closed_at"] = self.clock()
        self._save(summary)
        for path in self._path(job).iterdir():
            if path.name != "state.json" and (path.is_file() or path.is_symlink()):
                path.unlink(missing_ok=True)

    async def _fail(self, job, error: Exception) -> None:
        logger.warning(
            "Проверка фото закрыта: %s.", error.code if isinstance(error, UserError) else "INTERNAL"
        )
        self._close(job, "failed")
        if job.get("ack_id"):
            try:
                await self.telegram.call(
                    "deleteMessage", {"chat_id": job["chat_id"], "message_id": job["ack_id"]}
                )
            except Exception:
                pass
        detail = str(error) if isinstance(error, UserError) else "Внутренняя ошибка проверки фото."
        for target in dict.fromkeys((job["requester_id"], self.config.schedule_error_user_id)):
            try:
                await self.telegram.call(
                    "sendMessage",
                    {
                        "chat_id": target,
                        "text": "Не удалось проверить фото домашней работы.\n" + detail,
                    },
                )
                break
            except Exception:
                continue

    async def aclose(self) -> None:
        tasks = list(self.tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
