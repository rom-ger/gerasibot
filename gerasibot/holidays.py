"""Inclusive date ranges for the family chore calendar."""

import re
from dataclasses import dataclass
from datetime import date, timedelta

_MONTHS = {
    name: number
    for number, names in enumerate(
        (
            "января янв",
            "февраля фев",
            "марта мар",
            "апреля апр",
            "мая май",
            "июня июн",
            "июля июл",
            "августа авг",
            "сентября сен сент",
            "октября окт",
            "ноября ноя",
            "декабря дек",
        ),
        1,
    )
    for name in names.split()
}
_RELATIVE = {"сегодня": 0, "завтра": 1, "послезавтра": 2}
_DATE = (
    r"\d{4}-\d{1,2}-\d{1,2}|\d{1,2}-\d{1,2}-(?:\d{4}|\d{2})|"
    r"\d{1,2}[./]\d{1,2}(?:[./](?:\d{4}|\d{2}))?|"
    rf"\d{{1,2}} (?:{'|'.join(_MONTHS)})(?: (?:\d{{4}}|\d{{2}}))?|" + "|".join(_RELATIVE)
)
_RANGE = re.compile(
    rf"(?:с )?(?P<first>{_DATE}|\d{{1,2}})(?: *(?:[-–—−]|по|до|\.\.) *(?P<last>{_DATE}))?"
)


@dataclass(frozen=True)
class Holiday:
    start: date
    end: date

    def __str__(self):
        if self.start == self.end:
            return f"{self.start:%d.%m.%Y}"
        return f"{self.start:%d.%m.%Y} – {self.end:%d.%m.%Y}"


def _parts(text: str, today: date) -> tuple[int, int, int | None]:
    if text in _RELATIVE:
        day = today + timedelta(days=_RELATIVE[text])
        return day.day, day.month, day.year
    parts = re.split(r"[ ./-]", text)
    if len(parts[0]) == 4:
        parts.reverse()
    day, month, *year = parts
    month = _MONTHS[month] if month in _MONTHS else int(month)
    if not year:
        return int(day), month, None
    return int(day), month, int(year[0]) + (2000 if len(year[0]) == 2 else 0)


def parse_holiday(text: str, today: date) -> Holiday:
    text = " ".join(text.lower().split()).removesuffix(" включительно")
    text = re.sub(r"(?<=[а-я])\.", "", text)
    match = _RANGE.fullmatch(text)
    if not match or (match["first"].isdecimal() and not match["last"]):
        raise ValueError("Укажите дату или период, например 23.12 или 23.12–10.01.")
    first, last = match["first"], match["last"]
    d2, m2, y2 = _parts(last or first, today)
    if first.isdecimal():  # 23–31 декабря
        d1, m1, y1 = int(first), m2, y2
    else:
        d1, m1, y1 = _parts(first, today)
    # Anchor an undated range at its next end, including an ongoing winter break.
    crosses_year = int(m2 < m1)
    if y1 is None and y2 is None:
        y2 = today.year + int((m2, d2) < (today.month, today.day))
    if y1 is None:
        y1 = y2 - crosses_year
    if y2 is None:
        y2 = y1 + crosses_year
    try:
        start, end = date(y1, m1, d1), date(y2, m2, d2)
    except ValueError as error:
        raise ValueError("Такой даты нет. Проверьте день, месяц и год.") from error
    if end < start:
        raise ValueError("Дата окончания должна быть не раньше начала.")
    return Holiday(start, end)
