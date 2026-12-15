"""The SQLite database shared with the other services of the pipeline.

Two tables:

``messages``  the audit trail. One row per message *revision* of every
              monitored chat: rev 0 the first time a message is seen, then
              rev 1, 2, ... for every edit that changes its text.

``events``    the work queue for the agent. One row per thing the agent must
              act on: a new ``signal``, an ``update`` of a signal it already
              took (an edit), or a ``delete`` of one.

Event status values:

    new         waiting for a consumer ('signaltap next' hands it out)
    claimed     handed out, waiting for ack or fail
    done        the consumer acknowledged it
    failed      the consumer reported a failure
    expired     a signal that was not claimed in time (never handed out)
    superseded  replaced before anyone claimed it (edited, or deleted)
"""

from __future__ import annotations

import os
import sqlite3
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .errors import StoreError

SCHEMA_VERSION = "1"
DELIVERED = ("claimed", "done", "failed")
STATUSES = ("new", "claimed", "done", "failed", "expired", "superseded")

SCHEMA = """
CREATE TABLE IF NOT EXISTS messages (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id     INTEGER NOT NULL,
    msg_id      INTEGER NOT NULL,
    rev         INTEGER NOT NULL,
    chat_title  TEXT,
    chat_username TEXT,
    sender_id   INTEGER,
    text        TEXT    NOT NULL,
    has_media   INTEGER NOT NULL DEFAULT 0,
    sent_at     TEXT    NOT NULL,
    edited_at   TEXT,
    seen_at     TEXT    NOT NULL,
    source      TEXT    NOT NULL,
    matched     INTEGER NOT NULL,
    keywords    TEXT    NOT NULL DEFAULT '[]',
    deleted_at  TEXT,
    UNIQUE (chat_id, msg_id, rev)
);
CREATE TABLE IF NOT EXISTS events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    kind        TEXT    NOT NULL CHECK (kind IN ('signal', 'update', 'delete')),
    chat_id     INTEGER NOT NULL,
    msg_id      INTEGER NOT NULL,
    message_row INTEGER NOT NULL REFERENCES messages (id),
    status      TEXT    NOT NULL CHECK (status IN
                    ('new', 'claimed', 'done', 'failed', 'expired', 'superseded')),
    signal_at   TEXT    NOT NULL,
    expires_at  TEXT,
    created_at  TEXT    NOT NULL,
    claimed_at  TEXT,
    consumer    TEXT,
    finished_at TEXT,
    note        TEXT
);
CREATE INDEX IF NOT EXISTS idx_events_status ON events (status, id);
CREATE INDEX IF NOT EXISTS idx_events_message ON events (chat_id, msg_id);
CREATE INDEX IF NOT EXISTS idx_messages_msg ON messages (msg_id);
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""

MESSAGE_COLUMNS = (
    "chat_id",
    "msg_id",
    "rev",
    "chat_title",
    "chat_username",
    "sender_id",
    "text",
    "has_media",
    "sent_at",
    "edited_at",
    "seen_at",
    "source",
    "matched",
    "keywords",
)
INSERT_MESSAGE = (
    f"INSERT OR IGNORE INTO messages ({', '.join(MESSAGE_COLUMNS)}) "
    f"VALUES ({', '.join(':' + c for c in MESSAGE_COLUMNS)})"
)


def utcnow() -> datetime:
    return datetime.now(UTC)


def iso(moment: datetime | None) -> str | None:
    """UTC ISO-8601 with second precision: such strings sort in time order."""
    if moment is None:
        return None
    return moment.astimezone(UTC).isoformat(timespec="seconds")


def parse_iso(value: str) -> datetime:
    return datetime.fromisoformat(value)


class Store:
    def __init__(self, path: str | Path) -> None:
        path = Path(path)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            if not path.exists():  # private from the start; SQLite gives -wal/-shm the same mode
                os.close(os.open(path, os.O_CREAT | os.O_WRONLY, 0o600))
            # isolation_level=None: autocommit; multi-statement work uses transaction()
            self.conn = sqlite3.connect(str(path), timeout=5, isolation_level=None)
            self.conn.row_factory = sqlite3.Row
            self.conn.execute("PRAGMA journal_mode=WAL")
            self.conn.execute("PRAGMA busy_timeout=5000")
            self.conn.execute("PRAGMA synchronous=NORMAL")
            self.conn.execute("PRAGMA foreign_keys=ON")
            self.conn.executescript(SCHEMA)
            self.conn.execute(
                "INSERT OR IGNORE INTO meta (key, value) VALUES ('schema_version', ?)",
                (SCHEMA_VERSION,),
            )
        except (OSError, sqlite3.Error) as exc:
            raise StoreError(f"cannot open the queue database {path}: {exc}") from None
        version = self.get_meta("schema_version")
        if version != SCHEMA_VERSION:
            raise StoreError(f"{path} has schema version {version}, expected {SCHEMA_VERSION}")
        self.path = path

    def close(self) -> None:
        self.conn.close()

    @contextmanager
    def transaction(self) -> Iterator[None]:
        """One write transaction (BEGIN IMMEDIATE). Nested calls join the outer one."""
        if self.conn.in_transaction:
            yield
            return
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise
        self.conn.execute("COMMIT")

    # ---- messages

    def latest_revision(self, chat_id: int, msg_id: int) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT * FROM messages WHERE chat_id = ? AND msg_id = ? ORDER BY rev DESC LIMIT 1",
            (chat_id, msg_id),
        ).fetchone()

    def message(self, row_id: int) -> sqlite3.Row | None:
        return self.conn.execute("SELECT * FROM messages WHERE id = ?", (row_id,)).fetchone()

    def insert_revision(self, row: dict[str, Any]) -> int | None:
        """Insert one revision; None if (chat_id, msg_id, rev) already exists."""
        cursor = self.conn.execute(INSERT_MESSAGE, row)
        return cursor.lastrowid if cursor.rowcount == 1 else None

    def mark_deleted(self, chat_id: int, msg_id: int, when: str) -> int:
        return self.conn.execute(
            "UPDATE messages SET deleted_at = ? "
            "WHERE chat_id = ? AND msg_id = ? AND deleted_at IS NULL",
            (when, chat_id, msg_id),
        ).rowcount

    def chats_with_message(self, msg_id: int, chat_ids: Iterable[int]) -> list[int]:
        ids = list(chat_ids)
        if not ids:
            return []
        marks = ",".join("?" * len(ids))
        rows = self.conn.execute(
            f"SELECT DISTINCT chat_id FROM messages WHERE msg_id = ? AND chat_id IN ({marks})",
            (msg_id, *ids),
        ).fetchall()
        return [r["chat_id"] for r in rows]

    def recent_messages(self, limit: int) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM messages ORDER BY id DESC LIMIT ?", (max(limit, 0),)
        ).fetchall()

    def message_count(self) -> int:
        return self.conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]

    # ---- events

    def add_event(
        self,
        *,
        kind: str,
        chat_id: int,
        msg_id: int,
        message_row: int,
        status: str,
        signal_at: str,
        expires_at: str | None,
        created_at: str,
        note: str | None = None,
    ) -> int:
        cursor = self.conn.execute(
            "INSERT INTO events (kind, chat_id, msg_id, message_row, status, signal_at, "
            "expires_at, created_at, finished_at, note) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                kind,
                chat_id,
                msg_id,
                message_row,
                status,
                signal_at,
                expires_at,
                created_at,
                created_at if status not in ("new", "claimed") else None,
                note,
            ),
        )
        return int(cursor.lastrowid or 0)

    def event(self, event_id: int) -> sqlite3.Row | None:
        return self.conn.execute("SELECT * FROM events WHERE id = ?", (event_id,)).fetchone()

    def events_for_message(self, chat_id: int, msg_id: int) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM events WHERE chat_id = ? AND msg_id = ? ORDER BY id",
            (chat_id, msg_id),
        ).fetchall()

    def supersede(self, event_ids: Iterable[int], note: str, when: str) -> int:
        ids = list(event_ids)
        if not ids:
            return 0
        marks = ",".join("?" * len(ids))
        return self.conn.execute(
            f"UPDATE events SET status = 'superseded', note = ?, finished_at = ? "
            f"WHERE status = 'new' AND id IN ({marks})",
            (note, when, *ids),
        ).rowcount

    def expire_due(self, when: str) -> int:
        """Expire every new event whose deadline has passed (updates and deletes have none)."""
        return self.conn.execute(
            "UPDATE events SET status = 'expired', finished_at = ?, "
            "note = 'not claimed before it expired' "
            "WHERE status = 'new' AND expires_at IS NOT NULL AND expires_at <= ?",
            (when, when),
        ).rowcount

    def claim_next(self, when: str, consumer: str) -> sqlite3.Row | None:
        """Atomically hand out the oldest new event (expiring overdue ones first)."""
        with self.transaction():
            self.expire_due(when)
            row = self.conn.execute(
                "SELECT id FROM events WHERE status = 'new' ORDER BY id LIMIT 1"
            ).fetchone()
            if row is None:
                return None
            self.conn.execute(
                "UPDATE events SET status = 'claimed', claimed_at = ?, consumer = ? WHERE id = ?",
                (when, consumer, row["id"]),
            )
            return self.event(row["id"])

    def finish(self, event_id: int, status: str, when: str, note: str | None) -> str | None:
        """Move a claimed event to done or failed.

        Returns None on success, otherwise the event's current status ('missing'
        if there is no such event).
        """
        if status not in ("done", "failed"):
            raise ValueError(status)
        with self.transaction():
            row = self.event(event_id)
            if row is None:
                return "missing"
            if row["status"] != "claimed":
                return str(row["status"])
            self.conn.execute(
                "UPDATE events SET status = ?, finished_at = ?, note = ? WHERE id = ?",
                (status, when, note, event_id),
            )
            return None

    def list_events(
        self, statuses: Iterable[str] | None = None, limit: int = 20
    ) -> list[sqlite3.Row]:
        wanted = list(statuses or [])
        where = f"WHERE status IN ({','.join('?' * len(wanted))})" if wanted else ""
        return self.conn.execute(
            f"SELECT * FROM events {where} ORDER BY id DESC LIMIT ?", (*wanted, max(limit, 0))
        ).fetchall()

    def events_after(self, event_id: int) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM events WHERE id > ? ORDER BY id", (event_id,)
        ).fetchall()

    def finished_since(self, when: str, statuses: Iterable[str]) -> list[sqlite3.Row]:
        wanted = list(statuses)
        return self.conn.execute(
            f"SELECT * FROM events WHERE finished_at >= ? "
            f"AND status IN ({','.join('?' * len(wanted))}) ORDER BY id",
            (when, *wanted),
        ).fetchall()

    def stuck_claims(self, claimed_before: str) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM events WHERE status = 'claimed' AND claimed_at <= ? ORDER BY id",
            (claimed_before,),
        ).fetchall()

    def max_event_id(self) -> int:
        return self.conn.execute("SELECT COALESCE(MAX(id), 0) FROM events").fetchone()[0]

    def event_counts(self) -> dict[str, int]:
        rows = self.conn.execute(
            "SELECT status, COUNT(*) AS n FROM events GROUP BY status"
        ).fetchall()
        return {r["status"]: r["n"] for r in rows}

    # ---- meta

    def set_meta(self, key: str, value: str) -> None:
        self.conn.execute(
            "INSERT INTO meta (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )

    def get_meta(self, key: str) -> str | None:
        row = self.conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else None

    def delete_meta(self, key: str) -> None:
        self.conn.execute("DELETE FROM meta WHERE key = ?", (key,))

    # ---- hand-out switch (the bot's /pause)

    def paused(self) -> bool:
        return self.get_meta("paused") == "1"

    def set_paused(self, paused: bool, by: str = "cli") -> None:
        with self.transaction():
            if paused:
                self.set_meta("paused", "1")
                self.set_meta("paused_at", iso(utcnow()) or "")
                self.set_meta("paused_by", by)
            else:
                for key in ("paused", "paused_at", "paused_by"):
                    self.delete_meta(key)


def check_health(store: Store, now: datetime | None = None, max_age: int = 90) -> tuple[bool, str]:
    """Is the listener alive? Used by 'signaltap health', the bot and Docker."""
    now = now or utcnow()
    heartbeat = store.get_meta("heartbeat")
    if heartbeat is None:
        return False, "no heartbeat recorded yet (is 'signaltap run' running?)"
    age = (now - parse_iso(heartbeat)).total_seconds()
    if age > max_age:
        return False, f"heartbeat is {age:.0f}s old (limit {max_age}s)"
    if store.get_meta("connected") != "1":
        return False, "listener reports it is disconnected from Telegram"
    return True, f"ok (heartbeat {age:.0f}s ago)"
