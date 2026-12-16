"""The status bot: SignalTap's own state on Telegram, and a watchdog for the listener.

It is optional and off unless a bot token (the ``bot_token`` secret) and at
least one owner id (``bot.admin_ids``) are set. It runs either as its own
process ('signaltap bot'), which can still tell you when the listener is down,
or inside the listener process (``bot.in_listener: true``), which saves a
process but dies with the listener. It uses its own bot token over the Telegram
Bot API (HTTPS, standard library), never the user account, and it only ever
answers the ids in ``bot.admin_ids``: anyone else gets no reply at all.

Alerts: listener down / back, signals that expired unclaimed, failed events,
claims not acknowledged within ``bot.stuck_after``. With
``bot.notify_signals`` it also posts every new signal, update and deletion.

Commands: /status /pending /last [n] (/recent) /stuck /pause /resume /help
"""

from __future__ import annotations

import asyncio
import contextlib
import html
import json
import logging
import re
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from typing import Any

from .config import BotConfig, ConfigWatcher
from .consumer import payload
from .errors import SignalTapError
from .ingest import ARRIVED_STALE
from .store import Store, check_health, iso, parse_iso, utcnow

log = logging.getLogger("signaltap.bot")

API_URL = "https://api.telegram.org/bot{token}/{method}"
TICK_SECONDS = 5
LONG_POLL = 50
MAX_MESSAGE = 3800  # Telegram's limit is 4096 characters

# Every message is sent with parse_mode HTML. Anything that comes from Telegram
# (message text, chat titles) or from a consumer (names, notes) goes through
# esc(), so a watched chat cannot inject links or formatting into the bot's posts.
HELP = (
    "<b>SignalTap status bot</b>\n\n"
    "/status · listener health and queue counts\n"
    "/pending · events waiting or claimed\n"
    "/last [n] · the latest events (default 5; /recent works too)\n"
    "/stuck · claims not acknowledged within <code>bot.stuck_after</code>\n"
    "/pause · stop handing out signals (<code>signaltap next</code> returns nothing)\n"
    "/resume · hand out signals again\n"
    "/help · this text"
)


# The menu Telegram shows when the owner types "/". It is set for the owners'
# chats only, so to anyone else the bot looks like it has no commands at all.
COMMANDS = [
    ("status", "listener health and queue counts"),
    ("pending", "events waiting or claimed"),
    ("last", "the latest events, e.g. /last 10"),
    ("stuck", "claims not acknowledged in time"),
    ("pause", "stop handing out signals"),
    ("resume", "hand out signals again"),
    ("help", "what each command does"),
]


class BotAPIError(SignalTapError):
    """The Telegram Bot API refused a call or could not be reached."""


