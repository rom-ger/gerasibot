"""Calendar and photo criteria for Ирэна's chores."""

from dataclasses import dataclass
from datetime import date, datetime, time

WEEKDAYS = ("Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс")
BEFORE_SCHOOL = "Утром до уроков"
AFTER_SCHOOL = "После уроков до ужина"
DEADLINES = {BEFORE_SCHOOL: time(13), AFTER_SCHOOL: time(19)}

PHOTO_CRITERIA = {
    "verse": "Разборчиво записанный библейский стих.",
    "stretch": "Видно хотя бы одну ногу, вытянутую по полу.",
    "care": (
        "Хорошо видно лицо и улыбку. Волосы не выглядят явно растрёпанными. "
        "Подходят и распущенные, и собранные волосы."
    ),
    "room": "Видно пол комнаты и на видимой части нет разбросанных игрушек.",
    "table": "Виден стол, на нём нет грязи и лишней посуды.",
}
PHOTO_LABELS = {
    "verse": "Выписать стих",
    "stretch": "Растяжка",
    "care": "Утренний уход",
    "room": "Убрать комнату",
    "table": "Убрать со стола",
}
PHOTO_TIPS = {
    "verse": "Покажи записанный стих так, чтобы его можно было прочитать.",
    "stretch": "Покажи хотя бы одну ногу, вытянутую по полу.",
    "care": "Покажи улыбающееся лицо и нерастрёпанные волосы. Волосы можно оставить распущенными.",
    "room": "Покажи участок пола комнаты без разбросанных игрушек.",
    "table": "Покажи чистый стол без лишней посуды.",
}
PHOTO_RESULTS = ("meets", "unclear", "absent")
PHOTO_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        item: {"type": "string", "enum": list(PHOTO_RESULTS)} for item in PHOTO_CRITERIA
    },
    "required": list(PHOTO_CRITERIA),
}


@dataclass(frozen=True)
class Chore:
    key: str
    label: str
    button: str
    photo_required: bool = False


def checklist(day: date, assignment: str = "", *, holiday=False) -> list[tuple[str, list[Chore]]]:
    weekday = 6 if holiday else day.weekday()
    schoolday = weekday < 5
    care = "Умыться, почистить зубы и причесаться, нанести эмолент"
    sections = [
        (
            BEFORE_SCHOOL if schoolday else "Утром",
            [
                Chore("read", "Почитать Библию", "Почитать Библию"),
                Chore("verse", "Выписать стих из Библии", "Выписать стих", True),
                Chore("pray", "Помолиться", "Помолиться"),
                Chore("care", care, "Утренний уход", True),
                Chore("stretch", "Сделать растяжку", "Растяжка", True),
            ],
        )
    ]
    if schoolday:
        afternoon = [
            Chore("interactive", "Сделать интерактивы", "Интерактивы"),
            Chore("homework", "Сделать школьную домашку", "Школьная домашка"),
            Chore("room", "Убрать в своей комнате", "Убрать комнату", True),
            Chore("shower", "Сходить в душ", "Душ"),
            Chore("emollient", "Нанести эмолент", "Эмолент после уроков"),
        ]
        if weekday in (0, 2, 3):
            afternoon.extend(
                [
                    Chore("chess", "Позаниматься шахматами", "Шахматы"),
                    Chore("mother", assignment or "Сделать дело от мамы", "Дело от мамы"),
                ]
            )
        sections.extend(
            [
                (AFTER_SCHOOL, afternoon),
                (
                    "После еды",
                    [
                        Chore("table1", "Убрать со стола · 1-й раз", "Убрать со стола · 1"),
                        Chore("table2", "Убрать со стола · 2-й раз", "Убрать со стола · 2"),
                    ],
                ),
            ]
        )
    if weekday != 6:
        sections.append(
            ("В течение дня", [Chore("faucets", "Протереть все краны", "Протереть все краны")])
        )
    return sections


def expired_chores(day: date, now: datetime, *, holiday=False) -> dict[str, time]:
    return {
        chore.key: deadline
        for title, chores in checklist(day, holiday=holiday)
        if (deadline := DEADLINES.get(title)) is not None
        if (day, deadline) <= (now.date(), now.time())
        for chore in chores
    }


def photo_targets(day: date, *, holiday=False) -> dict[str, tuple[str, ...]]:
    targets = {"verse": ("verse",), "care": ("care",), "stretch": ("stretch",)}
    if not holiday and day.weekday() < 5:
        targets.update({"room": ("room",), "table": ("table1", "table2")})
    return targets
