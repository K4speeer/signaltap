"""The decision logic: what a message, an edit or a deletion means for the queue.

Pure Python and SQLite, no Telegram, so all of it is unit-tested. The Telegram
layer converts updates into `Incoming` and calls `ingest` / `ingest_deletion`.

Rules (one message, followed over its life):

* Every revision of every monitored message is stored in ``messages``.
* A message is a *signal* when its text contains a keyword. Its first matching
  revision becomes a ``signal`` event. It is ``new`` if it is fresh (touched
  less than ``stale_after`` seconds ago) and ``expired`` otherwise. A ``new``
  signal also expires later if nobody claims it in time.
* Once a consumer has taken any event of a message (``claimed``, ``done`` or
  ``failed``), every later change is passed on, keywords or not: an edit
  becomes an ``update`` event and a deletion becomes a ``delete`` event. These
  never expire, because cancelling or amending a trade is never too late.
* If a message changes before anyone took its pending event, the pending event
  is ``superseded`` instead: the newest version replaces it as a new
  ``signal``, or simply disappears if the keyword was removed or the message
  was deleted. Nothing was acted on, so there is nothing to amend.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta

from .config import Config
from .store import DELIVERED, Store, iso, utcnow

ARRIVED_STALE = "too old when first seen"


@dataclass
class Incoming:
    chat_id: int
    msg_id: int
    text: str
    sent_at: datetime
    chat_title: str | None = None
    chat_username: str | None = None
    sender_id: int | None = None
    has_media: bool = False
    edited_at: datetime | None = None
    source: str = "live"  # live | edit | catchup | reconcile


@dataclass
class IngestResult:
    action: str  # inserted | duplicate
    rev: int | None = None
    keywords: tuple[str, ...] = ()
    event_id: int | None = None
    event_kind: str | None = None
    event_status: str | None = None
    superseded: int = 0


def ingest(store: Store, cfg: Config, msg: Incoming, now: datetime | None = None) -> IngestResult:
    """Store a message or a new revision of it, and queue what the agent must see."""
    now = now or utcnow()
    stamp = iso(now) or ""
    text = msg.text or ""
    with store.transaction():
        latest = store.latest_revision(msg.chat_id, msg.msg_id)
        if latest is not None and (latest["text"] == text or latest["deleted_at"]):
            return IngestResult("duplicate", rev=latest["rev"])
        rev = 0 if latest is None else latest["rev"] + 1
        keywords = cfg.matcher.find(text)

        # Freshness counts from the last time the message was touched. An edit
        # noticed without an edit date (seen by a re-check) counts as touched now.
        touched = msg.edited_at or msg.sent_at
        if rev > 0 and msg.edited_at is None:
            touched = now

        row_id = store.insert_revision(
            {
                "chat_id": msg.chat_id,
                "msg_id": msg.msg_id,
                "rev": rev,
                "chat_title": msg.chat_title,
                "chat_username": msg.chat_username,
                "sender_id": msg.sender_id,
                "text": text,
                "has_media": int(msg.has_media),
                "sent_at": iso(msg.sent_at),
                "edited_at": iso(msg.edited_at),
                "seen_at": stamp,
                "source": msg.source,
                "matched": int(bool(keywords)),
                "keywords": json.dumps(keywords, ensure_ascii=False),
            }
        )
        if row_id is None:  # another path stored this revision first
            return IngestResult("duplicate", rev=rev)
        result = IngestResult("inserted", rev=rev, keywords=tuple(keywords))

        history = store.events_for_message(msg.chat_id, msg.msg_id)
        delivered = any(e["status"] in DELIVERED for e in history)
        pending = [e["id"] for e in history if e["status"] == "new"]

        if delivered:
            result.superseded = store.supersede(pending, "replaced by a newer edit", stamp)
            kind, status, expires, note = "update", "new", None, None
        elif keywords:
            result.superseded = store.supersede(pending, "replaced by a newer edit", stamp)
            deadline = touched + timedelta(seconds=cfg.stale_after)
            kind, expires = "signal", iso(deadline)
            status, note = ("new", None) if now < deadline else ("expired", ARRIVED_STALE)
        else:
            result.superseded = store.supersede(
                pending, "edited: keywords removed before it was claimed", stamp
            )
            return result

        result.event_id = store.add_event(
            kind=kind,
            chat_id=msg.chat_id,
            msg_id=msg.msg_id,
            message_row=row_id,
            status=status,
            signal_at=iso(touched) or stamp,
            expires_at=expires,
            created_at=stamp,
            note=note,
        )
        result.event_kind, result.event_status = kind, status
        return result


def ingest_deletion(
    store: Store, chat_ids: Iterable[int], msg_ids: Iterable[int], now: datetime | None = None
) -> list[int]:
    """Record deleted messages; queue a ``delete`` event for those already taken.

    `chat_ids` lists the chats the ids may belong to: one chat for a channel or
    supergroup, or every monitored basic group when Telegram does not say.
    Returns the ids of the queued delete events.
    """
    now = now or utcnow()
    stamp = iso(now) or ""
    chats = list(chat_ids)
    queued: list[int] = []
    with store.transaction():
        for msg_id in msg_ids:
            for chat_id in store.chats_with_message(msg_id, chats):
                if not store.mark_deleted(chat_id, msg_id, stamp):
                    continue  # already known to be deleted
                history = store.events_for_message(chat_id, msg_id)
                pending = [e["id"] for e in history if e["status"] == "new"]
                if any(e["status"] in DELIVERED for e in history):
                    store.supersede(pending, "message deleted", stamp)
                    latest = store.latest_revision(chat_id, msg_id)
                    queued.append(
                        store.add_event(
                            kind="delete",
                            chat_id=chat_id,
                            msg_id=msg_id,
                            message_row=latest["id"],
                            status="new",
                            signal_at=stamp,
                            expires_at=None,
                            created_at=stamp,
                        )
                    )
                else:
                    store.supersede(pending, "message deleted before it was claimed", stamp)
    return queued
