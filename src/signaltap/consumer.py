"""The consumer side of the queue: what an agent gets from 'signaltap next'.

At-most-once delivery: 'next' moves an event to ``claimed`` before returning
it, and nothing ever hands it out again. That is deliberate for trading: a
crashed agent must not cause the same trade twice. A claim that is never
acknowledged shows up in 'signaltap events --status claimed' and in the bot.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from typing import Any

from .store import DELIVERED, Store, iso, parse_iso, utcnow


def _message(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    return {
        "id": row["msg_id"],
        "rev": row["rev"],
        "text": row["text"],
        "has_media": bool(row["has_media"]),
        "sent_at": row["sent_at"],
        "edited_at": row["edited_at"],
        "keywords": json.loads(row["keywords"]),
        "deleted_at": row["deleted_at"],
    }


def payload(store: Store, event: sqlite3.Row, now: datetime | None = None) -> dict[str, Any]:
    """The JSON document describing one event, as the agent receives it."""
    now = now or utcnow()
    message = store.message(event["message_row"])
    history = [
        e
        for e in store.events_for_message(event["chat_id"], event["msg_id"])
        if e["id"] != event["id"]
    ]
    # For updates and deletes: the version the consumer last took, i.e. the
    # state the open trade (if any) is based on.
    previous = None
    if event["kind"] != "signal":
        taken = [e for e in history if e["id"] < event["id"] and e["status"] in DELIVERED]
        if taken:
            previous = _message(store.message(taken[-1]["message_row"]))
            previous["event_id"] = taken[-1]["id"]
            previous["event_status"] = taken[-1]["status"]
    return {
        "id": event["id"],
        "kind": event["kind"],
        "status": event["status"],
        "chat": {
            "id": event["chat_id"],
            "title": message["chat_title"] if message else None,
            "username": message["chat_username"] if message else None,
        },
        "message": _message(message),
        "previous": previous,
        "history": [
            {"id": e["id"], "kind": e["kind"], "status": e["status"], "note": e["note"]}
            for e in history
        ],
        "signal_at": event["signal_at"],
        "expires_at": event["expires_at"],
        "created_at": event["created_at"],
        "claimed_at": event["claimed_at"],
        "consumer": event["consumer"],
        "finished_at": event["finished_at"],
        "note": event["note"],
        "age_seconds": round((now - parse_iso(event["signal_at"])).total_seconds()),
    }


def claim(store: Store, consumer: str = "agent", now: datetime | None = None) -> dict[str, Any]:
    """Claim the oldest new event: {"event": {...} or null, "paused": bool}."""
    now = now or utcnow()
    if store.paused():
        return {"event": None, "paused": True}
    row = store.claim_next(iso(now) or "", consumer)
    return {"event": payload(store, row, now) if row else None, "paused": False}


def finish(
    store: Store,
    event_id: int,
    status: str,
    note: str | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Acknowledge (done) or fail a claimed event."""
    now = now or utcnow()
    problem = store.finish(event_id, status, iso(now) or "", note)
    if problem == "missing":
        return {"ok": False, "error": f"no event #{event_id}"}
    if problem is not None:
        return {
            "ok": False,
            "error": f"event #{event_id} is '{problem}', only a claimed event can be finished",
        }
    row = store.event(event_id)
    return {"ok": True, "event": payload(store, row, now) if row else None}
