"""Short verses for family notifications, grouped by subject and tone."""

from datetime import date
from hashlib import sha256
from pathlib import Path


def _read(name: str) -> tuple[str, ...]:
    path = Path(__file__).with_name(f"{name}.txt")
    return tuple(path.read_text(encoding="utf-8").strip().split("\n\n"))


CHORES_POSITIVE = _read("chores_positive")
CHORES_NEGATIVE = _read("chores_negative")
SCHOOL_POSITIVE = _read("school_positive")
SCHOOL_NEGATIVE = _read("school_negative")


def with_chore_haiku(text: str, key: str, *, positive: bool) -> str:
    # Telegram edits compare the complete body on each tick, including after a restart.
    poems = CHORES_POSITIVE if positive else CHORES_NEGATIVE
    index = int.from_bytes(sha256(key.encode()).digest()) % len(poems)
    return f"{text}\n\n<i>{poems[index]}</i>"


def school_haiku(day: date, *, homework: bool, positive: bool) -> str:
    poems = SCHOOL_POSITIVE if positive else SCHOOL_NEGATIVE
    # Give the two reports different verses and rotate through the collection.
    return poems[(2 * day.toordinal() + int(homework)) % len(poems)]