class BotAPI:
    def __init__(self, token: str, timeout: int = 15) -> None:
        self._token = token
        self.timeout = timeout

    def call(self, method: str, **params: Any) -> Any:
        """Call a Bot API method. Errors never include the URL (it holds the token)."""
        request = urllib.request.Request(
            API_URL.format(token=self._token, method=method),
            data=json.dumps(params).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        timeout = self.timeout + int(params.get("timeout", 0))
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                body = json.load(response)
        except urllib.error.HTTPError as exc:
            try:
                body = json.load(exc)
            except ValueError:
                raise BotAPIError(f"{method}: HTTP {exc.code}") from None
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise BotAPIError(f"{method}: {getattr(exc, 'reason', exc)}") from None
        if not body.get("ok"):
            raise BotAPIError(f"{method}: {body.get('description', 'unknown error')}")
        return body.get("result")


def esc(value: Any) -> str:
    """Escape untrusted text for Telegram's HTML parse mode."""
    return html.escape(str(value), quote=False)


def plain(text: str) -> str:
    """The text of an HTML message without its tags."""
    return html.unescape(re.sub(r"<[^>]+>", "", text))


def _short(text: str | None, limit: int = 300) -> str:
    text = (text or "").strip() or "(no text)"
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _age(seconds: float) -> str:
    seconds = int(seconds)
    if seconds < 120:
        return f"{seconds}s"
    if seconds < 7200:
        return f"{seconds // 60}m"
    return f"{seconds // 3600}h"


def chunks(notes: list[str], limit: int = MAX_MESSAGE) -> list[str]:
    """Join notes into as few messages as possible, each under `limit` characters."""
    pieces: list[str] = []
    for note in notes:
        if len(note) <= limit:
            pieces.append(note)
            continue
        # Too long: split between lines, so a cut never lands inside an HTML tag.
        part = ""
        for line in note.split("\n"):
            line = line[:limit]
            if part and len(part) + 1 + len(line) > limit:
                pieces.append(part)
                part = ""
            part = f"{part}\n{line}" if part else line
        if part:
            pieces.append(part)
    out: list[str] = []
    current = ""
    for note in pieces:
        if current and len(current) + 2 + len(note) > limit:
            out.append(current)
            current = ""
        current = f"{current}\n\n{note}" if current else note
    if current:
        out.append(current)
    return out


class StatusBot:
    def __init__(self, api: BotAPI, store: Store, watcher: ConfigWatcher) -> None:
        self.api = api
        self.store = store
        self.watcher = watcher
        saved = store.get_meta("bot_last_event_id")
        self.last_event_id = int(saved) if saved else store.max_event_id()
        self.finished_check = iso(utcnow()) or ""
        self.finished_reported: set[int] = set()
        self.stuck_reported: set[int] = set()
        self.health_ok: bool | None = None
        self.logged_strangers: set[int] = set()
        self.menu_for: set[int] = set()

    @property
    def cfg(self) -> BotConfig:
        return self.watcher.get().bot

    # ---- describing things

    def describe(self, event: Any, now: datetime | None = None) -> str:
        data = payload(self.store, event, now)
        chat = esc(data["chat"]["title"] or data["chat"]["username"] or data["chat"]["id"])
        text = esc(_short(data["message"]["text"] if data["message"] else ""))
        if data["kind"] == "signal":
            words = data["message"]["keywords"] if data["message"] else []
            keywords = ", ".join(f"<code>{esc(k)}</code>" for k in words) or "-"
            return (
                f"📥 <b>Signal #{data['id']}</b> · <i>{chat}</i>\n"
                f"<blockquote>{text}</blockquote>\n"
                f"🔑 {keywords}"
            )
        before = f" (follows #{data['previous']['event_id']})" if data["previous"] else ""
        if data["kind"] == "update":
            return (
                f"✏️ <b>Update #{data['id']}</b>{before} · <i>{chat}</i>\n"
                f"<blockquote>{text}</blockquote>"
            )
        return (
            f"🗑 <b>Delete #{data['id']}</b>{before} · <i>{chat}</i>\n"
            f"The message was deleted:\n<blockquote><s>{text}</s></blockquote>"
        )

    def _line(self, event: Any, now: datetime) -> str:
        message = self.store.message(event["message_row"])
        age = _age((now - parse_iso(event["signal_at"])).total_seconds())
        title = (message["chat_title"] if message else None) or str(event["chat_id"])
        text = esc(_short(message["text"] if message else "", 80))
        return (
            f"<b>#{event['id']}</b> {event['kind']} · <code>{event['status']}</code> · "
            f"{age} · <i>{esc(title)}</i>\n    ↳ {text}"
        )

    # ---- commands

    def handle(self, chat_id: int, text: str) -> str | None:
        """Answer one message; None means stay silent."""
        if chat_id not in self.cfg.admin_ids:
            # Never answer strangers: a reply would confirm the bot belongs to someone.
            if chat_id not in self.logged_strangers:
                self.logged_strangers.add(chat_id)
                log.warning("ignored a message from chat %s (not in bot.admin_ids)", chat_id)
            return None
        command, _, argument = text.strip().partition(" ")
        command = command.split("@")[0].lower()
        now = utcnow()
        if command in ("/start", "/help"):
            return HELP
        if command == "/status":
            return self.status_text(now)
        if command == "/pending":
            rows = list(reversed(self.store.list_events(("new", "claimed"), 30)))
            if not rows:
                return "Nothing pending."
            return "<b>Pending events</b>\n\n" + "\n".join(self._line(r, now) for r in rows)
        if command == "/stuck":
            cutoff = iso(now - timedelta(seconds=self.cfg.stuck_after)) or ""
            rows = self.store.stuck_claims(cutoff)
            if not rows:
                return f"No stuck claims (none older than {_age(self.cfg.stuck_after)})."
            lines = []
            for row in rows:
                waited = _age((now - parse_iso(row["claimed_at"])).total_seconds())
                lines.append(
                    f"{self._line(row, now)}\n    claimed by <code>{esc(row['consumer'])}</code> "
                    f"{waited} ago"
                )
            return "<b>Stuck claims</b> (claimed, not acknowledged)\n\n" + "\n".join(lines)
        if command in ("/last", "/recent"):
            count = int(argument) if argument.strip().isdigit() else 5
            rows = list(reversed(self.store.list_events(None, max(1, min(count, 20)))))
            if not rows:
                return "No events yet."
            return "<b>Latest events</b>\n\n" + "\n".join(self._line(r, now) for r in rows)
        if command == "/pause":
            self.store.set_paused(True, by=f"bot:{chat_id}")
            log.warning("hand-out paused from Telegram by %s", chat_id)
            return (
                "⏸ <b>Paused.</b> <code>signaltap next</code> hands out nothing until /resume.\n"
                "New signals are still recorded, and still expire."
            )
        if command == "/resume":
            self.store.set_paused(False)
            log.warning("hand-out resumed from Telegram by %s", chat_id)
            return "▶️ <b>Resumed.</b> Signals are handed out again."
        return "Unknown command. " + HELP

    def status_text(self, now: datetime | None = None) -> str:
        now = now or utcnow()
        ok, detail = check_health(self.store, now)
        counts = self.store.event_counts()
        queue = ", ".join(f"{k}={v}" for k, v in sorted(counts.items())) or "empty"
        handout = "▶️ Hand-out: running"
        if self.store.paused():
            since = esc(self.store.get_meta("paused_at") or "?")
            handout = f"⏸ Hand-out: <b>PAUSED</b> since <code>{since}</code>"
        return (
            "<b>SignalTap status</b>\n\n"
            f"{'🟢' if ok else '🔴'} Listener: <b>{'ALIVE' if ok else 'NOT HEALTHY'}</b>"
            f" · {esc(detail)}\n"
            f"{handout}\n"
            f"📊 Events: <code>{esc(queue)}</code>\n"
            f"🕒 Started: <code>{esc(self.store.get_meta('started_at') or '-')}</code>\n"
            f"💬 Last message: <code>{esc(self.store.get_meta('last_message_at') or '-')}</code>"
        )

    # ---- notifications

    def collect(self, now: datetime | None = None) -> list[str]:
        """Everything worth telling the admins since the last call."""
        now = now or utcnow()
        notes: list[str] = []
        cfg = self.cfg

        ok, detail = check_health(self.store, now)
        if ok != self.health_ok:
            if not ok:
                notes.append(f"🔴 <b>Listener problem</b>: {esc(detail)}")
            elif self.health_ok is False:
                notes.append(f"🟢 <b>Listener is back</b>: {esc(detail)}")
            self.health_ok = ok

        for event in self.store.events_after(self.last_event_id):
            self.last_event_id = event["id"]
            if cfg.notify_signals and event["note"] != ARRIVED_STALE:
                notes.append(self.describe(event, now))
        self.store.set_meta("bot_last_event_id", str(self.last_event_id))

        check = self.finished_check
        self.finished_check = iso(now) or ""
        for event in self.store.finished_since(check, ("expired", "failed")):
            if event["id"] in self.finished_reported or event["note"] == ARRIVED_STALE:
                continue
            self.finished_reported.add(event["id"])
            if event["status"] == "expired":
                notes.append(f"⌛ <b>#{event['id']} expired</b>: nobody claimed it in time")
            else:
                reason = esc(event["note"] or "no reason given")
                notes.append(f"❌ <b>#{event['id']} failed</b>: {reason}")

        cutoff = iso(now - timedelta(seconds=cfg.stuck_after)) or ""
        for event in self.store.stuck_claims(cutoff):
            if event["id"] in self.stuck_reported:
                continue
            self.stuck_reported.add(event["id"])
            waited = _age((now - parse_iso(event["claimed_at"])).total_seconds())
            notes.append(
                f"⏳ <b>#{event['id']} stuck</b>: claimed by <code>{esc(event['consumer'])}</code> "
                f"{waited} ago and still not acknowledged"
            )
        return notes

    # ---- running

    async def _call(self, method: str, **params: Any) -> Any:
        # A daemon thread, not asyncio.to_thread: a long poll can block for ~65 s,
        # and the default executor would hold Ctrl-C or a service stop until it ends.
        loop = asyncio.get_running_loop()
        future: asyncio.Future[Any] = loop.create_future()

        def settle(result: Any, error: BaseException | None) -> None:
            if future.done():
                return
            if error is not None:
                future.set_exception(error)
            else:
                future.set_result(result)

        def work() -> None:
            try:
                result, error = self.api.call(method, **params), None
            except Exception as exc:
                result, error = None, exc
            with contextlib.suppress(RuntimeError):  # the loop closed: we are shutting down
                loop.call_soon_threadsafe(settle, result, error)

        threading.Thread(target=work, name=f"bot-{method}", daemon=True).start()
        return await future

    async def send(self, chat_id: int, text: str) -> None:
        params: dict[str, Any] = {"parse_mode": "HTML"}
        for _ in range(2):
            try:
                await self._call(
                    "sendMessage",
                    chat_id=chat_id,
                    text=text[:4096],
                    link_preview_options={"is_disabled": True},
                    **params,
                )
                return
            except BotAPIError as exc:
                if params and "parse entities" in str(exc):
                    # Should not happen, but never lose an alert over formatting.
                    log.warning("Telegram refused the formatting, sending plain text: %s", exc)
                    text, params = plain(text), {}
                    continue
                log.warning(
                    "could not send to %s (has it pressed Start in the bot?): %s", chat_id, exc
                )
                return

    async def _poll(self) -> None:
        # Skip commands sent while the bot was down: an old /pause must not replay.
        offset = 0
        try:
            backlog = await self._call("getUpdates", offset=-1, timeout=0)
            if backlog:
                offset = backlog[-1]["update_id"] + 1
        except BotAPIError as exc:
            log.warning("could not skip old updates: %s", exc)
        while True:
            try:
                updates = await self._call(
                    "getUpdates", offset=offset, timeout=LONG_POLL, allowed_updates=["message"]
                )
            except BotAPIError as exc:
                log.warning("polling failed: %s", exc)
                await asyncio.sleep(10)
                continue
            for update in updates or []:
                offset = update["update_id"] + 1
                message = update.get("message") or {}
                chat_id = (message.get("chat") or {}).get("id")
                text = message.get("text")
                if chat_id is None or not text:
                    continue
                try:
                    reply = self.handle(int(chat_id), text)
                except Exception:
                    log.exception("command failed")
                    reply = "Internal error, see the bot's log."
                if reply:
                    for part in chunks([reply]):
                        await self.send(int(chat_id), part)

    async def set_menu(self) -> None:
        """Show the command menu in each owner's chat (again if the owners change)."""
        commands = [{"command": name, "description": text} for name, text in COMMANDS]
        for admin in set(self.cfg.admin_ids) - self.menu_for:
            try:
                await self._call(
                    "setMyCommands", commands=commands, scope={"type": "chat", "chat_id": admin}
                )
            except BotAPIError as exc:
                log.warning("could not set the command menu for %s: %s", admin, exc)
                continue
            self.menu_for.add(admin)

    async def _notify(self) -> None:
        while True:
            await self.set_menu()
            try:
                notes = self.collect()
            except Exception:
                log.exception("collecting notifications failed")
                notes = []
            if notes:
                for admin in self.cfg.admin_ids:
                    for part in chunks(notes):
                        await self.send(admin, part)
            await asyncio.sleep(TICK_SECONDS)

    async def run(self) -> None:
        me = await self._call("getMe")
        log.info("status bot @%s started", me.get("username"))
        if not self.cfg.admin_ids:
            log.warning(
                "bot.admin_ids is empty: the bot answers nobody. Find your id with "
                "'signaltap bot --whoami' and set it with 'signaltap config set bot.admin_ids'"
            )
        await asyncio.gather(self._poll(), self._notify())

    async def run_forever(self, retry_after: float = 30) -> None:
        """Run inside another process: a bot failure is logged and retried, never raised."""
        while True:
            try:
                await self.run()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.error("status bot stopped (%s); retrying in %ss", exc, int(retry_after))
            await asyncio.sleep(retry_after)


def whoami(api: BotAPI, wait: int = 60) -> list[dict[str, Any]]:
    """Wait for messages to the bot and return who sent them, to find an owner id.

    It replies to nobody. Updates read here are confirmed, so a running bot will
    not act on them later.
    """
    # Telegram ends a long poll after about 50 seconds whatever timeout is asked,
    # so poll again until `wait` has passed.
    deadline = time.monotonic() + wait
    while True:
        left = max(1, min(LONG_POLL, round(deadline - time.monotonic())))
        updates = api.call("getUpdates", timeout=left, allowed_updates=["message"]) or []
        if updates or time.monotonic() >= deadline:
            break
    if updates:
        api.call("getUpdates", offset=updates[-1]["update_id"] + 1, timeout=0)
    seen: dict[int, dict[str, Any]] = {}
    for update in updates:
        message = update.get("message") or {}
        chat = message.get("chat") or {}
        if "id" not in chat:
            continue
        sender = message.get("from") or {}
        name = " ".join(
            filter(None, (sender.get("first_name"), sender.get("last_name")))
        ) or chat.get("title", "")
        seen[int(chat["id"])] = {
            "id": int(chat["id"]),
            "type": chat.get("type", "?"),
            "name": name,
            "username": sender.get("username") or chat.get("username"),
        }
    return list(seen.values())


def bot_settings_problem(admin_ids: tuple[int, ...], token: str | None) -> str | None:
    """Why the bot is off, or None when it has what it needs."""
    if not token:
        return (
            "no bot token: set SIGNALTAP_BOT_TOKEN_FILE or a systemd credential 'bot_token' "
            "(create a bot with @BotFather)"
        )
    if not admin_ids:
        return (
            "no owner id in bot.admin_ids: run 'signaltap bot --whoami', message the bot, "
            "then 'signaltap config set bot.admin_ids <id>'"
        )
    return None
