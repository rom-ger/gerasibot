"""Private Telegram menu for parents managing the chore calendar."""

import re

from .holidays import parse_holiday

PAGE_SIZE = 8


def _button(text, action):
    return {"text": text, "callback_data": f"holiday:{action}"}


HOLIDAYS_BUTTON = _button("Каникулы", "list")
ADD_BUTTON = _button("Добавить", "add")


class HolidayMenu:
    def __init__(self, telegram, chores):
        self.telegram = telegram
        self.chores = chores
        self.state = chores.state

    async def _send(self, parent, text, rows):
        await self.telegram.call(
            "sendMessage",
            {"chat_id": parent, "text": text, "reply_markup": {"inline_keyboard": rows}},
        )

    async def _list(self, parent, notice="", page=None):
        self.state.set_holiday_prompt(parent)
        today = self.chores.now().date()
        entries = list(self.state.holidays().items())
        last_page = max(0, (len(entries) - 1) // PAGE_SIZE)
        if page is None:
            page = sum(period.end < today for _, period in entries) // PAGE_SIZE
        page = min(page, last_page)
        title = "Каникулы · дела как в субботу, по воскресеньям — только утренние."
        if entries:
            title += "\nВыберите дату, чтобы изменить или удалить запись."
        else:
            title += "\nПока нет записей."
        rows = [[ADD_BUTTON]]
        for key, period in entries[page * PAGE_SIZE : (page + 1) * PAGE_SIZE]:
            label = f"{period} · сейчас" if period.start <= today <= period.end else str(period)
            rows.append([_button(label, f"open:{key}")])
        nav = []
        if page:
            nav.append(_button("← Раньше", f"list:{page - 1}"))
        if page < last_page:
            nav.append(_button("Позже →", f"list:{page + 1}"))
        if nav:
            rows.append(nav)
        await self._send(parent, f"{notice}\n\n{title}" if notice else title, rows)

    async def _prompt(self, parent, key=None, error=""):
        if key is not None:
            period = self.state.holidays().get(key)
            if period is None:
                await self._list(parent, "Эту запись уже изменили или удалили.")
                return
            title = f"Чем заменить {period}? Введите одну дату или период."
        else:
            title = "Введите дату или период. Несколько записей разделите запятыми."
        text = (
            f"{title}\n\nПримеры\n• сегодня, завтра, 23.12\n• 23–31 декабря\n"
            "• 23.12.2026–10.01.2027\n• с 23 декабря по 10 января\n\n"
            "Обе даты входят в каникулы. Без года берётся текущий или ближайший "
            "предстоящий период. Для отмены отправьте /cancel."
        )
        result = await self.telegram.call(
            "sendMessage",
            {
                "chat_id": parent,
                "text": f"{error}\n\n{text}" if error else text,
                "reply_markup": {"force_reply": True, "input_field_placeholder": "Дата или период"},
            },
        )
        self.state.set_holiday_prompt(parent, result["message_id"], key)

    async def callback(self, parent, callback):
        await self.telegram.call("answerCallbackQuery", {"callback_query_id": callback["id"]})
        action = callback["data"].removeprefix("holiday:")
        if action == "add":
            await self._prompt(parent)
            return
        if match := re.fullmatch(r"list(?::([0-9]+))?", action):
            await self._list(parent, page=int(match[1]) if match[1] else None)
            return
        match = re.fullmatch(r"(open|edit|delete|confirm):([0-9]+)", action)
        if not match:
            await self._list(parent)
            return
        action, key = match[1], int(match[2])
        period = self.state.holidays().get(key)
        if period is None:
            await self._list(parent, "Эту запись уже изменили или удалили.")
        elif action == "edit":
            await self._prompt(parent, key)
        elif action == "confirm":
            self.state.change_holidays(self.chores.now().date().isoformat(), [], replace_id=key)
            self.chores.changed.set()
            await self._list(parent, f"Удалены каникулы на {period}.")
        else:
            self.state.set_holiday_prompt(parent)
            if action == "delete":
                text = f"Удалить каникулы на {period}?"
                buttons = [_button("Да, удалить", f"confirm:{key}"), _button("Отмена", "list")]
            else:
                text = f"Каникулы на {period}"
                buttons = [_button("Изменить", f"edit:{key}"), _button("Удалить", f"delete:{key}")]
            await self._send(parent, text, [buttons, [HOLIDAYS_BUTTON]])

    async def message(self, parent, message):
        text = message["text"].strip()
        if text.lower() == "каникулы":
            await self._list(parent)
            return True
        prompt = self.state.holiday_prompt(parent)
        if not prompt:
            return False
        if text == "/cancel":
            await self._list(parent, "Ввод отменён.")
            return True
        if text.startswith("/"):
            self.state.set_holiday_prompt(parent)
            return False
        reply = message.get("reply_to_message")
        if reply and reply.get("message_id") != prompt["message_id"]:
            return False
        key = prompt["holiday_id"]
        today = self.chores.now().date()
        try:
            parts = re.split(r"[,;\n]+", text)
            if key is not None and len(parts) != 1:
                raise ValueError("Для замены укажите только одну дату или период.")
            periods = [parse_holiday(part, today) for part in parts]
            self.state.change_holidays(today.isoformat(), periods, replace_id=key)
        except ValueError as error:
            await self._prompt(parent, key, str(error))
            return True
        self.chores.changed.set()
        if len(periods) > PAGE_SIZE:
            notice = f"Каникулы сохранены. Добавлено записей — {len(periods)}."
        else:
            notice = f"Каникулы сохранены на {', '.join(map(str, periods))}."
        await self._list(parent, notice)
        return True
