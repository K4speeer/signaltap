# The queue contract (for agents and other consumers)

SignalTap is the first stage of a pipeline. This page is everything a consumer, such as a Hermes or OpenClaw agent, a script or another service, needs to know.

## How to consume

Call the CLI. It prints one JSON document on stdout; logs go to stderr.

```bash
signaltap next --wait 30 --consumer hermes   # claim the oldest new event
signaltap ack <id> --note "order 8812"       # it was handled
signaltap fail <id> --reason "risk: size"    # it could not be handled
signaltap show <id>                          # look at any event again
```

The consumer needs only the queue file: pass `--db PATH` or set `SIGNALTAP_DB`. No config file and no Telegram secrets are needed. With Docker: `docker compose exec listener signaltap next`. With systemd, run the commands as the `signaltap` user (see [deployment.md](deployment.md)).

A typical agent loop:

1. `signaltap next --wait 30`. If `event` is `null`, loop. If `paused` is `true`, the hand-out was paused from the bot or the CLI.
2. Turn `event.message.text` into your structured trade JSON. For `update` and `delete`, use `event.previous` to see what you acted on before.
3. Pass it to the risk manager and the executor.
4. `signaltap ack <id> --note "<what was done>"` or `signaltap fail <id> --reason "<why>"`.

**Delivery is at-most-once.** `next` marks the event `claimed` before returning it, and nothing hands it out again, so a crash can never cause the same trade twice. If you crash between `next` and `ack`, the event stays `claimed`. The status bot alerts you after `bot.stuck_after` seconds, and you decide what to do.

## Event kinds

| kind | when | expires? | what to do |
|---|---|---|---|
| `signal` | a message with a keyword, seen for the first time (or a message that gained a keyword by an edit) | yes, after `stale_after` | parse it and maybe trade |
| `update` | a message whose earlier event you already took was edited | never | compare with `previous`: amend the order, move SL/TP, or cancel ("CANCELLED") |
| `delete` | a message whose earlier event you already took was deleted | never | apply your policy, e.g. cancel the pending order |

You only get an `update` or `delete` for messages you have already taken. If a signal is edited or deleted before you claimed it, its pending event is `superseded`, and you receive just the newest version as a new `signal` (or nothing, if the keyword was removed or the message deleted).

## Event statuses

| status | meaning |
|---|---|
| `new` | waiting; `next` hands it out |
| `claimed` | handed out, waiting for `ack` or `fail` |
| `done` | acknowledged (`ack`) |
| `failed` | reported as failed (`fail`) |
| `expired` | a signal not claimed before `expires_at`, or already too old when first seen (note `too old when first seen`) |
| `superseded` | replaced before anyone claimed it |

Only `claimed` events can be acked or failed.

## The payload

```json
{
  "id": 13,
  "kind": "update",
  "status": "claimed",
  "chat": {"id": -1001234567890, "title": "VIP Signals", "username": null},
  "message": {
    "id": 345, "rev": 1,
    "text": "BUY BTC 65000 SL 63500 TP 68000",
    "has_media": false,
    "sent_at": "2026-12-12T12:00:00+00:00",
    "edited_at": "2026-12-12T12:04:10+00:00",
    "keywords": ["buy"],
    "deleted_at": null
  },
  "previous": {
    "id": 345, "rev": 0,
    "text": "BUY BTC 65000 SL 64000 TP 68000",
    "event_id": 12, "event_status": "done",
    "...": "same fields as message"
  },
  "history": [{"id": 12, "kind": "signal", "status": "done", "note": "order 8812"}],
  "signal_at": "2026-12-12T12:04:10+00:00",
  "expires_at": null,
  "created_at": "2026-12-12T12:04:11+00:00",
  "claimed_at": "2026-12-12T12:04:12+00:00",
  "consumer": "hermes",
  "finished_at": null,
  "note": null,
  "age_seconds": 2
}
```

- `message` is the revision this event is about. For `delete`, it is the last known text, with `deleted_at` set.
- `previous` is set for `update` and `delete`: the revision of the last event you took for this message, with its id and status. That is the state your open order is based on.
- `history` lists the other events of the same message.
- `signal_at` is when the message was last touched (sent, or edited); `age_seconds` counts from there.
- All times are UTC ISO-8601.

`next` wraps this payload as `{"event": <payload or null>, "paused": <bool>}`. `ack` and `fail` return `{"ok": true, "event": <payload>}`, or `{"ok": false, "error": "..."}` with exit code 1.

## Reading the database directly

The CLI is the supported interface. If you must use SQL, the database is SQLite in WAL mode on a local disk, and claiming must be atomic:

```sql
UPDATE events SET status = 'claimed', claimed_at = :now, consumer = :me
WHERE id = (SELECT id FROM events WHERE status = 'new'
            AND (expires_at IS NULL OR expires_at > :now) ORDER BY id LIMIT 1)
  AND status = 'new';
-- rowcount == 1 means you own it
```

Tables: `events` (the queue), `messages` (every revision of every monitored message, the audit trail), and `meta` (`heartbeat`, `connected`, `started_at`, `last_message_at`, `paused`, `schema_version`).
