import asyncio
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from unittest.mock import AsyncMock, Mock, call, patch

from gerasibot.bot import BotHandler, run_bot
from gerasibot.chore_rules import Chore
from gerasibot.chores import Chores
from gerasibot.config import Config, UserError
from gerasibot.haiku import CHORES_NEGATIVE, CHORES_POSITIVE

CHAT = -100123456
CHILD = 321
PARENT = 123
MOTHER = 234
BOT = 101
MONDAY = "2026-12-07"
SUNDAY = "2026-12-13"
CONFIG = Config.from_env(
    {
        "FAMILY_CHAT_ID": str(CHAT),
        "ADMIN_USER_IDS": f"{MOTHER},{PARENT}",
        "CHORES_CHILD_ID": str(CHILD),
    }
)
ITEMS = ("verse", "care", "stretch", "room", "table")
MORNING = {"read", "verse", "pray", "care", "stretch"}
SATURDAY_TASKS = MORNING | {"faucets"}


def result(*matches, unclear=()):
    return {
        item: "meets" if item in matches else "unclear" if item in unclear else "absent"
        for item in ITEMS
    }


class ChoreTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        self.set_time(MONDAY, "08:00")
        self.sent = {}
        self.sequence = 100
        self.telegram = Mock(
            call=AsyncMock(side_effect=self.telegram_call),
            download_photo=AsyncMock(side_effect=self.download),
        )
        self.inspect = AsyncMock(return_value=result("table"))
        self.service = self.open()

    def open(self):
        return Chores(
            self.telegram,
            CONFIG,
            bot_id=BOT,
            directory=self.directory,
            clock=lambda: self.moment,
            inspect=self.inspect,
        )

    def set_time(self, day, value):
        self.moment = datetime.fromisoformat(f"{day}T{value}:00+03:00")

    def restart(self):
        self.service.close()
        self.service = self.open()

    async def asyncTearDown(self):
        self.service.close()

    async def telegram_call(self, method, params):
        if method == "sendMessage":
            self.sequence += 1
            self.sent[self.sequence] = params
            return {"message_id": self.sequence}
        if method == "editMessageText":
            self.sent[params["message_id"]] = params
        return True

    async def download(self, file_id, path):
        path.write_bytes(file_id.encode())

    async def message(
        self,
        message_id,
        text,
        *,
        user=PARENT,
        photo=None,
        reply=None,
        chat=CHAT,
        sent_at=None,
        edit=None,
    ):
        message = {
            "message_id": message_id,
            "chat": {"id": chat},
            "from": {"id": user},
            "date": int((sent_at or self.moment).timestamp()),
        }
        if photo:
            message.update(
                {
                    "caption": text,
                    "photo": [
                        {"file_id": photo, "file_unique_id": photo, "width": 10, "height": 10}
                    ],
                }
            )
        else:
            message["text"] = text
        if reply is not None:
            message["reply_to_message"] = {"message_id": reply}
        if edit is not None:
            message["edit_date"] = int(self.moment.timestamp())
            return await self.service.handle({"update_id": edit, "edited_message": message})
        return await self.service.handle({"message": message})

    async def click(self, message_id, action, callback_id, user=CHILD, *, chat=CHAT, original=None):
        return await self.service.handle(
            {
                "callback_query": {
                    "data": "ch:" + action,
                    "id": callback_id,
                    "from": {"id": user},
                    "message": {
                        "chat": {"id": chat},
                        "message_id": message_id,
                        "from": {"id": BOT},
                        "reply_to_message": original,
                    },
                },
            }
        )

    def publication(self, kind, day):
        return self.service.state.publication(kind, day)["message_id"]

    async def private(
        self, *, text=None, action=None, user=PARENT, reply=None, chat=None, message_id=10
    ):
        handler = BotHandler(self.telegram, CONFIG, AsyncMock(), chores=self.service)
        sender = {"id": user}
        message = {"chat": chat or {"id": user, "type": "private"}, "from": sender}
        if action:
            update = {
                "callback_query": {"from": sender, "message": message, "data": action, "id": "test"}
            }
        else:
            message["message_id"] = message_id
            message["text"] = text
            if reply:
                message["reply_to_message"] = {"message_id": reply}
            update = {"message": message}
        await handler.handle(update)

    def button(self, label):
        rows = self.sent[self.sequence]["reply_markup"]["inline_keyboard"]
        return next(b["callback_data"] for row in rows for b in row if b["text"] == label)

    async def test_mother_prompt_once_and_early_reply_waits_for_morning_list(self):
        self.set_time(MONDAY, "07:29")
        await self.service.tick()
        self.telegram.call.assert_not_awaited()
        self.set_time(MONDAY, "07:30")
        await self.service.tick()
        prompt = self.publication("mother-question", MONDAY)
        self.assertEqual(self.sent[prompt]["chat_id"], CHAT)
        self.assertIn(f'<a href="tg://user?id={MOTHER}">мама</a>', self.sent[prompt]["text"])
        self.assertEqual(
            self.sent[prompt]["reply_markup"], {"force_reply": True, "selective": True}
        )
        self.restart()
        await self.service.tick()
        await self.message(10, "Полить цветы", user=MOTHER, reply=prompt)
        await self.service.tick()
        self.assertEqual(set(self.sent), {prompt})
        self.restart()
        self.set_time(MONDAY, "08:00")
        await self.service.tick()
        card = self.publication("task", f"{MONDAY}:mother")
        self.assertIn("⬜ Полить цветы", self.sent[card]["text"])
        self.assertNotIn("дело от мамы", self.sent[card]["text"])

    async def test_mother_can_edit_latest_reply_or_replace_it_from_card(self):
        self.set_time(MONDAY, "07:30")
        await self.service.tick()
        prompt = self.publication("mother-question", MONDAY)
        self.set_time(MONDAY, "08:00")
        await self.service.tick()
        card = self.publication("task", f"{MONDAY}:mother")
        self.assertIn("Сделать дело от мамы", self.sent[card]["text"])
        self.restart()
        self.telegram.call.reset_mock()
        await self.message(10, "Помыть <стол> & стулья", user=MOTHER, reply=prompt)
        self.assertTrue(self.service.changed.is_set())
        await self.service.tick()
        self.telegram.call.assert_awaited_once_with("editMessageText", self.sent[card])
        self.assertIn("⬜ Помыть &lt;стол&gt; &amp; стулья", self.sent[card]["text"])
        self.restart()
        self.set_time(MONDAY, "15:00")
        await self.message(10, "Помыть стол", user=MOTHER, edit=1001)
        await self.service.tick()
        self.assertIn("⬜ Помыть стол", self.sent[card]["text"])
        await self.message(11, "Полить цветы", user=MOTHER, reply=card)
        self.assertFalse(await self.message(10, "Старый ответ", user=MOTHER, edit=1002))
        self.assertFalse(await self.message(11, "Чужая правка", user=PARENT, edit=1003))
        await self.message(11, "Полить розы", user=MOTHER, edit=1004)
        await self.message(11, "Полить цветы", user=MOTHER, reply=card)
        await self.service.tick()
        self.assertIn("⬜ Полить розы", self.sent[card]["text"])
        original_time = self.moment
        self.set_time("2026-12-08", "07:00")
        self.assertFalse(
            await self.message(
                11, "Вчерашняя правка", user=MOTHER, edit=1005, sent_at=original_time
            )
        )

    async def test_marked_assignment_rejects_all_changes_until_unmarked(self):
        await self.service.tick()
        prompt = self.publication("mother-question", MONDAY)
        card = self.publication("task", f"{MONDAY}:mother")
        await self.message(10, "Полить цветы", user=MOTHER, reply=prompt)
        await self.click(card, f"mark:{MONDAY}:mother", "marked")
        await self.message(10, "Правка", user=MOTHER, edit=1001)
        await self.message(11, "Новый ответ", user=MOTHER, reply=prompt)
        await self.message(12, "Другое дело", user=MOTHER, reply=card)
        await self.message(13, "Дело мамы: Вынести мусор")
        self.assertIn("уже отмечено", self.sent[self.sequence]["text"])
        self.assertEqual(self.sent[self.sequence]["chat_id"], CHAT)
        await self.service.tick()
        self.assertIn("✅ Полить цветы", self.sent[card]["text"])
        await self.click(card, f"mark:{MONDAY}:mother", "unmarked")
        await self.message(14, "Помыть посуду", user=MOTHER, reply=prompt)
        await self.service.tick()
        self.assertIn("⬜ Помыть посуду", self.sent[card]["text"])

    async def test_restart_after_morning_catches_up_missing_prompt_once(self):
        await self.service._publish_list(self.moment.date())
        card = self.publication("task", f"{MONDAY}:mother")
        self.assertIsNone(self.service.state.publication("mother-question", MONDAY))
        self.set_time(MONDAY, "11:30")
        self.telegram.call.reset_mock()
        self.restart()
        await self.service.tick()
        prompt = self.publication("mother-question", MONDAY)
        self.assertEqual(self.sent[prompt]["chat_id"], CHAT)
        self.restart()
        await self.service.tick()
        self.telegram.call.assert_awaited_once_with("sendMessage", self.sent[prompt])
        await self.message(10, "Разобрать книги", user=MOTHER, reply=prompt)
        await self.service.tick()
        self.assertIn("Разобрать книги", self.sent[card]["text"])

    async def test_restart_does_not_ask_for_already_completed_task(self):
        await self.service._publish_list(self.moment.date())
        self.service.state.mark(MONDAY, "mother")
        self.restart()
        await self.service.tick()
        self.assertIsNone(self.service.state.publication("mother-question", MONDAY))

    async def test_restart_retries_rejected_prompt_but_not_uncertain_send(self):
        await self.service._publish_list(self.moment.date())
        self.set_time(MONDAY, "11:00")
        for error, status in (("TELEGRAM_403", "failed"), ("TELEGRAM_NETWORK", "uncertain")):
            self.restart()
            self.telegram.call.side_effect = UserError(error, "Ошибка доставки")
            with self.assertLogs("gerasibot.chores", level="WARNING"):
                await self.service.tick()
            self.assertEqual(
                self.service.state.publication("mother-question", MONDAY)["status"], status
            )
        self.restart()
        self.telegram.call.reset_mock()
        await self.service.tick()
        self.telegram.call.assert_not_awaited()

    async def test_mother_prompt_follows_checklist_and_skips_existing_assignment(self):
        await self.private(action="holiday:add")
        await self.private(text="14.12")
        for day in range(7, 16):
            period = f"2026-12-{day:02}"
            self.set_time(period, "07:30")
            await self.service.tick()
            prompt = self.service.state.publication("mother-question", period)
            self.assertEqual(prompt is not None, day in (7, 9, 10), period)
        self.set_time("2026-12-16", "07:29")
        await self.message(10, "Дело мамы: Вынести мусор")
        self.set_time("2026-12-16", "07:30")
        await self.service.tick()
        self.assertIsNone(self.service.state.publication("mother-question", "2026-12-16"))

    async def test_only_mothers_reply_to_todays_active_prompt_can_assign(self):
        self.set_time(MONDAY, "07:30")
        await self.service.tick()
        prompt = self.publication("mother-question", MONDAY)
        await self.private(text="Личный ответ", user=MOTHER, reply=prompt)
        await self.message(10, "Чужой ответ", user=PARENT, reply=prompt)
        await self.message(11, "Без ответа", user=MOTHER)
        await self.message(12, "Другой вопрос", user=MOTHER, reply=prompt + 1)
        await self.message(13, "/start", user=MOTHER, reply=prompt)
        await self.message(14, "я" * 181, user=MOTHER, reply=prompt)
        await self.private(action="holiday:add")
        await self.private(text="сегодня")
        await self.message(15, "На каникулах", user=MOTHER, reply=prompt)
        self.assertFalse(self.service.state.day(MONDAY)["assignment"])
        wednesday = "2026-12-09"
        self.set_time(wednesday, "07:30")
        await self.service.tick()
        await self.message(16, "Поздний ответ", user=MOTHER, reply=prompt)
        self.assertIsNone(self.service.state.day(wednesday))

    async def test_old_private_prompt_cannot_block_family_question_or_capture_replies(self):
        self.set_time(MONDAY, "07:30")
        self.service.state.claim("mother-prompt", MONDAY, 0)
        self.service.state.delivery("mother-prompt", MONDAY, "sent", message_id=self.sequence + 1)
        self.restart()
        await self.service.tick()
        prompt = self.publication("mother-question", MONDAY)
        self.assertEqual(self.service.state.by_message(prompt)["kind"], "mother-question")
        await self.message(10, "Вынести мусор", user=MOTHER, reply=prompt)
        self.assertEqual(self.service.state.day(MONDAY)["assignment"], "Вынести мусор")

    async def test_holiday_menu_is_private_and_shared_by_parents(self):
        await self.private(action="holiday:add", user=CHILD)
        await self.private(action="holiday:add", chat={"id": CHAT, "type": "supergroup"})
        self.telegram.call.assert_not_awaited()
        await self.private(text="/start")
        await self.private(action=self.button("Каникулы"))
        await self.private(action=self.button("Добавить"))
        prompt = self.sequence
        self.assertTrue(self.sent[prompt]["reply_markup"]["force_reply"])
        self.restart()
        await self.private(text="сегодня", user=MOTHER)
        self.assertFalse(self.service.state.holidays())
        await self.private(text="23.12.2026-10.01.2027, завтра", reply=prompt)
        self.assertEqual(len(self.service.state.holidays()), 2)
        self.restart()
        await self.private(text="Каникулы", user=MOTHER)
        await self.private(action=self.button("23.12.2026 – 10.01.2027"), user=MOTHER)
        delete = self.button("Удалить")
        await self.private(action=self.button("Изменить"), user=MOTHER)
        await self.private(text="08.12", user=MOTHER)
        self.assertIn("пересекаются", self.sent[self.sequence]["text"])
        self.assertEqual(len(self.service.state.holidays()), 2)
        await self.private(text="23 декабря", user=MOTHER)
        await self.private(action=delete)
        self.assertIn("уже изменили", self.sent[self.sequence]["text"])
        await self.private(action=self.button("23.12.2026"))
        await self.private(action=self.button("Удалить"))
        self.assertEqual(len(self.service.state.holidays()), 2)
        await self.private(action=self.button("Да, удалить"))
        self.assertEqual([str(p) for p in self.service.state.holidays().values()], ["08.12.2026"])
        self.assertFalse(any(msg["chat_id"] == CHAT for msg in self.sent.values()))

    async def test_holiday_batch_is_atomic_and_can_be_cancelled(self):
        await self.private(action="holiday:add")
        for text in ("сегодня, 31.02", "8.12–12.12, 12.12–15.12"):
            await self.private(text=text)
            self.assertFalse(self.service.state.holidays())
        await self.private(text="/cancel")
        await self.private(text="сегодня")
        self.assertFalse(self.service.state.holidays())
        await self.private(action="holiday:add")
        await self.private(text=", ".join(f"{n}.12" for n in range(8, 18)))
        await self.private(action=self.button("Позже →"))
        self.assertTrue(self.button("17.12.2026"))
        await self.private(action=self.button("← Раньше"))
        self.assertTrue(self.button("08.12.2026"))

    async def test_holidays_follow_saturday_rules_except_on_sundays(self):
        await self.private(action="holiday:add")
        await self.private(text="23.12.2026-10.01.2027")
        self.restart()
        for day in (
            "2026-12-22",
            "2026-12-23",
            "2026-12-26",
            "2026-12-27",
            "2027-01-08",
            "2027-01-10",
            "2027-01-11",
        ):
            with self.subTest(day=day):
                self.set_time(day, "12:30")
                await self.service.tick()
                tasks = self.service.state.published_tasks(day)
                if day in {"2026-12-22", "2027-01-11"}:
                    self.assertIn("homework", tasks)
                    self.assertIn("faucets", tasks)
                    continue
                sunday = day in {"2026-12-27", "2027-01-10"}
                self.assertEqual(tasks, MORNING if sunday else SATURDAY_TASKS)
                self.assertIsNone(self.service.state.publication("deadline", f"{day}:1300"))
                self.set_time(day, "18:30")
                await self.service.tick()
                self.assertIsNone(self.service.state.publication("deadline", f"{day}:1900"))
                reminder = self.sent[self.publication("child", day)]
                self.assertIn("Почитать Библию", reminder["text"])
                self.assertEqual("Протереть все краны" in reminder["text"], not sunday)
                self.assertNotIn("❌", reminder["text"])
                self.assertFalse(await self.message(10, "Дело мамы: Вынести мусор"))
                self.service.mark_interactives(self.moment.date())
                self.assertFalse(self.service.state.marks(day))
                await self.click(self.publication("task", f"{day}:pray"), f"mark:{day}:pray", day)
                self.assertEqual(self.service.state.marks(day), {"pray"})

    async def test_deleting_todays_holiday_adds_missing_cards_and_restores_deadlines(self):
        await self.private(action="holiday:add")
        await self.private(text="сегодня")
        await self.service.tick()
        header = self.publication("list", MONDAY)
        read = self.publication("task", f"{MONDAY}:read")
        await self.click(read, f"mark:{MONDAY}:read", "early")
        self.assertEqual(self.service.state.published_tasks(MONDAY), SATURDAY_TASKS)
        await self.message(10, "Дело", photo="table")
        await self.service.tick()
        self.service.work.mkdir()
        await self.service._review_photo(self.service.state.next_photo())
        self.assertEqual(self.service.state.photo(10)["status"], "rejected")
        self.set_time(MONDAY, "12:30")
        await self.private(text="Каникулы")
        await self.private(action=self.button("07.12.2026 · сейчас"))
        await self.private(action=self.button("Удалить"))
        await self.private(action=self.button("Да, удалить"))
        self.restart()
        await self.service.tick()
        self.assertEqual(self.publication("list", MONDAY), header)
        self.assertEqual(self.publication("task", f"{MONDAY}:read"), read)
        self.assertIn("Отмечено 1 из 15", self.sent[header]["text"])
        self.assertIn("✅ Почитать Библию", self.sent[read]["text"])
        self.assertIn("homework", self.service.state.published_tasks(MONDAY))
        notice = self.publication("deadline", f"{MONDAY}:1300")
        self.assertIn("13:00", self.sent[notice]["text"])

    async def test_holiday_toggle_updates_issued_cards_counts_photos_and_grade(self):
        self.set_time(MONDAY, "12:30")
        await self.service.tick()
        header = self.publication("list", MONDAY)
        homework = self.publication("task", f"{MONDAY}:homework")
        room = self.publication("task", f"{MONDAY}:room")
        notice = self.publication("deadline", f"{MONDAY}:1300")
        await self.click(homework, f"mark:{MONDAY}:homework", "mark")
        await self.message(11, "", photo="room", reply=room)
        await self.private(action="holiday:add")
        await self.private(text="сегодня")
        self.service.request_list("snapshot")
        self.set_time(MONDAY, "14:00")
        await self.service.tick()
        self.assertIn("Отмечено 0 из 6", self.sent[header]["text"])
        summary = self.sent[self.publication("list-summary", f"{MONDAY}:snapshot")]["text"]
        self.assertIn("Отмечено 0 из 6", summary)
        self.assertIn("Протереть все краны", summary)
        self.assertNotIn("домашку", summary)
        for message_id in (notice, homework, room):
            self.assertEqual(self.sent[message_id]["reply_markup"]["inline_keyboard"], [])
        self.assertEqual(self.service.state.photo(11)["status"], "rejected")
        self.assertFalse(await self.message(12, "", photo="room2", reply=room))
        await self.click(homework, f"mark:{MONDAY}:homework", "stale")
        self.assertEqual(self.service.state.marks(MONDAY), {"homework"})
        await self.private(action="holiday:list")
        await self.private(action=self.button("07.12.2026 · сейчас"))
        await self.private(action=self.button("Изменить"))
        await self.private(text="завтра")
        await self.service.tick()
        self.assertIn("✅ Сделать школьную домашку", self.sent[homework]["text"])
        self.assertIn("Отмечено 1 из 15", self.sent[header]["text"])
        await self.private(action="holiday:add")
        await self.private(text="сегодня")
        await self.service.tick()
        self.service.work.mkdir()
        self.inspect.return_value = result("care")
        await self.message(13, "", photo="care", reply=self.publication("task", f"{MONDAY}:care"))
        await self.service.tick()
        await self.service._review_photo(self.service.state.next_photo())
        self.assertIn("care", self.service.state.marks(MONDAY))
        for key in SATURDAY_TASKS - {"care"}:
            self.service.state.mark(MONDAY, key)
        self.set_time(MONDAY, "20:05")
        await self.service.tick()
        self.assertIn("Все дела отмечены", self.sent[self.publication("parents", MONDAY)]["text"])
        self.set_time("2026-12-08", "00:01")
        self.restart()
        # Removing a past entry cannot reintroduce cancelled tasks into a pending grade.
        key = next(
            k for k, period in self.service.state.holidays().items() if str(period) == "07.12.2026"
        )
        self.service.state.change_holidays("2026-12-08", [], replace_id=key)
        await self.service.tick()
        self.assertEqual(self.service.state.grades(MONDAY, MONDAY), {MONDAY: "+"})

    def assert_haiku(self, text, poems):
        body, separator, ending = text.rpartition("\n\n<i>")
        self.assertTrue(separator and ending.endswith("</i>"))
        self.assertNotIn("<i>", body)
        self.assertIn(ending.removesuffix("</i>"), poems)

    async def test_reminder_haiku_survives_restart_and_changes_on_completion(self):
        self.set_time(MONDAY, "12:30")
        await self.service.tick()
        notice = self.publication("deadline", f"{MONDAY}:1300")
        original = self.sent[notice]["text"]
        self.assert_haiku(original, CHORES_NEGATIVE)
        self.restart()
        self.telegram.call.reset_mock()
        await self.service.tick()
        self.telegram.call.assert_not_awaited()
        self.service.state.mark(MONDAY, "pray")
        await self.service.tick()
        self.assertTrue(self.sent[notice]["text"].endswith(original.split("<i>")[1]))
        for item in ("read", "verse", "care", "stretch"):
            self.service.state.mark(MONDAY, item)
        await self.service.tick()
        self.assert_haiku(self.sent[notice]["text"], CHORES_POSITIVE)

    async def test_only_parents_can_request_chores_in_the_private_menu(self):
        self.set_time(MONDAY, "07:00")
        handler = BotHandler(self.telegram, CONFIG, AsyncMock(), chores=self.service)

        async def press(user, action, chat=None):
            await handler.handle(
                {
                    "callback_query": {
                        "id": str(user),
                        "data": action,
                        "from": {"id": user},
                        "message": {"chat": chat or {"id": user, "type": "private"}},
                    }
                }
            )

        await press(CHILD, "chores_today")
        await press(PARENT, "chores_today", {"id": CHAT, "type": "supergroup"})
        await self.service.tick()
        self.telegram.call.assert_not_awaited()
        self.assertIsNone(self.service.state.publication("list", MONDAY))

        for parent in (PARENT, MOTHER):
            chat = {"id": parent, "type": "private"}
            await handler.handle(
                {"message": {"chat": chat, "from": {"id": parent}, "text": "/start"}}
            )
            rows = self.sent[self.sequence]["reply_markup"]["inline_keyboard"]
            button = next(
                row[0] for row in rows if row[0]["text"] == "Отправить список дел на сегодня"
            )
            self.service.changed.clear()
            await press(parent, button["callback_data"])
            self.assertEqual(self.telegram.call.await_args.args[0], "answerCallbackQuery")
            self.assertTrue(self.service.changed.is_set())
        await self.service.tick()
        family = [p for p in self.sent.values() if p["chat_id"] == CHAT]
        self.assertEqual(len(family), 1 + len(self.service.state.published_tasks(MONDAY)))
        self.assertIn("Помолиться", self.sent[self.publication("task", f"{MONDAY}:pray")]["text"])

    async def test_early_request_survives_restart_and_replaces_only_todays_scheduled_send(self):
        self.set_time(MONDAY, "06:30")
        self.service.request_list("early")
        self.restart()
        await self.service.tick()
        header = self.publication("list", MONDAY)
        self.assertEqual(self.service.state.checklist_pins(BOT), [header])
        self.assertTrue(self.service.state.published_tasks(MONDAY))
        self.restart()
        self.service.request_list("early")  # Telegram redelivered the same callback.
        self.telegram.call.reset_mock()
        self.set_time(MONDAY, "08:00")
        await self.service.tick()
        prompt = self.publication("mother-question", MONDAY)
        self.telegram.call.assert_awaited_once_with("sendMessage", self.sent[prompt])

        tuesday = "2026-12-08"
        self.set_time(tuesday, "07:59")
        await self.service.tick()
        self.assertIsNone(self.service.state.publication("list", tuesday))
        self.set_time(tuesday, "08:00")
        await self.service.tick()
        self.assertNotEqual(header, self.publication("list", tuesday))

    async def test_repeat_request_sends_one_snapshot_and_keeps_original_cards_active(self):
        await self.service.tick()
        header = self.publication("list", MONDAY)
        prayer = self.publication("task", f"{MONDAY}:pray")
        await self.click(prayer, f"mark:{MONDAY}:pray", "prayer")
        await self.message(10, "Дело мамы: Вынести мусор", user=MOTHER)
        self.set_time(MONDAY, "14:00")
        original = set(self.sent)
        self.service.request_list("afternoon")
        await self.service.tick()
        (snapshot,) = set(self.sent) - original
        summary = self.sent[snapshot]
        self.assertEqual(summary["chat_id"], CHAT)
        self.assertEqual(summary["reply_parameters"]["message_id"], header)
        self.assertEqual(summary["reply_markup"]["inline_keyboard"], [])
        self.assertIn("✅ Помолиться", summary["text"])
        self.assertIn("❌ Почитать Библию", summary["text"])
        self.assertIn("⬜ Вынести мусор", summary["text"])
        self.assertIn("⬜ Протереть все краны", summary["text"])
        self.assertIn("Отмечено 1 из 15", summary["text"])
        self.assertEqual(self.service.state.checklist_pins(BOT), [header])

        homework = self.publication("task", f"{MONDAY}:homework")
        await self.click(homework, f"mark:{MONDAY}:homework", "homework")
        self.service.request_list("afternoon")
        await self.service.tick()
        self.assertEqual(set(self.sent), original | {snapshot})
        self.assertEqual(summary, self.sent[snapshot])
        self.assertIn("✅ Сделать школьную домашку", self.sent[homework]["text"])
        self.service.request_list("later")
        await self.service.tick()
        (later,) = set(self.sent) - original - {snapshot}
        self.assertIn("Отмечено 2 из 15", self.sent[later]["text"])

    async def test_summary_retries_after_rate_limit_before_morning_without_reposting_cards(self):
        self.set_time(MONDAY, "07:00")
        self.service.request_list("first")
        await self.service.tick()
        cards = set(self.sent)
        self.service.request_list("repeat")
        self.telegram.call.side_effect = UserError("TELEGRAM_429", "rate limit", retry_after=60)
        with self.assertLogs("gerasibot.chores", level="WARNING"):
            await self.service.tick()
        self.restart()
        self.telegram.call.side_effect = self.telegram_call
        await self.service.tick()
        self.assertEqual(set(self.sent), cards)
        self.set_time(MONDAY, "07:01")
        await self.service.tick()
        self.set_time(MONDAY, "08:00")
        await self.service.tick()
        (snapshot,) = set(self.sent) - cards - {self.publication("mother-question", MONDAY)}
        self.assertIn("⬜ Помолиться", self.sent[snapshot]["text"])
        self.assertIn("⬜ Протереть все краны", self.sent[snapshot]["text"])

    async def test_rejected_first_delivery_can_be_requested_again_as_cards(self):
        self.set_time(MONDAY, "07:00")
        self.service.request_list("first")
        self.telegram.call.side_effect = UserError("TELEGRAM_403", "forbidden")
        with self.assertLogs("gerasibot.chores", level="WARNING"):
            await self.service.tick()
        self.assertFalse(self.sent)
        self.telegram.call.side_effect = self.telegram_call
        self.service.request_list("retry")
        await self.service.tick()
        self.assertIsNotNone(self.publication("list", MONDAY))
        self.assertIsNotNone(self.publication("task", f"{MONDAY}:pray"))

    async def test_only_the_list_header_is_pinned_and_replaced_after_restart(self):
        # A pre-existing checklist can have a manual pin despite no recorded bot pin.
        old_manual = "2026-12-06"
        self.service.state.claim("list", old_manual, 0)
        self.service.state.delivery("list", old_manual, "sent", message_id=42)
        self.service.state.save_checklist_pin(BOT + 1, 43)

        await self.service.tick()
        previous = self.publication("list", MONDAY)
        self.assertEqual(
            self.telegram.call.await_args_list[0], call("sendMessage", self.sent[previous])
        )
        self.assertEqual(
            self.telegram.call.await_args_list[1],
            call(
                "pinChatMessage",
                {"chat_id": CHAT, "message_id": previous, "disable_notification": True},
            ),
        )
        self.telegram.call.reset_mock()
        self.restart()
        await self.service.tick()
        self.telegram.call.assert_not_awaited()

        following_day = "2026-12-08"
        self.set_time(following_day, "08:00")
        await self.service.tick()
        current = self.publication("list", following_day)
        list_delivery = self.telegram.call.await_args_list.index(
            call("sendMessage", self.sent[current])
        )
        self.assertEqual(
            self.telegram.call.await_args_list[list_delivery - 1 : list_delivery + 2],
            [
                call("unpinChatMessage", {"chat_id": CHAT, "message_id": previous}),
                call("sendMessage", self.sent[current]),
                call(
                    "pinChatMessage",
                    {"chat_id": CHAT, "message_id": current, "disable_notification": True},
                ),
            ],
        )
        unpinned = [
            args[1]["message_id"]
            for args, _ in self.telegram.call.await_args_list
            if args[0] == "unpinChatMessage"
        ]
        self.assertEqual(unpinned, [previous])
        self.assertEqual(self.service.state.checklist_pins(BOT), [current])

    async def test_failed_pin_is_not_recorded_and_checklist_cards_still_send(self):
        async def reject_pin(method, params):
            if method == "pinChatMessage":
                raise UserError("TELEGRAM_400", "Недостаточно прав.")
            return await self.telegram_call(method, params)

        self.telegram.call.side_effect = reject_pin
        with self.assertLogs("gerasibot.telegram", level="WARNING"):
            await self.service.tick()
        self.assertEqual(self.service.state.checklist_pins(BOT), [])
        self.assertTrue(self.service.state.published_tasks(MONDAY))

    async def test_list_marks_and_assignment_survive_restart(self):
        await self.service.tick()
        message_id = self.publication("list", MONDAY)
        prayer = self.publication("task", f"{MONDAY}:pray")
        care = self.publication("task", f"{MONDAY}:care")
        assignment = self.publication("task", f"{MONDAY}:mother")
        cards = set(self.sent)
        self.assertIn("tg://user?id=321", self.sent[message_id]["text"])
        self.assertIn("почистить зубы", self.sent[care]["text"])
        self.assertIn("причесаться, нанести эмолент", self.sent[care]["text"])
        self.assertFalse(await self.click(prayer, f"mark:{MONDAY}:pray", "other", chat=-123))
        await self.click(care, f"mark:{MONDAY}:pray", "wrong-task")
        self.assertEqual(self.service.state.marks(MONDAY), set())
        await self.click(prayer, f"mark:{MONDAY}:pray", "prayer")
        self.assertTrue(await self.message(10, "Дело мамы: Вынести мусор", reply=assignment))
        self.restart()
        await self.click(prayer, f"mark:{MONDAY}:pray", "prayer")
        await self.service.tick()
        self.assertEqual(set(self.sent), cards)
        self.assertIn("✅ Помолиться", self.sent[prayer]["text"])
        self.assertIn("Отмечено 1 из", self.sent[message_id]["text"])
        self.assertIn("Вынести мусор", self.sent[assignment]["text"])
        self.assertEqual(
            self.sent[assignment]["reply_markup"]["inline_keyboard"][0][0]["text"],
            "Отметить",
        )

    async def test_schoolday_deadlines_lock_cards_and_stale_buttons_even_before_tick(self):
        self.set_time(MONDAY, "12:59")
        await self.service.tick()
        prayer = self.publication("task", f"{MONDAY}:pray")
        read = self.publication("task", f"{MONDAY}:read")
        care = self.publication("task", f"{MONDAY}:care")
        homework = self.publication("task", f"{MONDAY}:homework")
        shower = self.publication("task", f"{MONDAY}:shower")
        self.assertIn("до 13:00", self.sent[prayer]["text"])
        self.assertIn("до 19:00", self.sent[homework]["text"])
        await self.click(prayer, f"mark:{MONDAY}:pray", "on-time")

        self.set_time(MONDAY, "13:00")
        self.restart()
        await self.click(read, f"mark:{MONDAY}:read", "late")
        self.assertIn("13:00", self.telegram.call.await_args.args[1]["text"])
        await self.click(prayer, f"mark:{MONDAY}:pray", "undo")
        await self.click(care, f"mark:{MONDAY}:care", "late-photo")
        self.assertEqual(self.telegram.call.await_args.args[0], "answerCallbackQuery")
        await self.service.tick()
        self.assertEqual(self.service.state.marks(MONDAY), {"pray"})
        self.assertIn("✅ Помолиться", self.sent[prayer]["text"])
        self.assertIn("❌ Почитать Библию", self.sent[read]["text"])
        self.assertNotIn("Прикрепи фото", self.sent[care]["text"])
        for card in (prayer, read, care):
            self.assertEqual(self.sent[card]["reply_markup"]["inline_keyboard"], [])
        self.assertIn("⬜ Сделать школьную домашку", self.sent[homework]["text"])

        self.set_time(MONDAY, "18:59")
        await self.click(homework, f"mark:{MONDAY}:homework", "afternoon")
        await self.service.tick()
        reminder = self.sent[self.publication("deadline", f"{MONDAY}:1900")]["text"]
        self.assertNotIn("Почитать Библию", reminder)
        self.assertIn("Сходить в душ", reminder)
        self.set_time(MONDAY, "19:00")
        await self.click(shower, f"mark:{MONDAY}:shower", "late-shower", user=PARENT)
        self.assertIn("19:00", self.telegram.call.await_args.args[1]["text"])
        self.service.mark_interactives(self.moment.date())
        await self.service.tick()
        self.assertIn("❌ Сходить в душ", self.sent[shower]["text"])
        self.assertIn("✅ Сделать школьную домашку", self.sent[homework]["text"])
        self.assertEqual(self.sent[shower]["reply_markup"]["inline_keyboard"], [])
        for item in ("table1", "faucets"):
            card = self.publication("task", f"{MONDAY}:{item}")
            await self.click(card, f"mark:{MONDAY}:{item}", item)
        self.assertEqual(
            self.service.state.marks(MONDAY), {"pray", "homework", "table1", "faucets"}
        )
        self.set_time(MONDAY, "20:00")
        await self.service.tick()
        summary = self.sent[self.publication("parents", MONDAY)]["text"]
        self.assertIn("❌ Почитать Библию", summary)
        self.assertIn("❌ Сходить в душ", summary)
        self.assertNotIn("Помолиться", summary)

    async def test_deadline_reminders_only_list_outstanding_tasks_in_their_section_once(self):
        self.set_time(MONDAY, "12:29")
        await self.service.tick()
        header = self.publication("list", MONDAY)
        morning = f"{MONDAY}:1300"
        evening = f"{MONDAY}:1900"
        self.assertIsNone(self.service.state.publication("deadline", morning))
        prayer = self.publication("task", f"{MONDAY}:pray")
        await self.click(prayer, f"mark:{MONDAY}:pray", "prayer")
        self.set_time(MONDAY, "12:30")
        await self.service.tick()
        notice = self.sent[self.publication("deadline", morning)]
        self.assertEqual(notice["reply_parameters"]["message_id"], header)
        self.assertIn(f"tg://user?id={CHILD}", notice["text"])
        self.assertIn("Утром до уроков", notice["text"])
        self.assertIn("13:00", notice["text"])
        self.assertIn("Почитать Библию", notice["text"])
        self.assertNotIn("Помолиться", notice["text"])
        self.assertNotIn("Сходить в душ", notice["text"])
        self.assertNotIn("Протереть все краны", notice["text"])
        self.restart()
        self.telegram.call.reset_mock()
        self.set_time(MONDAY, "12:45")
        await self.service.tick()
        self.telegram.call.assert_not_awaited()

        self.set_time(MONDAY, "18:00")
        await self.service.tick()
        general = self.sent[self.publication("child", MONDAY)]["text"]
        self.assertIn("Убрать со стола", general)
        self.assertNotIn("Сходить в душ", general)
        self.service.mark_interactives(self.moment.date())
        await self.message(10, "Дело мамы: Вынести мусор")
        self.set_time(MONDAY, "18:29")
        await self.service.tick()
        self.assertIsNone(self.service.state.publication("deadline", evening))
        self.set_time(MONDAY, "18:30")
        await self.service.tick()
        text = self.sent[self.publication("deadline", evening)]["text"]
        self.assertIn("После уроков до ужина", text)
        self.assertIn("19:00", text)
        self.assertIn("Вынести мусор", text)
        self.assertIn("Сходить в душ", text)
        self.assertNotIn("интерактивы", text)
        self.assertNotIn("Убрать со стола", text)
        self.assertNotIn("Почитать Библию", text)

    async def test_reminder_marks_once_and_closes_at_deadline(self):
        self.set_time(MONDAY, "12:30")
        await self.service.tick()
        notice = self.publication("deadline", f"{MONDAY}:1300")
        buttons = self.sent[notice]["reply_markup"]["inline_keyboard"]
        actions = {row[0]["text"]: row[0]["callback_data"].removeprefix("ch:") for row in buttons}
        self.restart()
        await self.click(notice, actions["⬜ Помолиться"], "pray")
        await self.click(notice, actions["⬜ Помолиться"], "double-tap")
        await self.service.tick()
        self.assertEqual(self.service.state.marks(MONDAY), {"pray"})
        card = self.publication("task", f"{MONDAY}:pray")
        self.assertIn("✅ Помолиться", self.sent[card]["text"])
        self.assertNotIn("Помолиться", self.sent[notice]["text"])
        self.assertEqual(len(self.sent[notice]["reply_markup"]["inline_keyboard"]), 4)

        self.set_time(MONDAY, "13:00")
        await self.click(notice, actions["⬜ Почитать Библию"], "late-read")
        self.assertIn("13:00", self.telegram.call.await_args.args[1]["text"])
        await self.service.tick()
        self.assertEqual(self.service.state.marks(MONDAY), {"pray"})
        self.assertIn("❌ Почитать Библию", self.sent[notice]["text"])
        self.assertEqual(self.sent[notice]["reply_markup"]["inline_keyboard"], [])

    async def test_evening_reminder_photo_opens_reply_and_completes_after_review(self):
        self.set_time(MONDAY, "18:30")
        for item in ("interactive", "homework", "shower", "emollient", "chess", "mother"):
            self.service.state.mark(MONDAY, item)
        await self.service.tick()
        notice = self.publication("deadline", f"{MONDAY}:1900")
        [[button]] = self.sent[notice]["reply_markup"]["inline_keyboard"]
        self.assertEqual(button["text"], "📷 Убрать комнату")
        await self.click(notice, button["callback_data"].removeprefix("ch:"), "room")
        prompt = self.publication("task-photo", f"{MONDAY}:room:{CHILD}:room")
        self.assertEqual(self.sent[prompt]["reply_parameters"]["message_id"], notice)
        self.assertTrue(self.sent[prompt]["reply_markup"]["force_reply"])
        self.set_time(MONDAY, "18:59")
        self.moment = self.moment.replace(second=59)
        self.assertTrue(await self.message(10, "", user=CHILD, photo="room-image", reply=prompt))
        await self.service.tick()
        card = self.publication("task", f"{MONDAY}:room")
        for message_id in (card, notice):
            self.assertIn("⏳ Убрать в своей комнате", self.sent[message_id]["text"])
            self.assertNotIn("<i>", self.sent[message_id]["text"])
            self.assertFalse(self.sent[message_id]["reply_markup"]["inline_keyboard"])
        await self.click(notice, button["callback_data"].removeprefix("ch:"), "again")
        self.assertIn("на проверке", self.telegram.call.await_args.args[1]["text"])
        self.set_time(MONDAY, "19:01")
        self.restart()
        await self.service.tick()
        for message_id in (card, notice):
            self.assertIn("⏳ Убрать в своей комнате", self.sent[message_id]["text"])
            self.assertNotIn("❌", self.sent[message_id]["text"])
        self.assertNotIn("room", self.service.state.marks(MONDAY))
        self.service.work.mkdir()
        self.inspect.return_value = result("room")
        await self.service._review_photo(self.service.state.next_photo())
        await self.service.tick()
        self.assertEqual(self.inspect.await_args.kwargs, {"target": "room"})
        self.assertIn("room", self.service.state.marks(MONDAY))
        self.assertIn("✅ Убрать в своей комнате", self.sent[card]["text"])
        self.assertIn("всё отмечено", self.sent[notice]["text"])
        self.assert_haiku(
            self.sent[self.publication("photo-result", "10")]["text"], CHORES_POSITIVE
        )
        self.assertEqual(self.sent[notice]["reply_markup"]["inline_keyboard"], [])

    async def test_general_reminder_button_only_works_on_the_right_message_and_day(self):
        self.set_time(MONDAY, "18:30")
        await self.service.tick()
        general = self.publication("child", MONDAY)
        afternoon = self.publication("deadline", f"{MONDAY}:1900")
        buttons = self.sent[general]["reply_markup"]["inline_keyboard"]
        self.assertEqual(len(buttons), 3)
        table, second, faucets = [row[0]["callback_data"].removeprefix("ch:") for row in buttons]
        await self.click(afternoon, table, "wrong-reminder")
        await self.click(general, second, "stranger", user=999)
        self.assertFalse(self.service.state.marks(MONDAY))
        self.set_time(MONDAY, "20:05")
        await self.click(general, table, "table")
        await self.service.tick()
        self.assertEqual(self.service.state.marks(MONDAY), {"table1"})
        self.assertEqual(len(self.sent[general]["reply_markup"]["inline_keyboard"]), 2)
        self.set_time("2026-12-08", "08:00")
        await self.click(general, faucets, "old-day")
        self.assertEqual(self.service.state.marks(MONDAY), {"table1"})

    async def test_no_deadline_reminder_for_completed_expired_or_weekend_sections(self):
        for item in ("read", "verse", "pray", "care", "stretch"):
            self.service.state.mark(MONDAY, item)
        for day, value in (
            (MONDAY, "12:30"),
            (MONDAY, "19:00"),
            ("2026-12-08", "13:00"),
            (SUNDAY, "12:30"),
            (SUNDAY, "18:30"),
        ):
            with self.subTest(day=day, value=value):
                self.set_time(day, value)
                await self.service.tick()
                for deadline in ("1300", "1900"):
                    self.assertIsNone(
                        self.service.state.publication("deadline", f"{day}:{deadline}")
                    )
        self.assertIn("Почитать Библию", self.sent[self.publication("child", SUNDAY)]["text"])

    async def test_late_rejection_reopens_only_that_task_for_ten_minutes(self):
        self.set_time(MONDAY, "12:45")
        await self.service.tick()
        card = self.publication("task", f"{MONDAY}:care")
        notice = self.publication("deadline", f"{MONDAY}:1300")
        self.service.work.mkdir()
        self.inspect.return_value = result(unclear=("care",))
        await self.message(10, "", user=CHILD, photo="first", reply=card)
        await self.service.tick()
        self.assertIn("⏳ Умыться", self.sent[card]["text"])
        await self.service._review_photo(self.service.state.next_photo())
        await self.service.tick()
        self.assertIn("⬜ Умыться", self.sent[card]["text"])
        self.assertIsNone(self.service.state.retry_for_photo(10))
        self.assertTrue(self.sent[card]["reply_markup"]["inline_keyboard"])
        await self.message(11, "", user=CHILD, photo="retry", reply=card)
        self.set_time(MONDAY, "13:00")
        await self.service.tick()
        self.assertIn("⏳ Умыться", self.sent[notice]["text"])
        self.assertIn("❌ Помолиться", self.sent[notice]["text"])
        self.assertFalse(self.sent[notice]["reply_markup"]["inline_keyboard"])
        await self.service._review_photo(self.service.state.next_photo())
        await self.service.tick()
        rejection = self.publication("photo", "11")
        for message_id in (card, notice, rejection):
            self.assertIn("13:10:00", self.sent[message_id]["text"])
        self.assertIn("10 минут", self.sent[rejection]["text"])
        self.assert_haiku(self.sent[rejection]["text"], CHORES_NEGATIVE)
        [[button]] = self.sent[notice]["reply_markup"]["inline_keyboard"]
        self.assertEqual(button["text"], "📷 Утренний уход")
        self.assertIn("❌ Выписать стих", self.sent[notice]["text"])
        self.restart()
        self.set_time(MONDAY, "13:09")
        await self.click(notice, button["callback_data"].removeprefix("ch:"), "retry")
        prompt = self.publication("task-photo", f"{MONDAY}:care:{CHILD}:retry")
        await self.message(12, "", user=CHILD, photo="bad-retry", reply=prompt)
        await self.service.tick()
        await self.service._review_photo(self.service.state.next_photo())
        await self.service.tick()
        self.assertIsNone(self.service.state.retry_for_photo(12))
        self.assertIn("13:10:00", self.sent[card]["text"])
        self.set_time(MONDAY, "13:10")
        await self.message(13, "", user=CHILD, photo="late", reply=card)
        await self.service.tick()
        self.assertIsNone(self.service.state.next_photo())
        for message_id in (card, notice):
            self.assertIn("❌ Умыться", self.sent[message_id]["text"])
            self.assertFalse(self.sent[message_id]["reply_markup"]["inline_keyboard"])

    async def test_retry_uses_rejection_time_and_accepts_a_delayed_reply_after_restart(self):
        self.set_time(MONDAY, "18:59")
        await self.service.tick()
        card = self.publication("task", f"{MONDAY}:room")
        await self.message(10, "", user=CHILD, photo="room", reply=card)
        await self.service.tick()
        self.service.work.mkdir()
        self.inspect.return_value = result(unclear=("room",))
        self.set_time(MONDAY, "19:04")
        self.moment = self.moment.replace(second=27)
        await self.service._review_photo(self.service.state.next_photo())
        self.restart()
        await self.service.tick()
        rejection = self.publication("photo", "10")
        self.assertIn("19:14:27", self.sent[rejection]["text"])
        self.set_time(MONDAY, "19:02")
        before_rejection = self.moment
        self.set_time(MONDAY, "19:14")
        last_second = self.moment.replace(second=26)
        self.set_time(MONDAY, "19:18")
        await self.service.tick()
        self.assertIn("❌ Убрать в своей комнате", self.sent[card]["text"])
        await self.message(
            11, "", user=CHILD, photo="too-early", reply=card, sent_at=before_rejection
        )
        await self.message(12, "", user=CHILD, photo="fixed", reply=rejection, sent_at=last_second)
        await self.service.tick()
        self.assertEqual(self.service.state.photo(11)["status"], "rejected")
        self.assertIn("⏳ Убрать в своей комнате", self.sent[card]["text"])
        self.inspect.return_value = result("room")
        await self.service._review_photo(self.service.state.next_photo())
        await self.service.tick()
        self.assertEqual(self.service.state.marks(MONDAY), {"room"})
        self.assertIn("✅ Убрать в своей комнате", self.sent[card]["text"])

    async def test_retry_after_midnight_stays_with_original_day_and_delays_grade(self):
        await self.service.tick()
        for item in self.service.state.published_tasks(MONDAY) - {"room"}:
            self.service.state.mark(MONDAY, item)
        card = self.publication("task", f"{MONDAY}:room")
        await self.message(10, "", user=CHILD, photo="room", reply=card)
        await self.service.tick()
        self.service.work.mkdir()
        self.inspect.return_value = result(unclear=("room",))
        self.set_time(MONDAY, "23:58")
        await self.service._review_photo(self.service.state.next_photo())
        await self.service.tick()
        tuesday = "2026-12-08"
        self.set_time(tuesday, "00:03")
        self.restart()
        await self.service.tick()
        self.assertEqual(self.service.state.grades(MONDAY, MONDAY), {})
        await self.click(card, f"mark:{MONDAY}:room", "night")
        prompt = self.publication("task-photo", f"{MONDAY}:room:{CHILD}:night")
        await self.message(11, "", user=CHILD, photo="clean", reply=prompt)
        await self.service.tick()
        self.set_time(tuesday, "00:10")
        self.inspect.return_value = result("room")
        await self.service._review_photo(self.service.state.next_photo())
        await self.service.tick()
        self.assertEqual(self.service.state.grades(MONDAY, MONDAY), {MONDAY: "+"})
        self.assertEqual(self.service.state.marks(tuesday), set())

    async def test_photo_deadline_uses_message_time_even_when_review_crosses_deadline(self):
        self.set_time(MONDAY, "12:59")
        await self.service.tick()
        card = self.publication("task", f"{MONDAY}:care")
        await self.message(10, "", user=CHILD, photo="care", reply=card)
        await self.service.tick()
        self.service.work.mkdir()

        async def slow_review(*args, **kwargs):
            self.set_time(MONDAY, "13:00")
            return result("care")

        self.inspect.side_effect = slow_review
        await self.service._review_photo(self.service.state.next_photo())
        await self.message(11, "", photo="late-care", reply=card)
        await self.message(12, "Дело", photo="late-verse")
        await self.service.tick()
        self.assertIsNone(self.service.state.publication("photo-start", "11"))
        self.inspect.side_effect = None
        self.inspect.return_value = result("verse")
        await self.service._review_photo(self.service.state.next_photo())
        await self.service.tick()
        self.assertEqual(self.inspect.await_count, 2)
        self.assertEqual(self.service.state.marks(MONDAY), {"care"})
        self.assertIn("✅ Умыться", self.sent[card]["text"])
        self.assertFalse(self.sent[card]["reply_markup"]["inline_keyboard"])
        for photo_id in ("11", "12"):
            self.assertIn("истёк", self.sent[self.publication("photo", photo_id)]["text"])

    async def test_photo_choice_uses_deadlines_at_submission_for_each_section(self):
        self.set_time(MONDAY, "13:00")
        self.inspect.return_value = result("care", "room")
        await self.message(11, "Дело", photo="ambiguous")
        await self.service.tick()
        self.service.work.mkdir()
        await self.service._review_photo(self.service.state.next_photo())
        await self.service.tick()
        notice = self.publication("photo", "11")
        self.set_time(MONDAY, "19:00")
        await self.click(notice, "photo:11:care", "expired-choice")
        await self.service.tick()
        choices = self.sent[notice]["reply_markup"]["inline_keyboard"]
        self.assertEqual([row[0]["text"] for row in choices], ["Убрать комнату", "Убрать со стола"])
        await self.click(notice, "photo:11:room", "on-time-room")
        await self.service.tick()
        self.assertEqual(self.service.state.marks(MONDAY), {"room"})
        self.assertFalse(self.sent[notice]["reply_markup"]["inline_keyboard"])

    async def test_delayed_telegram_delivery_uses_original_time_for_captioned_photo(self):
        self.set_time(MONDAY, "12:59")
        sent_at = self.moment.replace(second=59)
        self.set_time(MONDAY, "13:05")
        await self.message(11, "Дело", user=CHILD, photo="verse", sent_at=sent_at)
        await self.service.tick()
        self.service.work.mkdir()
        self.inspect.return_value = result("verse")
        await self.service._review_photo(self.service.state.next_photo())
        self.assertEqual(self.service.state.marks(MONDAY), {"verse"})

    async def test_midnight_grading_waits_for_a_queued_photo(self):
        await self.service.tick()
        for item in self.service.state.published_tasks(MONDAY) - {"room"}:
            self.service.state.mark(MONDAY, item)
        self.set_time(MONDAY, "18:59")
        card = self.publication("task", f"{MONDAY}:room")
        await self.message(10, "", user=CHILD, photo="room-image", reply=card)
        await self.service.tick()
        notice = self.publication("deadline", f"{MONDAY}:1900")
        self.set_time(MONDAY, "20:00")
        await self.service.tick()
        parents = self.publication("parents", MONDAY)
        self.assertIn("⏳ Убрать в своей комнате", self.sent[parents]["text"])
        self.set_time("2026-12-08", "00:01")
        self.restart()
        await self.service.tick()
        self.assertEqual(self.service.state.grades(MONDAY, MONDAY), {})
        self.service.work.mkdir()
        self.inspect.return_value = result("room")
        await self.service._review_photo(self.service.state.next_photo())
        await self.service.tick()
        self.assertEqual(self.service.state.grades(MONDAY, MONDAY), {MONDAY: "+"})
        self.assertIn("✅ Убрать в своей комнате", self.sent[card]["text"])
        self.assertIn("всё отмечено", self.sent[notice]["text"])
        self.assertIn("Все дела отмечены", self.sent[parents]["text"])

    async def test_faucets_can_be_marked_without_photo_on_saturday(self):
        saturday = "2026-12-12"
        self.set_time(saturday, "08:10")
        await self.service.tick()
        message_id = self.publication("task", f"{saturday}:faucets")
        self.assertIn(
            "⬜ Умыться, почистить зубы и причесаться, нанести эмолент",
            self.sent[self.publication("task", f"{saturday}:care")]["text"].splitlines(),
        )
        button = {"text": "Отметить", "callback_data": f"ch:mark:{saturday}:faucets"}
        self.assertIn([button], self.sent[message_id]["reply_markup"]["inline_keyboard"])
        await self.click(message_id, f"mark:{saturday}:faucets", "wipe-faucets")
        await self.service.tick()
        self.assertIn("✅ Протереть все краны", self.sent[message_id]["text"].splitlines())
        self.assertEqual(
            self.sent[message_id]["reply_markup"]["inline_keyboard"][0][0]["text"], "Снять отметку"
        )

    async def test_weekend_and_catchup_send_only_current_reminder_then_weekly_total(self):
        await self.service.tick()
        self.assertTrue(await self.message(7, "Пн +"))
        self.assertFalse(await self.message(8, "Поведение -", user=CHILD))
        self.assertTrue(await self.message(9, "Поведение -"))
        self.set_time(SUNDAY, "20:10")
        self.restart()
        await self.service.tick()
        tasks = self.service.state.published_tasks(SUNDAY)
        today = "\n".join(
            self.sent[self.publication("task", f"{SUNDAY}:{key}")]["text"] for key in tasks
        )
        self.assertIn(
            "⬜ Умыться, почистить зубы и причесаться, нанести эмолент", today.splitlines()
        )
        self.assertNotIn("⬜ Нанести эмолент", today.splitlines())
        for excluded in (
            "Интерактивы",
            "домашку",
            "комнате",
            "душ",
            "со стола",
            "шахматами",
            "краны",
        ):
            self.assertNotIn(excluded, today)
        self.assertIsNone(self.service.state.publication("child", SUNDAY))
        parents = self.publication("parents", SUNDAY)
        self.assertIn(
            f'<a href="tg://user?id={PARENT}">папа</a>, <a href="tg://user?id={MOTHER}">мама</a>',
            self.sent[parents]["text"],
        )
        await self.click(parents, f"grade:{SUNDAY}:+", "child-grade")
        self.assertNotIn(SUNDAY, self.service.state.grades(MONDAY, SUNDAY))
        await self.click(parents, f"grade:{SUNDAY}:+", "parent-grade", PARENT)
        self.set_time(SUNDAY, "22:01")
        await self.service.tick()
        self.assertIsNone(self.service.state.publication("grade", "callback:child-grade"))
        confirmation = self.sent[self.publication("grade", "callback:parent-grade")]
        self.assertIn("13.12 — + (40 ₽ в итог недели)", confirmation["text"])
        self.assertEqual(confirmation["reply_parameters"]["message_id"], parents)
        weekly = self.publication("weekly", MONDAY)
        self.assertIn("Пн + · Вт —", self.sent[weekly]["text"])
        self.assertIn("Всего 80 ₽", self.sent[weekly]["text"])
        self.set_time("2026-12-14", "00:05")
        self.restart()
        await self.message(13, "Вс -", reply=weekly)
        await self.service.tick()
        self.assertEqual(self.publication("weekly", MONDAY), weekly)
        self.assertIn("Всего 40 ₽", self.sent[weekly]["text"])

    async def test_midnight_grades_completed_sunday_and_updates_weekly_total(self):
        self.set_time(SUNDAY, "23:59")
        await self.service.tick()
        checklist = self.publication("list", SUNDAY)
        for item in ("read", "verse", "pray", "care", "stretch"):
            self.service.state.mark(SUNDAY, item)
        await self.service.tick()
        weekly = self.publication("weekly", MONDAY)
        self.assertIn("предварительный итог недели", self.sent[weekly]["text"])
        self.assertEqual(self.service.state.grades(SUNDAY, SUNDAY), {})

        self.set_time("2026-12-14", "00:00")
        self.restart()
        await self.service.tick()
        self.assertEqual(self.service.state.grades(SUNDAY, SUNDAY), {SUNDAY: "+"})
        confirmation = self.sent[self.publication("grade", f"auto:{SUNDAY}")]
        self.assertIn("автоматическая оценка за 13.12 — +", confirmation["text"])
        self.assert_haiku(confirmation["text"], CHORES_POSITIVE)
        self.assertEqual(confirmation["reply_parameters"]["message_id"], checklist)
        self.assertEqual(self.publication("weekly", MONDAY), weekly)
        self.assertNotIn("предварительный", self.sent[weekly]["text"])
        self.assertIn("Всего 240 ₽", self.sent[weekly]["text"])

        await self.message(10, "Вс -", reply=weekly)
        await self.service.tick()
        self.assertEqual(self.service.state.grades(SUNDAY, SUNDAY), {SUNDAY: "-"})
        self.assertIn("Всего 200 ₽", self.sent[weekly]["text"])

    async def test_catchup_grades_only_missing_scores_for_published_checklists(self):
        await self.service.tick()
        tuesday = "2026-12-08"
        self.set_time(tuesday, "20:00")
        await self.service.tick()
        self.assertTrue(await self.message(10, "Вт +"))
        thursday = "2026-12-10"
        self.set_time(thursday, "06:00")
        self.restart()
        await self.service.tick()

        self.assertEqual(self.service.state.grades(MONDAY, thursday), {MONDAY: "-", tuesday: "+"})
        confirmation = self.sent[self.publication("grade", f"auto:{MONDAY}")]
        self.assertIn("автоматическая оценка за 07.12 — −", confirmation["text"])
        self.assert_haiku(confirmation["text"], CHORES_NEGATIVE)
        sent = dict(self.sent)
        await self.service.tick()
        self.assertEqual(self.sent, sent)

    async def test_catchup_grades_an_older_week_using_the_original_checklist(self):
        old_checklist = [("Утром", [Chore("read", "Почитать Библию", "Почитать Библию")])]
        with patch("gerasibot.chores.checklist", return_value=old_checklist):
            await self.service.tick()
            self.service.state.mark(MONDAY, "read")
            await self.service.tick()
        self.set_time("2026-12-28", "06:00")
        self.restart()
        await self.service.tick()
        self.assertEqual(self.service.state.grades(MONDAY, MONDAY), {MONDAY: "+"})

    async def test_issued_legacy_list_stays_usable_until_end_of_day(self):
        sections = [("Утром", [Chore("pray", "Помолиться", "Помолиться")])]
        await self.service._publish_legacy_list(self.moment.date(), sections, set(), 0)
        message_id = self.publication("list", MONDAY)
        self.restart()
        await self.click(message_id, f"mark:{MONDAY}:pray", "legacy-prayer")
        await self.service.tick()
        self.assertIn("✅ Помолиться", self.sent[message_id]["text"])
        self.assertEqual(set(self.sent), {message_id, self.publication("mother-question", MONDAY)})

    async def test_missed_deadline_counts_against_legacy_grade_after_restart(self):
        sections = [("Утром до уроков", [Chore("pray", "Помолиться", "Помолиться")])]
        await self.service._publish_legacy_list(self.moment.date(), sections, set(), 0)
        message_id = self.publication("list", MONDAY)
        self.set_time(MONDAY, "13:00")
        await self.click(message_id, f"mark:{MONDAY}:pray", "late-prayer")
        with patch("gerasibot.chores.checklist", return_value=sections):
            await self.service.tick()
        self.assertIn("❌ Помолиться", self.sent[message_id]["text"])
        self.set_time("2026-12-08", "00:00")
        self.restart()
        await self.service.tick()
        self.assertEqual(self.service.state.grades(MONDAY, MONDAY), {MONDAY: "-"})

    async def test_confirmation_for_text_grades_retries_after_restart_without_duplicates(self):
        tuesday = "2026-12-08"
        self.set_time(tuesday, "09:00")
        self.assertTrue(await self.message(10, "Пн +, Вт -", user=MOTHER))
        self.assertEqual(self.service.state.grades(MONDAY, tuesday), {MONDAY: "+", tuesday: "-"})

        async def rate_limit(method, params):
            if method == "sendMessage" and "оценки записаны" in params["text"]:
                raise UserError("TELEGRAM_429", "rate limit", retry_after=60)
            return await self.telegram_call(method, params)

        self.telegram.call.side_effect = rate_limit
        with self.assertLogs("gerasibot.chores", level="WARNING"):
            await self.service.tick()
        self.set_time(tuesday, "09:01")
        self.restart()
        self.telegram.call.side_effect = self.telegram_call
        await self.service.tick()

        confirmation = self.sent[self.publication("grade", "message:10")]
        self.assertEqual(confirmation["chat_id"], CHAT)
        self.assertEqual(confirmation["reply_parameters"]["message_id"], 10)
        self.assertIn(f'<a href="tg://user?id={MOTHER}">мама</a>', confirmation["text"])
        self.assertIn("07.12 — + (40 ₽ в итог недели)\n08.12 — −", confirmation["text"])
        self.assertNotIn("<i>", confirmation["text"])
        sent = set(self.sent)
        await self.message(10, "Пн +, Вт -", user=MOTHER)
        await self.service.tick()
        self.assertEqual(set(self.sent), sent)

    async def test_photo_button_opens_targeted_reply_and_updates_the_card(self):
        await self.service.tick()
        card = self.publication("task", f"{MONDAY}:care")
        button = self.sent[card]["reply_markup"]["inline_keyboard"][0][0]
        self.assertEqual(button["text"], "📷 Прикрепить фото")
        await self.click(card, f"mark:{MONDAY}:care", "attach", user=PARENT)
        prompt = self.publication("task-photo", f"{MONDAY}:care:{PARENT}:attach")
        self.assertEqual(
            self.sent[prompt]["reply_markup"], {"force_reply": True, "selective": True}
        )
        self.assertEqual(self.sent[prompt]["reply_parameters"]["message_id"], card)
        self.assertEqual(self.service.state.marks(MONDAY), set())

        self.restart()
        self.assertFalse(await self.message(10, "", user=CHILD, photo="other", reply=prompt))
        self.assertTrue(await self.message(11, "", photo="care-image", reply=prompt))
        await self.service.tick()
        self.service.work.mkdir()
        self.inspect.return_value = result("care")
        await self.service._review_photo(self.service.state.next_photo())
        self.assertEqual(self.inspect.await_args.kwargs, {"target": "care"})
        await self.service.tick()
        self.assertIn("✅ Умыться", self.sent[card]["text"])
        self.assertEqual(
            self.sent[card]["reply_markup"]["inline_keyboard"][0][0]["text"], "✅ Фото принято"
        )
        self.assertEqual(self.service.state.marks(MONDAY), {"care"})

    async def test_only_selected_group_photos_are_reviewed_and_duplicate_cannot_clear_two(self):
        self.assertFalse(await self.message(11, "другое", user=CHILD, photo="image-a"))
        self.assertFalse(await self.message(12, "Дело", user=999, photo="image-a"))
        self.assertFalse(await self.message(13, "Дело", photo="image-a", chat=-123))
        self.assertFalse(await self.message(17, "другое", photo="image-a"))
        self.assertTrue(await self.message(14, "Дело", user=CHILD, photo="image-a"))
        await self.service.tick()
        start = self.publication("photo-start", "14")
        self.assertIn("Начинаю проверку", self.sent[start]["text"])
        self.assertEqual(self.sent[start]["reply_parameters"]["message_id"], 14)
        started = asyncio.Event()

        async def interrupted(*args):
            started.set()
            await asyncio.Event().wait()

        self.inspect.side_effect = interrupted
        worker = asyncio.create_task(self.service._run_photo_queue())
        try:
            await asyncio.wait_for(started.wait(), 2)
        finally:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)
        self.restart()
        self.inspect.side_effect = None
        self.service.work.mkdir(exist_ok=True)
        await self.service._review_photo(self.service.state.next_photo())
        self.restart()
        await self.service.tick()
        self.assertEqual(self.service.state.marks(MONDAY), {"table1"})
        self.assertEqual(start, self.publication("photo-start", "14"))
        first_result = self.publication("photo-result", "14")
        self.assertIn("дело отмечено — убрать со стола · 1-й раз", self.sent[first_result]["text"])
        # Same Telegram delivery, followed by resubmission as a new message.
        await self.message(14, "Дело", user=CHILD, photo="image-a")
        await self.service.tick()
        self.assertIsNone(self.service.state.next_photo())
        self.assertTrue(await self.message(15, "дело", photo="image-a"))
        await self.service.tick()
        await self.service._review_photo(self.service.state.next_photo())
        self.assertEqual(self.service.state.marks(MONDAY), {"table1"})
        await self.message(16, "Дело", user=CHILD, photo="image-b")
        await self.service.tick()
        await self.service._review_photo(self.service.state.next_photo())
        await self.service.tick()
        self.assertEqual(self.service.state.marks(MONDAY), {"table1", "table2"})
        second_result = self.publication("photo-result", "16")
        self.assertIn("дело отмечено — убрать со стола · 2-й раз", self.sent[second_result]["text"])
        self.assertIsNone(self.service.state.publication("photo-result", "15"))
        self.restart()
        sent = set(self.sent)
        await self.service.tick()
        self.assertEqual(sent, set(self.sent))

    async def test_ambiguous_photo_needs_choice_without_marking_other_items(self):
        self.inspect.return_value = result("care", "stretch")
        await self.message(11, "Дело", user=CHILD, photo="image-a")
        await self.service.tick()
        self.service.work.mkdir()
        await self.service._review_photo(self.service.state.next_photo())
        await self.service.tick()
        notice = self.publication("photo", "11")
        self.assertIn("какое дело на этом фото?", self.sent[notice]["text"])
        self.assertEqual(self.service.state.marks(MONDAY), set())
        self.restart()
        await self.click(notice, "photo:11:care", "pick")
        await self.service.tick()
        self.assertEqual(self.service.state.marks(MONDAY), {"care"})
        self.assertFalse(self.sent[notice]["reply_markup"]["inline_keyboard"])
        confirmation = self.publication("photo-result", "11")
        self.assertIn("дело отмечено — утренний уход", self.sent[confirmation]["text"])

    async def test_choice_rechecks_task_that_photo_classifier_did_not_suggest(self):
        self.inspect.return_value = result(unclear=("room", "table"))
        self.assertTrue(await self.message(11, "Дело", photo="image-a"))
        self.restart()
        await self.service.tick()
        start = self.publication("photo-start", "11")
        self.assertIn(f"tg://user?id={PARENT}", self.sent[start]["text"])
        self.assertEqual(self.sent[start]["reply_parameters"]["message_id"], 11)
        self.service.work.mkdir()
        await self.service._review_photo(self.service.state.next_photo())
        await self.service.tick()
        notice = self.publication("photo", "11")
        self.assertIn(f"tg://user?id={PARENT}", self.sent[notice]["text"])
        choices = self.sent[notice]["reply_markup"]["inline_keyboard"]
        self.assertIn("Утренний уход", [row[0]["text"] for row in choices])

        self.set_time(MONDAY, "13:01")
        await self.click(notice, "photo:11:care", "pick", PARENT)
        await self.service.tick()
        self.assertIn("проверяю фото для дела «Утренний уход»", self.sent[notice]["text"])
        self.assertIn("⏳ Умыться", self.sent[self.publication("task", f"{MONDAY}:care")]["text"])
        self.assertEqual(self.service.state.marks(MONDAY), set())
        self.restart()
        self.inspect.return_value = result("care")
        photo = self.service.state.next_photo()
        self.assertEqual(photo["file_id"], "image-a")
        await self.service._review_photo(photo)
        self.assertEqual(self.inspect.await_args.kwargs, {"target": "care"})
        await self.service.tick()
        self.assertEqual(self.service.state.marks(MONDAY), {"care"})
        confirmation = self.publication("photo-result", "11")
        self.assertIn(f"tg://user?id={PARENT}", self.sent[confirmation]["text"])
        self.assertIn("дело отмечено — утренний уход", self.sent[confirmation]["text"])
        self.assertIn("✅ Умыться", self.sent[self.publication("task", f"{MONDAY}:care")]["text"])
        self.assertIsNone(self.service.state.photo(11)["file_id"])

    async def test_legacy_question_rechecks_original_photo_without_marking_if_it_fails(self):
        self.inspect.return_value = result(unclear=("room",))
        await self.message(11, "Дело", user=CHILD, photo="legacy-image")
        await self.service.tick()
        self.service.work.mkdir()
        await self.service._review_photo(self.service.state.next_photo())
        # Older waiting records had no sender column and did not retain the Telegram file ID.
        with self.service.state.db:
            self.service.state.db.execute("UPDATE photos SET file_id=NULL WHERE id=11")
            self.service.state.db.execute("ALTER TABLE photos DROP COLUMN sender_id")
            self.service.state.db.execute("ALTER TABLE photos DROP COLUMN sent_at")
        self.restart()
        await self.service.tick()
        notice = self.publication("photo", "11")
        await self.click(
            notice,
            "photo:11:care",
            "pick",
            original={
                "message_id": 11,
                "chat": {"id": CHAT},
                "from": {"id": CHILD},
                "photo": [{"file_id": "legacy-image", "width": 10, "height": 10}],
            },
        )
        self.inspect.return_value = result("table", unclear=("care",))
        await self.service._review_photo(self.service.state.next_photo())
        await self.service.tick()
        self.assertEqual(self.service.state.marks(MONDAY), set())
        self.assertIn("Волосы можно оставить распущенными.", self.sent[notice]["text"])

    async def test_uncertain_send_is_not_repeated_and_can_recover_from_its_callback(self):
        async def uncertain(method, params):
            result = await self.telegram_call(method, params)
            if method == "sendMessage" and "⬜ Помолиться" in params["text"]:
                raise UserError("TELEGRAM_NETWORK", "timeout")
            return result

        self.telegram.call.side_effect = uncertain
        with self.assertLogs("gerasibot.chores", level="WARNING"):
            await self.service.tick()
        cards = set(self.sent)
        self.restart()
        self.telegram.call.side_effect = self.telegram_call
        await self.service.tick()
        self.assertEqual(set(self.sent), cards)
        message_id = next(
            key for key, params in self.sent.items() if "⬜ Помолиться" in params["text"]
        )
        await self.click(message_id, f"mark:{MONDAY}:pray", "from-existing")
        await self.service.tick()
        self.assertEqual(self.publication("task", f"{MONDAY}:pray"), message_id)
        self.assertIn("✅ Помолиться", self.sent[message_id]["text"])

    async def test_explicit_rate_limit_retries_but_late_18_hour_reminder_is_skipped(self):
        self.set_time(MONDAY, "18:01")

        async def rate_limit(method, params):
            if method == "sendMessage" and "ещё не отмечено" in params["text"]:
                raise UserError("TELEGRAM_429", "rate limit", retry_after=60)
            return await self.telegram_call(method, params)

        self.telegram.call.side_effect = rate_limit
        with self.assertLogs("gerasibot.chores", level="WARNING"):
            await self.service.tick()
        self.assertEqual(self.service.state.publication("child", MONDAY)["status"], "retry")
        self.set_time(MONDAY, "20:04")
        self.restart()
        self.telegram.call.side_effect = self.telegram_call
        await self.service.tick()
        self.assertIsNone(self.service.state.publication("child", MONDAY)["message_id"])
        self.assertIsNotNone(self.publication("parents", MONDAY))

    async def test_bot_polls_family_photo_and_publishes_mark_in_the_family_chat(self):
        marked = asyncio.Event()
        delivered = False

        async def inspect(_directory, _image):
            self.assertTrue(
                any("Начинаю проверку" in message["text"] for message in self.sent.values())
            )
            return result("verse")

        self.inspect.side_effect = inspect

        async def call(method, params=None):
            nonlocal delivered
            if method == "getMe":
                return {"id": BOT, "username": "family_bot", "can_read_all_group_messages": True}
            if method == "getWebhookInfo":
                return {"url": ""}
            if method == "getChat":
                return {"id": CHAT, "type": "supergroup"}
            if method == "getUpdates":
                self.assertIn("edited_message", params["allowed_updates"])
                if delivered:
                    await marked.wait()
                    raise asyncio.CancelledError
                delivered = True
                return [
                    {
                        "update_id": 1,
                        "message": {
                            "message_id": 1,
                            "date": int(self.moment.timestamp()),
                            "chat": {"id": CHAT, "type": "supergroup"},
                            "from": {"id": CHILD},
                            "caption": "Дело",
                            "photo": [{"file_id": "verse", "width": 10, "height": 10}],
                        },
                    }
                ]
            result = await self.telegram_call(method, params)
            if "дело отмечено — выписать стих" in params.get("text", ""):
                marked.set()
            return result

        self.telegram.call.side_effect = call
        with (
            patch("gerasibot.bot.Telegram", return_value=self.telegram),
            patch("gerasibot.bot.run_daily_scheduler", new_callable=AsyncMock),
            patch("gerasibot.bot.run_lesson_reminder_scheduler", new_callable=AsyncMock),
            patch("gerasibot.bot.PhotoRequests") as private_photos,
            patch(
                "gerasibot.bot.Chores",
                side_effect=lambda telegram, config, bot_id: Chores(
                    telegram,
                    config,
                    bot_id=bot_id,
                    directory=self.directory / "bot",
                    clock=lambda: self.moment,
                    inspect=self.inspect,
                ),
            ),
        ):
            private_photos.return_value.start = AsyncMock()
            private_photos.return_value.aclose = AsyncMock()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(run_bot(replace(CONFIG, token="123:test")), 2)
        self.inspect.assert_awaited_once()
        self.assertTrue(self.sent)
        self.assertTrue(all(message["chat_id"] == CHAT for message in self.sent.values()))
        replies = [message for message in self.sent.values() if message.get("reply_parameters")]
        self.assertEqual([message["reply_parameters"]["message_id"] for message in replies], [1, 1])
        self.assertIn("Начинаю проверку", replies[0]["text"])
        self.assertIn("дело отмечено — выписать стих", replies[1]["text"])
        self.assertTrue(
            any("✅ Выписать стих из Библии" in message["text"] for message in self.sent.values())
        )
