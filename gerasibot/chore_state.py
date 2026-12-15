"""Transactional state for the family checklist and its Telegram deliveries."""

import json
import sqlite3
from pathlib import Path

from .cookie_bridge import _private_directory

SCHEMA = """
CREATE TABLE IF NOT EXISTS days (
    day TEXT PRIMARY KEY, assignment TEXT NOT NULL DEFAULT '',
    revision INTEGER NOT NULL DEFAULT 0, rendered INTEGER NOT NULL DEFAULT -1
);
CREATE TABLE IF NOT EXISTS marks (
    day TEXT NOT NULL, item TEXT NOT NULL, PRIMARY KEY (day, item)
);
CREATE TABLE IF NOT EXISTS grades (day TEXT PRIMARY KEY, grade TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS no_bonus (week TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS events (id TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS photos (
    id INTEGER PRIMARY KEY, day TEXT NOT NULL, file_id TEXT, unique_id TEXT,
    digest TEXT, status TEXT NOT NULL DEFAULT 'pending', result TEXT, item TEXT, sender_id INTEGER
);
CREATE INDEX IF NOT EXISTS photos_status ON photos (status, id);
CREATE INDEX IF NOT EXISTS photos_day ON photos (day, status);
CREATE TABLE IF NOT EXISTS publications (
    kind TEXT NOT NULL, period TEXT NOT NULL, status TEXT NOT NULL,
    message_id INTEGER, body TEXT, retry_at REAL NOT NULL DEFAULT 0,
    PRIMARY KEY (kind, period)
);
CREATE UNIQUE INDEX IF NOT EXISTS publications_message ON publications (message_id)
    WHERE message_id IS NOT NULL;
CREATE TABLE IF NOT EXISTS checklist_pins (
    bot_id INTEGER NOT NULL, message_id INTEGER NOT NULL, PRIMARY KEY (bot_id, message_id)
);
"""


