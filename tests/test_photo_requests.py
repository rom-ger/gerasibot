import asyncio
import copy
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock

from gerasibot.bot import BotHandler
from gerasibot.config import Config, UserError
from gerasibot.photo_requests import PhotoRequests, wants_review

CONFIG = Config.from_env({"ADMIN_USER_IDS": "123", "FAMILY_CHAT_ID": "-100123456"})
PHOTO_USER_ID = 5911631138
QUESTION = {"status": "needs_clarification", "message": "Какое условие у второго задания?"}
COMPLETE = {"status": "complete", "message": "Всё верно. Молодец!"}


def message(
    identifier=1,
    *,
    text="проверь",
    photo=True,
    album=None,
    reply=None,
    sender=PHOTO_USER_ID,
    chat=None,
    chat_type="private",
):
    result = {
        "message_id": identifier,
        "from": {"id": sender, "is_bot": False},
        "chat": {"id": sender if chat is None else chat, "type": chat_type},
    }
    key = "caption" if photo else "text"
    result[key] = text
    offset = text.find("@family_bot")
    if offset >= 0:
        result["caption_entities" if photo else "entities"] = [
            {
                "type": "mention",
                "offset": len(text[:offset].encode("utf-16-le")) // 2,
                "length": len("@family_bot"),
            }
        ]
    if photo:
        result["photo"] = [
            {"file_id": f"small-{identifier}", "width": 50, "height": 50},
            {"file_id": f"large-{identifier}", "width": 1000, "height": 1000},
        ]
    if album:
        result["media_group_id"] = album
    if reply is not None:
        result["reply_to_message"] = {"message_id": reply}
    return result


async def until(condition):
    async with asyncio.timeout(2):
        for _ in range(2000):
            if condition():
                return
            await asyncio.sleep(0.001)
        raise AssertionError("Expected asynchronous state was not reached")


class PhotoRequestTests(unittest.IsolatedAsyncioTestCase):
    def test_photo_user_allowlist_is_separate_from_administrators(self):
        config = Config.from_env(
            {
                "ADMIN_USER_IDS": "123",
                "PHOTO_REVIEW_USER_IDS": "5911631138,456",
            }
        )
        self.assertEqual(config.photo_user_ids, frozenset({5911631138, 456}))
        self.assertEqual(config.admin_ids, frozenset({123}))
        for value in ("-1", "0", "invalid"):
            with self.subTest(value=value), self.assertRaises(UserError):
                Config.from_env({"PHOTO_REVIEW_USER_IDS": value})

    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name) / "reviews"
        self.clock = [1000.0]
        self.counters = {}
        self.telegram = Mock(
            call=AsyncMock(side_effect=self.call),
            download_photo=AsyncMock(side_effect=self.download),
        )
        self.turns = []
        self.results = [COMPLETE]
        self.reviewer = Mock(check=AsyncMock(side_effect=self.review))
        self.service = self.make_service()
        self.services = [self.service]

    def make_service(self, **overrides):
        return PhotoRequests(
            self.telegram,
            CONFIG,
            directory=self.directory,
            reviewer=self.reviewer,
            clock=overrides.pop("clock", lambda: self.clock[0]),
            album_delay=overrides.pop("album_delay", 0.01),
            **overrides,
        )

    async def asyncTearDown(self):
        for service in self.services:
            await service.aclose()

    async def call(self, method, params):
        if method == "sendMessage":
            chat_id = params["chat_id"]
            self.counters[chat_id] = self.counters.get(chat_id, 100) + 1
            return {"message_id": self.counters[chat_id]}
        return True

    async def download(self, file_id, path):
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(b"\xff\xd8\xfffake-image")

    async def review(self, directory, history, images):
        self.turns.append(
            {"directory": directory, "history": copy.deepcopy(history), "images": list(images)}
        )
        return copy.deepcopy(self.results.pop(0))

    def private_messages(self):
        return [
            call.args[1]
            for call in self.telegram.call.call_args_list
            if call.args[0] == "sendMessage" and call.args[1]["chat_id"] == PHOTO_USER_ID
        ]

    async def waiting(self):
        await until(lambda: bool(self.service.questions))
        return next(key[1] for key in self.service.questions if key[0] == PHOTO_USER_ID)

    async def test_only_authorized_private_photos_with_word_start_checks_without_mentions(self):
        cases = [
            message(photo=False),
            message(text="привет"),
            message(text="проверьте"),
            message(chat=-100999),
            message(sender=999),
            message(sender=999, chat=PHOTO_USER_ID),
            message(chat=CONFIG.family_chat_id, chat_type="supergroup", text="@family_bot проверь"),
        ]
        bot_message = message()
        bot_message["from"]["is_bot"] = True
        cases.append(bot_message)
        for update in cases:
            await self.service.handle(update)
        self.reviewer.check.assert_not_awaited()
        self.telegram.call.assert_not_awaited()
        self.assertTrue(wants_review(message(text="📚 ПРОВЕРЬ, пожалуйста")))
        self.assertTrue(wants_review(message()))

    async def test_single_photo_uses_best_resolution_and_deduplicates_and_cleans_files(self):
        await self.service.handle(message())
        await until(lambda: len(self.turns) == 1 and not self.service.jobs)
        self.assertEqual(self.telegram.download_photo.call_args.args[0], "large-1")
        self.assertEqual(len(self.turns[0]["images"]), 1)
        self.assertEqual(len(self.private_messages()), 2)
        self.assertIn("Всё верно", self.private_messages()[-1]["text"])
        self.assertEqual(self.private_messages()[-1]["reply_parameters"]["message_id"], 1)
        directory = self.turns[0]["directory"]
        self.assertEqual([p.name for p in directory.iterdir()], ["state.json"])
        state = json.loads((directory / "state.json").read_text())
        self.assertEqual(state["state"], "complete")
        self.assertNotIn("history", state)
        self.assertEqual((directory / "state.json").stat().st_mode & 0o777, 0o600)
        await self.service.handle(message())
        self.assertEqual(len(self.turns), 1)

    async def test_album_is_one_request_in_message_order_even_when_caption_arrives_last(self):
        for identifier, caption in [(3, ""), (1, ""), (2, "проверь")]:
            await self.service.handle(message(identifier, text=caption, album="album"))
        await until(lambda: len(self.turns) == 1 and not self.service.jobs)
        self.assertEqual(len(self.turns[0]["images"]), 3)
        self.assertEqual(
            [c.args[0] for c in self.telegram.download_photo.call_args_list],
            ["large-1", "large-2", "large-3"],
        )
        self.assertEqual(len(self.private_messages()), 2)

    async def test_unrelated_album_is_ignored(self):
        await self.service.handle(message(text="Семейное фото", album="other"))
        await until(lambda: not self.service.albums)
        self.reviewer.check.assert_not_awaited()
        self.telegram.call.assert_not_awaited()

    async def test_model_pauses_until_exact_reply_in_same_private_chat(self):
        self.results = [QUESTION, COMPLETE]
        await self.service.handle(message())
        question_id = await self.waiting()
        self.assertEqual(len(self.turns), 1)
        sent_question = self.private_messages()[-1]
        self.assertNotIn("reply_markup", sent_question)
        self.assertIn("Выберите «Ответить» на этом сообщении", sent_question["text"])
        for update in [
            message(2, photo=False, text="Ответ"),
            message(3, photo=False, text="Ответ", reply=question_id + 1),
            message(4, photo=False, text="Ответ", reply=question_id, chat=-100999),
            message(4, photo=False, text="Чужой ответ", reply=question_id, sender=123),
        ]:
            await self.service.handle(update)
        self.assertEqual(len(self.turns), 1)
        await self.service.handle(
            message(
                5, photo=False, text="Нужно сложить числа", reply=question_id, sender=PHOTO_USER_ID
            )
        )
        await until(lambda: len(self.turns) == 2 and not self.service.jobs)
        self.assertEqual(self.turns[1]["history"][-1]["text"], "Нужно сложить числа")
        self.assertEqual(self.turns[1]["history"][-2]["text"], QUESTION["message"])
        self.assertEqual(self.turns[0]["images"], self.turns[1]["images"])
        await self.service.handle(message(6, reply=question_id))
        self.assertEqual(len(self.turns), 2)

    async def test_clarification_album_is_claimed_before_deadline_and_all_reply_parts_are_kept(
        self,
    ):
        self.results = [QUESTION, COMPLETE]
        await self.service.handle(message())
        question_id = await self.waiting()
        job = next(iter(self.service.jobs.values()))
        self.clock[0] = job["deadline"] - 0.001
        await self.service.handle(
            message(2, text="Вот условие", album="reply-album", reply=question_id)
        )
        self.clock[0] += 10
        await self.service._expire(job)
        await self.service.handle(message(3, text="", album="reply-album", reply=question_id))
        await until(lambda: len(self.turns) == 2 and not self.service.jobs)
        self.assertEqual(len(self.turns[1]["images"]), 3)
        self.assertEqual(len(self.turns[1]["history"][-1]["photos"]), 2)
        self.assertFalse(any("закрыта: за 30" in m["text"] for m in self.private_messages()))

    async def test_timeout_closes_once_and_ignores_late_reply(self):
        self.results = [QUESTION]
        await self.service.handle(message())
        question_id = await self.waiting()
        job = next(iter(self.service.jobs.values()))
        self.assertEqual(job["deadline"], 2800)
        self.clock[0] = job["deadline"]
        await self.service._expire(job)
        await self.service._expire(job)
        self.assertFalse(self.service.jobs)
        self.assertEqual(sum("закрыта: за 30" in m["text"] for m in self.private_messages()), 1)
        await self.service.handle(message(2, reply=question_id))
        self.assertEqual(len(self.turns), 1)
        self.assertEqual([p.name for p in self.turns[0]["directory"].iterdir()], ["state.json"])

    async def test_actual_timer_expires_without_another_telegram_update(self):
        await self.service.aclose()
        self.service = self.make_service(clock=time.time, reply_timeout=0.02)
        self.services.append(self.service)
        self.results = [QUESTION]
        await self.service.handle(message())
        await self.waiting()
        await until(lambda: not self.service.jobs)
        self.assertTrue(any("закрыта: за 30" in m["text"] for m in self.private_messages()))

    async def test_waiting_request_survives_restart_without_calling_model_until_reply(self):
        self.results = [QUESTION, COMPLETE]
        await self.service.handle(message())
        question_id = await self.waiting()
        deadline = next(iter(self.service.jobs.values()))["deadline"]
        await self.service.aclose()
        restored = self.make_service()
        self.services.append(restored)
        await restored.start()
        self.assertEqual(len(self.turns), 1)
        self.assertEqual(next(iter(restored.jobs.values()))["deadline"], deadline)
        await restored.handle(message(2, photo=False, text="Уточнение", reply=question_id))
        await until(lambda: len(self.turns) == 2 and not restored.jobs)
        self.assertEqual(len(self.turns[-1]["images"]), 1)

    async def test_restart_after_deadline_sends_one_expiration_notice(self):
        self.results = [QUESTION]
        await self.service.handle(message())
        await self.waiting()
        self.clock[0] = next(iter(self.service.jobs.values()))["deadline"] + 1
        await self.service.aclose()
        restored = self.make_service()
        self.services.append(restored)
        await restored.start()
        await restored.start()
        self.assertEqual(sum("закрыта: за 30" in m["text"] for m in self.private_messages()), 1)

    async def test_two_private_chats_with_same_message_ids_have_independent_routes_and_transcripts(
        self,
    ):
        self.results = [QUESTION, QUESTION, COMPLETE]
        await self.service.handle(message(1))
        first_question = await self.waiting()
        await self.service.handle(message(1, text="проверь вторую работу", sender=123))
        await until(lambda: len(self.service.questions) == 2)
        self.assertIn((123, first_question), self.service.questions)
        await self.service.handle(
            message(3, photo=False, text="Ответ второй работе", reply=first_question, sender=123)
        )
        await until(lambda: len(self.turns) == 3 and len(self.service.jobs) == 1)
        self.assertIn((PHOTO_USER_ID, first_question), self.service.questions)
        self.assertIn("вторую работу", self.turns[-1]["history"][0]["text"])
        self.assertEqual(self.turns[-1]["history"][-1]["text"], "Ответ второй работе")

    async def test_each_new_question_gets_its_own_30_minute_deadline(self):
        self.results = [QUESTION, QUESTION]
        await self.service.handle(message())
        first_question = await self.waiting()
        self.clock[0] = 1100
        await self.service.handle(message(2, photo=False, text="Уточнение", reply=first_question))
        await until(lambda: bool(self.service.questions))
        second_question = next(iter(self.service.questions))[1]
        self.assertNotEqual(second_question, first_question)
        self.assertEqual(next(iter(self.service.jobs.values()))["deadline"], 2900)

    async def test_technical_error_is_private_and_falls_back_to_parent_if_sender_cannot_be_messaged(
        self,
    ):
        self.reviewer.check.side_effect = UserError("PHOTO_CODEX_FAILED", "Проверьте лимиты Codex.")

        async def route(method, params):
            if (
                method == "sendMessage"
                and params["chat_id"] == PHOTO_USER_ID
                and params.get("text", "").startswith("Не удалось проверить")
            ):
                raise UserError("TELEGRAM_403", "Не открыт личный диалог")
            return await self.call(method, params)

        self.telegram.call.side_effect = route
        await self.service.handle(message())
        await until(lambda: not self.service.jobs)
        self.assertFalse(
            any(
                c.args[0] == "sendMessage" and c.args[1]["chat_id"] == CONFIG.family_chat_id
                for c in self.telegram.call.call_args_list
            )
        )
        self.assertTrue(
            any(
                c.args[0] == "sendMessage" and c.args[1]["chat_id"] == CONFIG.schedule_error_user_id
                for c in self.telegram.call.call_args_list
            )
        )

    async def test_bot_routes_private_photos_without_exposing_admin_buttons(self):
        photos = Mock(handle=AsyncMock(return_value=True), aclose=AsyncMock())
        publisher = Mock(aclose=AsyncMock(), request=AsyncMock())
        handler = BotHandler(self.telegram, CONFIG, publisher, photos=photos)
        private_message = message()
        await handler.handle({"message": private_message})
        photos.handle.assert_awaited_once_with(private_message)
        publisher.request.assert_not_awaited()
        self.telegram.call.assert_not_awaited()
        await handler.aclose()

    async def test_child_gets_only_photo_help_and_never_schedule_or_progress_access(self):
        photos = Mock(handle=AsyncMock(return_value=False), aclose=AsyncMock())
        publisher = Mock(aclose=AsyncMock(), request=AsyncMock())
        progress = Mock(aclose=AsyncMock(), request=AsyncMock())
        handler = BotHandler(self.telegram, CONFIG, publisher, progress, photos)
        try:
            await handler.handle({"message": message(photo=False, text="/start")})
            params = self.telegram.call.call_args.args[1]
            self.assertEqual(params["chat_id"], PHOTO_USER_ID)
            self.assertNotIn("reply_markup", params)
            self.assertIn("подписью «проверь»", params["text"])
            self.telegram.call.reset_mock()
            for action in ("foxford_schedule", "foxford_classwork", "foxford_homework"):
                await handler.handle(
                    {
                        "callback_query": {
                            "id": action,
                            "data": action,
                            "from": {"id": PHOTO_USER_ID},
                            "message": {"chat": {"id": PHOTO_USER_ID, "type": "private"}},
                        }
                    }
                )
            publisher.request.assert_not_awaited()
            progress.request.assert_not_awaited()
            self.telegram.call.assert_not_awaited()
            await handler.handle({"message": message(photo=False, text="/start", sender=123)})
            params = self.telegram.call.call_args.args[1]
            self.assertEqual(len(params["reply_markup"]["inline_keyboard"]), 3)
        finally:
            await handler.aclose()

    async def test_family_group_and_unknown_private_users_are_silent(self):
        photos = Mock(handle=AsyncMock(), aclose=AsyncMock())
        publisher = Mock(aclose=AsyncMock(), request=AsyncMock())
        handler = BotHandler(self.telegram, CONFIG, publisher, photos=photos)
        try:
            for update in [
                message(chat=CONFIG.family_chat_id, chat_type="supergroup"),
                message(sender=999),
                message(sender=123, chat=CONFIG.family_chat_id, chat_type="supergroup"),
            ]:
                await handler.handle({"message": update})
            photos.handle.assert_not_awaited()
            self.telegram.call.assert_not_awaited()
        finally:
            await handler.aclose()

    async def test_equal_album_ids_in_different_private_chats_do_not_mix_photos(self):
        self.results = [COMPLETE, COMPLETE]
        await self.service.handle(message(1, text="проверь первую работу", album="same"))
        await self.service.handle(
            message(1, text="проверь вторую работу", album="same", sender=123)
        )
        await until(lambda: len(self.turns) == 2 and not self.service.jobs)
        self.assertNotEqual(self.turns[0]["directory"], self.turns[1]["directory"])
        self.assertTrue(all(len(turn["images"]) == 1 for turn in self.turns))
        self.assertEqual(len({turn["history"][0]["text"] for turn in self.turns}), 2)

    async def test_old_group_requests_are_retired_without_group_messages(self):
        self.results = [QUESTION]
        await self.service.handle(message())
        await self.waiting()
        await self.service.aclose()
        path = self.turns[0]["directory"] / "state.json"
        old = json.loads(path.read_text())
        old["chat_id"] = CONFIG.family_chat_id
        path.write_text(json.dumps(old))
        self.telegram.call.reset_mock()
        restored = self.make_service()
        self.services.append(restored)
        await restored.start()
        self.assertFalse(restored.jobs)
        self.telegram.call.assert_not_awaited()
        self.assertEqual(json.loads(path.read_text())["state"], "failed")
        self.assertEqual([p.name for p in path.parent.iterdir()], ["state.json"])