class ChoreState:
    def __init__(self, path: Path, today: str):
        _private_directory(path.parent)
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        try:
            path.chmod(0o600)
            self.db.executescript(SCHEMA)
            with self.db:
                self.db.execute("BEGIN IMMEDIATE")
                if not any(
                    row["name"] == "sender_id"
                    for row in self.db.execute("PRAGMA table_info(photos)")
                ):
                    self.db.execute("ALTER TABLE photos ADD COLUMN sender_id INTEGER")
                self.db.execute("INSERT OR IGNORE INTO days(day) VALUES (?)", (today,))
                # A crash while sending leaves no way to know if Telegram created a message.
                self.db.execute("UPDATE publications SET status='uncertain' WHERE status='sending'")
        except BaseException:
            self.db.close()
            raise

    def close(self):
        self.db.close()

    def first_day(self):
        return self.db.execute("SELECT MIN(day) FROM days").fetchone()[0]

    def _record(self, event):
        return self.db.execute("INSERT OR IGNORE INTO events VALUES (?)", (event,)).rowcount

    def day(self, day):
        return self.db.execute("SELECT * FROM days WHERE day=?", (day,)).fetchone()

    def marks(self, day):
        return {
            row["item"] for row in self.db.execute("SELECT item FROM marks WHERE day=?", (day,))
        }

    def _changed(self, day):
        self.db.execute(
            """INSERT INTO days(day, revision) VALUES (?, 1)
               ON CONFLICT(day) DO UPDATE SET revision=revision+1""",
            (day,),
        )

    def toggle(self, day, item, event):
        with self.db:
            if not self._record(event):
                return
            deleted = self.db.execute("DELETE FROM marks WHERE day=? AND item=?", (day, item))
            if not deleted.rowcount:
                self.db.execute("INSERT INTO marks VALUES (?, ?)", (day, item))
            self._changed(day)

    def mark(self, day, item):
        with self.db:
            added = self.db.execute(
                "INSERT OR IGNORE INTO marks VALUES (?, ?)", (day, item)
            ).rowcount
            if added:
                self._changed(day)
        return bool(added)

    def assign(self, day, assignment, event):
        with self.db:
            if self._record(event):
                self._changed(day)
                self.db.execute("UPDATE days SET assignment=? WHERE day=?", (assignment, day))

    def dirty_checklists(self):
        return [
            row["day"]
            for row in self.db.execute(
                """SELECT day FROM days JOIN publications
                   ON kind='list' AND period=day AND status='sent'
                   WHERE revision>rendered ORDER BY day"""
            )
        ]

    def rendered(self, day, revision):
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO days(day) VALUES (?)", (day,))
            self.db.execute("UPDATE days SET rendered=? WHERE day=?", (revision, day))

    def grade(self, grades, event, *, text, reply_to):
        with self.db:
            if self._record(event):
                self.db.executemany(
                    """INSERT INTO grades VALUES (?, ?)
                       ON CONFLICT(day) DO UPDATE SET grade=excluded.grade""",
                    grades.items(),
                )
                self._queue_grade_notice(event, text, reply_to)

    def ungraded_checklists(self, before):
        return self.db.execute(
            """SELECT period, message_id, body FROM publications
               WHERE kind='list' AND period<?
                 AND NOT EXISTS (SELECT 1 FROM grades WHERE day=publications.period)
               ORDER BY period""",
            (before,),
        ).fetchall()

    def published_tasks(self, day):
        return {
            row["period"].split(":", 1)[1]
            for row in self.db.execute(
                "SELECT period FROM publications WHERE kind='task' AND period LIKE ? "
                "AND message_id IS NOT NULL",
                (day + ":%",),
            )
        }

    def auto_grade(self, day, grade, *, text, reply_to):
        with self.db:
            inserted = self.db.execute(
                "INSERT OR IGNORE INTO grades(day, grade) VALUES (?, ?)", (day, grade)
            ).rowcount
            if inserted:
                self._queue_grade_notice(f"auto:{day}", text, reply_to)

    def _queue_grade_notice(self, event, text, reply_to):
        self.db.execute(
            """INSERT INTO publications(kind, period, status, body)
               VALUES ('grade', ?, 'retry', ?)""",
            (event, json.dumps({"text": text, "reply_to": reply_to}, ensure_ascii=False)),
        )

    def grade_notices(self, now):
        return self.db.execute(
            """SELECT period, body FROM publications
               WHERE kind='grade' AND status='retry' AND retry_at<=? ORDER BY rowid""",
            (now,),
        ).fetchall()

    def grades(self, first, last):
        return {
            row["day"]: row["grade"]
            for row in self.db.execute(
                "SELECT * FROM grades WHERE day BETWEEN ? AND ?", (first, last)
            )
        }

    def remove_bonus(self, week):
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO no_bonus VALUES (?)", (week,))

    def has_bonus(self, week):
        return not self.db.execute("SELECT 1 FROM no_bonus WHERE week=?", (week,)).fetchone()

    def enqueue_photo(self, message_id, day, file_id, unique_id, sender_id, *, item=None):
        with self.db:
            self.db.execute(
                """INSERT OR IGNORE INTO photos(id, day, file_id, unique_id, sender_id, item)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (message_id, day, file_id, unique_id, sender_id, item),
            )

    def photos_to_start(self, now):
        return self.db.execute(
            """SELECT photos.id, photos.sender_id FROM photos LEFT JOIN publications
               ON kind='photo-start' AND period=CAST(photos.id AS TEXT)
               WHERE photos.status='pending' AND (
                   publications.status IS NULL OR
                   (publications.status='retry' AND retry_at<=?)
               ) ORDER BY photos.id""",
            (now,),
        ).fetchall()

    def next_photo(self):
        return self.db.execute(
            """SELECT photos.* FROM photos JOIN publications
               ON kind='photo-start' AND period=CAST(photos.id AS TEXT)
               WHERE photos.status='pending' AND publications.status IN ('sent','uncertain','failed')
               ORDER BY photos.id LIMIT 1"""
        ).fetchone()

    def photo(self, message_id):
        return self.db.execute("SELECT * FROM photos WHERE id=?", (message_id,)).fetchone()

    def discard_expired_photo_sources(self, first):
        with self.db:
            self.db.execute(
                """UPDATE photos SET file_id=NULL
                   WHERE day<? AND status='waiting' AND file_id IS NOT NULL""",
                (first,),
            )

    def photo_notices(self, first):
        return list(
            self.db.execute(
                """SELECT photos.* FROM photos LEFT JOIN publications AS notice
               ON notice.period=CAST(photos.id AS TEXT) AND notice.kind='photo'
               LEFT JOIN publications AS started
               ON started.period=CAST(photos.id AS TEXT) AND started.kind='photo-start'
               LEFT JOIN publications AS confirmation
               ON confirmation.period=CAST(photos.id AS TEXT) AND confirmation.kind='photo-result'
               WHERE (
                   day>=? AND (
                       photos.status IN ('waiting','rejected') OR
                       (photos.status='pending' AND photos.item IS NOT NULL AND notice.status='sent') OR
                       (photos.status='done' AND (notice.status='sent' OR started.status IS NOT NULL))
                   )
               ) OR (
                   photos.status='marked' AND
                   (day>=? OR confirmation.status IS NULL OR confirmation.status='retry')
               ) ORDER BY photos.id""",
                (first, first),
            )
        )

    def save_photo_result(self, photo, digest, result, status, item=None):
        with self.db:
            self.db.execute(
                """UPDATE photos SET status=?, result=?, digest=?, item=?,
                   file_id=CASE WHEN ?='waiting' THEN file_id ELSE NULL END
                   WHERE id=? AND status='pending'""",
                (status, json.dumps(result), digest, item, status, photo["id"]),
            )

    def complete_photo(self, photo, item, digest, items):
        """Apply one result and its checklist mark in the same transaction."""
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            current = self.photo(photo["id"])
            if current["status"] not in ("pending", "waiting"):
                return
            duplicate = (
                item == "table"
                and self.db.execute(
                    """SELECT 1 FROM photos WHERE day=? AND status IN ('done','marked')
                   AND item='table' AND (digest=? OR unique_id=?)""",
                    (photo["day"], digest, photo["unique_id"]),
                ).fetchone()
            )
            checked = self.marks(photo["day"])
            target = next((key for key in items if key not in checked), None)
            if duplicate:
                status, result = "rejected", "duplicate"
            elif target is None:
                status, result = "done", "already"
            else:
                status, result = "marked", target
                self.db.execute("INSERT INTO marks VALUES (?, ?)", (photo["day"], target))
                self._changed(photo["day"])
            self.db.execute(
                """UPDATE photos SET status=?, result=?, item=?, digest=?, file_id=NULL
                   WHERE id=?""",
                (status, json.dumps(result), item, digest, photo["id"]),
            )

    def queue_photo_choice(self, photo, item, file_id):
        status = "pending" if file_id else "rejected"
        result = None if file_id else json.dumps("source_missing")
        with self.db:
            changed = self.db.execute(
                """UPDATE photos SET status=?, result=?, item=?, file_id=?
                   WHERE id=? AND status='waiting'""",
                (status, result, item, file_id, photo["id"]),
            ).rowcount
        return bool(file_id and changed)

    def publication(self, kind, period):
        return self.db.execute(
            "SELECT * FROM publications WHERE kind=? AND period=?",
            (kind, period),
        ).fetchone()

    def by_message(self, message_id):
        return self.db.execute(
            "SELECT * FROM publications WHERE message_id=?",
            (message_id,),
        ).fetchone()

    def checklist_pins(self, bot_id: int) -> list[int]:
        return [
            row["message_id"]
            for row in self.db.execute(
                "SELECT message_id FROM checklist_pins WHERE bot_id=? ORDER BY message_id",
                (bot_id,),
            )
        ]

    def save_checklist_pin(self, bot_id: int, message_id: int) -> None:
        with self.db:
            self.db.execute(
                "INSERT OR IGNORE INTO checklist_pins VALUES (?, ?)", (bot_id, message_id)
            )

    def remove_checklist_pin(self, bot_id: int, message_id: int) -> None:
        with self.db:
            self.db.execute(
                "DELETE FROM checklist_pins WHERE bot_id=? AND message_id=?", (bot_id, message_id)
            )

    def claim(self, kind, period, now):
        with self.db:
            return self.db.execute(
                """INSERT INTO publications(kind, period, status) VALUES (?, ?, 'sending')
                   ON CONFLICT(kind, period) DO UPDATE SET status='sending'
                   WHERE status='retry' AND retry_at<=?""",
                (kind, period, now),
            ).rowcount

    def delivery(self, kind, period, status, *, message_id=None, body=None, retry_at=0):
        with self.db:
            self.db.execute(
                """UPDATE publications SET status=?, message_id=COALESCE(?, message_id),
                   body=COALESCE(?, body), retry_at=? WHERE kind=? AND period=?""",
                (status, message_id, body, retry_at, kind, period),
            )

    def recover_message(self, kind, period, message_id):
        with self.db:
            self.db.execute(
                """UPDATE OR IGNORE publications SET status='sent', message_id=?, retry_at=0
                   WHERE kind=? AND period=? AND status='uncertain'""",
                (message_id, kind, period),
            )
