"""The Telegram layer (Telethon).

Deliberately thin: it turns Telegram updates into `Incoming` and hands them to
`ingest`. It never sends, edits or deletes anything on Telegram; it only reads.

Only the configured chats are monitored. They are resolved once to Telegram
peer ids, and every update from any other chat of the account is dropped by a
set lookup before any work is done.

Telethon is imported lazily, so the rest of the package (and the unit tests)
works without a network connection.
"""

from __future__ import annotations

import asyncio
import logging
import os
import socket
from datetime import UTC, datetime
from typing import Any

from . import __version__
from .config import Config, ConfigWatcher, candidate_ids
from .credentials import read_credential
from .errors import ConfigError, NotLoggedIn, SessionError
from .ingest import Incoming, IngestResult, ingest, ingest_deletion
from .store import Store, iso, utcnow

log = logging.getLogger("signaltap.listener")

HEARTBEAT_SECONDS = 30


# ------------------------------------------------------------------ helpers


def sd_notify(state: str) -> None:
    """Tell systemd about our state (Type=notify / WatchdogSec). No-op elsewhere."""
    address = os.environ.get("NOTIFY_SOCKET")
    if not address:
        return
    if address.startswith("@"):
        address = "\0" + address[1:]
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
            sock.connect(address)
            sock.sendall(state.encode())
    except OSError as exc:
        log.debug("sd_notify failed: %s", exc)


def _utc(moment: datetime | None) -> datetime | None:
    if moment is None:
        return None
    if moment.tzinfo is None:
        return moment.replace(tzinfo=UTC)
    return moment.astimezone(UTC)


def chat_username(entity: Any) -> str | None:
    """The public username of a chat, including collectible-only usernames."""
    name = getattr(entity, "username", None)
    if name:
        return name
    for item in getattr(entity, "usernames", None) or []:
        if getattr(item, "active", False) and getattr(item, "username", None):
            return item.username
    return None


def chat_title(entity: Any) -> str | None:
    if entity is None:
        return None
    title = getattr(entity, "title", None)
    if title:
        return title
    names = [getattr(entity, "first_name", None), getattr(entity, "last_name", None)]
    return " ".join(n for n in names if n) or None


def chat_kind(entity: Any) -> str:
    name = type(entity).__name__
    if name.startswith("Channel"):
        return "channel" if getattr(entity, "broadcast", False) else "supergroup"
    if name.startswith("Chat"):
        return "group"
    return "bot" if getattr(entity, "bot", False) else "user"


def is_channel_id(peer_id: int) -> bool:
    """Channels and supergroups have marked ids of the form -100<id>."""
    return str(peer_id).startswith("-100")


def _peer_id(entity: Any) -> int:
    from telethon import utils

    return utils.get_peer_id(entity)


def incoming_from_message(msg: Any, *, chat_id: int, chat: Any, source: str) -> Incoming:
    """Convert a Telethon message (or anything shaped like one) to `Incoming`."""
    return Incoming(
        chat_id=chat_id,
        msg_id=msg.id,
        text=getattr(msg, "message", None) or "",
        sent_at=_utc(getattr(msg, "date", None)) or utcnow(),
        chat_title=chat_title(chat),
        chat_username=chat_username(chat) if chat is not None else None,
        sender_id=getattr(msg, "sender_id", None),
        has_media=bool(getattr(msg, "media", None)),
        edited_at=_utc(getattr(msg, "edit_date", None)),
        source=source,
    )


def _log_result(store: Store, msg: Incoming, result: IngestResult) -> None:
    if result.action != "inserted":
        return
    store.set_meta("last_message_at", iso(utcnow()) or "")
    if result.event_id is None:
        log.debug("stored chat=%s msg=%s rev=%s", msg.chat_id, msg.msg_id, result.rev)
        return
    log.info(
        "queued event #%s %s (%s) chat=%s msg=%s rev=%s source=%s keywords=%s text=%r",
        result.event_id,
        result.event_kind,
        result.event_status,
        msg.chat_id,
        msg.msg_id,
        result.rev,
        msg.source,
        list(result.keywords),
        (msg.text or "")[:60],
    )


# ------------------------------------------------------------------ monitor


class Monitor:
    """The monitored chats: configured entries resolved to Telegram peer ids."""

    def __init__(self, client: Any) -> None:
        self.client = client
        self.entities: dict[int, Any] = {}
        self.ids: frozenset[int] = frozenset()
        self._dialogs: dict[int, Any] = {}
        self._entries: tuple[str, ...] | None = None

    def wants(self, chat_id: int | None) -> bool:
        return chat_id in self.ids

    async def load_dialogs(self) -> None:
        """Index every chat the account is in (this also caches their access hashes)."""
        self._dialogs = {d.id: d.entity async for d in self.client.iter_dialogs()}

    def _from_dialogs(self, entry: str) -> tuple[int, Any] | None:
        if entry.lstrip("-").isdigit():
            for peer_id in candidate_ids(entry):
                if peer_id in self._dialogs:
                    return peer_id, self._dialogs[peer_id]
            return None
        wanted = entry.lstrip("@").casefold()
        for peer_id, entity in self._dialogs.items():
            names = [getattr(entity, "username", None)] + [
                getattr(u, "username", None) for u in getattr(entity, "usernames", None) or []
            ]
            if any(n and n.casefold() == wanted for n in names):
                return peer_id, entity
        return None

    async def refresh(self, channels: tuple[str, ...]) -> list[int]:
        """Resolve `channels`; return the peer ids that were not monitored before."""
        if channels == self._entries:
            return []
        resolved: dict[int, Any] = {}
        missing: list[str] = []
        for entry in channels:
            hit = self._from_dialogs(entry)
            if hit:
                resolved[hit[0]] = hit[1]
            else:
                missing.append(entry)
        if missing:  # maybe joined since the last look
            await self.load_dialogs()
            still: list[str] = []
            for entry in missing:
                hit = self._from_dialogs(entry)
                if hit:
                    resolved[hit[0]] = hit[1]
                else:
                    still.append(entry)
            missing = still
        for entry in missing:
            if not entry.startswith("@"):
                log.warning(
                    "chat %s is not among the account's chats; join it first "
                    "(a private chat can only be read by its members)",
                    entry,
                )
                continue
            try:
                entity = await self.client.get_entity(entry)
            except Exception as exc:
                log.warning("cannot resolve %s: %s", entry, exc)
                continue
            resolved[_peer_id(entity)] = entity
            log.warning(
                "the account has not joined %s: live messages will not arrive, only the "
                "periodic re-check will see them. Join the channel with this account.",
                entry,
            )
        added = [peer_id for peer_id in resolved if peer_id not in self.ids]
        removed = [peer_id for peer_id in self.ids if peer_id not in resolved]
        self.entities, self.ids, self._entries = resolved, frozenset(resolved), channels
        for peer_id in added:
            log.info("monitoring %s (%s)", peer_id, chat_title(resolved[peer_id]) or "?")
        for peer_id in removed:
            log.info("no longer monitoring %s", peer_id)
        return added


# ------------------------------------------------------------------ sweeps


async def sweep(
    client: Any,
    store: Store,
    cfg: Config,
    monitor: Monitor,
    *,
    limit: int,
    source: str,
    only: set[int] | None = None,
) -> int:
    """Re-read the latest messages of each monitored chat and queue anything new.

    Safe at any time: duplicates are ignored and a changed text becomes a new
    revision, so this also repairs missed messages and missed edits.
    """
    queued = 0
    for chat_id, entity in list(monitor.entities.items()):
        if only is not None and chat_id not in only:
            continue
        try:
            batch = [m async for m in client.iter_messages(entity, limit=limit)]
        except Exception as exc:
            log.warning("%s of %s failed: %s", source, chat_id, exc)
            continue
        for message in reversed(batch):  # oldest first: queue order follows time order
            if getattr(message, "action", None):  # service message (join, pin, ...)
                continue
            incoming = incoming_from_message(message, chat_id=chat_id, chat=entity, source=source)
            try:
                result = ingest(store, cfg, incoming)
            except Exception:
                log.exception("could not store chat=%s msg=%s", chat_id, message.id)
                continue
            _log_result(store, incoming, result)
            queued += result.action == "inserted"
    return queued


# ----------------------------------------------------------------- listener


class Listener:
    def __init__(self, client: Any, store: Store, watcher: ConfigWatcher) -> None:
        self.client = client
        self.store = store
        self.watcher = watcher
        self.monitor = Monitor(client)
        self.started = False
        self._generation: int | None = None
        self._lock = asyncio.Lock()

    def wanted(self, event: Any) -> bool:
        return self.monitor.wants(event.chat_id)

    async def on_message(self, event: Any, source: str) -> None:
        try:
            chat_id = event.chat_id
            if not self.monitor.wants(chat_id):
                return
            incoming = incoming_from_message(
                event.message,
                chat_id=chat_id,
                chat=self.monitor.entities.get(chat_id),
                source=source,
            )
            _log_result(self.store, incoming, ingest(self.store, self.watcher.get(), incoming))
        except Exception:
            log.exception("failed to process an incoming message")

    async def on_new(self, event: Any) -> None:
        await self.on_message(event, "live")

    async def on_edit(self, event: Any) -> None:
        await self.on_message(event, "edit")

    async def on_deleted(self, event: Any) -> None:
        try:
            chat_id = event.chat_id
            if chat_id is None:
                # Telegram does not say which chat for private chats and basic
                # groups; message ids are unique per account there.
                chats = [c for c in self.monitor.ids if not is_channel_id(c)]
            elif self.monitor.wants(chat_id):
                chats = [chat_id]
            else:
                return
            if not chats:
                return
            for event_id in ingest_deletion(self.store, chats, event.deleted_ids):
                log.info("queued event #%s delete", event_id)
        except Exception:
            log.exception("failed to process a deletion")

    async def apply_config(self) -> None:
        """Pick up config changes: resolve new chats and catch up on them."""
        async with self._lock:
            cfg = self.watcher.get()
            if self.watcher.generation == self._generation:
                return
            self._generation = self.watcher.generation
            added = await self.monitor.refresh(cfg.channels)
            if added and self.started:
                count = await sweep(
                    self.client,
                    self.store,
                    cfg,
                    self.monitor,
                    limit=cfg.reconcile_limit,
                    source="catchup",
                    only=set(added),
                )
                log.info("catch-up of newly added chats stored %d message(s)", count)

    async def start(self) -> None:
        """Index the account's chats, resolve the configured ones and catch up."""
        await self.monitor.load_dialogs()
        await self.apply_config()
        cfg = self.watcher.get()
        if not self.monitor.ids:
            log.warning("no monitored chat could be resolved: nothing will be queued")
        count = await sweep(
            self.client, self.store, cfg, self.monitor, limit=cfg.catchup_limit, source="catchup"
        )
        log.info("start-up catch-up stored %d message(s)", count)
        self.started = True

    async def heartbeat_loop(self) -> None:
        while True:
            try:
                now = iso(utcnow()) or ""
                self.store.set_meta("heartbeat", now)
                self.store.set_meta("connected", "1" if self.client.is_connected() else "0")
                expired = self.store.expire_due(now)
                if expired:
                    log.warning("%d signal(s) expired without being claimed", expired)
                if self.started:
                    await self.apply_config()
                sd_notify("WATCHDOG=1")
            except Exception:
                log.exception("heartbeat failed")
            await asyncio.sleep(HEARTBEAT_SECONDS)

    async def reconcile_loop(self) -> None:
        while True:
            cfg = self.watcher.get()
            if cfg.reconcile_interval <= 0:
                await asyncio.sleep(60)  # disabled: look again in case the config changes
                continue
            await asyncio.sleep(cfg.reconcile_interval)
            try:
                count = await sweep(
                    self.client,
                    self.store,
                    self.watcher.get(),
                    self.monitor,
                    limit=cfg.reconcile_limit,
                    source="reconcile",
                )
                if count:
                    log.warning("re-check found %d message(s) the live feed missed", count)
            except Exception:
                log.exception("re-check failed")


# ------------------------------------------------------------------- client


def resolve_api_hash(cfg: Config) -> str:
    value = cfg.api_hash or read_credential("api_hash")
    if not value:
        raise ConfigError(
            "no Telegram API hash: set 'api_hash' in config.yaml or the 'api_hash' credential"
        )
    return value


def new_client(cfg: Config, session_string: str = "") -> Any:
    from telethon import TelegramClient
    from telethon.sessions import StringSession

    try:
        session = StringSession(session_string or None)  # in memory only, never on disk
    except ValueError:
        raise SessionError("the decrypted session is not a valid Telegram session") from None
    return TelegramClient(
        session,
        cfg.api_id,
        resolve_api_hash(cfg),
        connection_retries=10,
        retry_delay=5,
        device_model="SignalTap",
        app_version=__version__,
    )


def start_embedded_bot(watcher: ConfigWatcher, store: Store) -> asyncio.Task[None] | None:
    """Start the status bot in this process if bot.in_listener asks for it and it can run."""
    from .bot import BotAPI, StatusBot, bot_settings_problem

    cfg = watcher.get()
    if not cfg.bot.in_listener:
        return None
    token = read_credential("bot_token")
    problem = bot_settings_problem(cfg.bot.admin_ids, token)
    if problem or not token:
        log.warning("status bot not started: %s", problem)
        return None
    log.info("starting the status bot inside the listener (bot.in_listener)")
    return asyncio.create_task(StatusBot(BotAPI(token), store, watcher).run_forever())


async def run_listener(watcher: ConfigWatcher, store: Store, session_string: str) -> None:
    """Run until Telegram disconnects for good. Returning means the connection was lost."""
    from telethon import events

    client = new_client(watcher.get(), session_string)
    await client.connect()
    tasks: list[asyncio.Task[None]] = []
    try:
        if not await client.is_user_authorized():
            raise NotLoggedIn(
                "Telegram no longer accepts this session (logged out or revoked); "
                "run 'signaltap login --force'"
            )
        listener = Listener(client, store, watcher)
        # Handlers first, so nothing is lost while the start-up catch-up runs.
        client.add_event_handler(listener.on_new, events.NewMessage(func=listener.wanted))
        client.add_event_handler(listener.on_edit, events.MessageEdited(func=listener.wanted))
        client.add_event_handler(listener.on_deleted, events.MessageDeleted())
        tasks.append(asyncio.create_task(listener.heartbeat_loop()))

        me = await client.get_me()
        log.info("connected as %s (id %s)", getattr(me, "username", None) or "?", me.id)
        store.set_meta("started_at", iso(utcnow()) or "")
        sd_notify("READY=1")

        await listener.start()
        tasks.append(asyncio.create_task(listener.reconcile_loop()))
        bot_task = start_embedded_bot(watcher, store)
        if bot_task is not None:
            tasks.append(bot_task)
        await client.run_until_disconnected()
    finally:
        for task in tasks:
            task.cancel()
        store.set_meta("connected", "0")
        sd_notify("STOPPING=1")
        await client.disconnect()


async def login(cfg: Config) -> tuple[str, str]:
    """Interactive login (phone, code, 2FA password). Returns (session, description)."""
    client = new_client(cfg)
    await client.start()  # prompts on the terminal
    try:
        me = await client.get_me()
        session_string = client.session.save()
    finally:
        await client.disconnect()
    name = getattr(me, "username", None) or getattr(me, "first_name", None) or "?"
    return session_string, f"{name} (id {me.id})"


async def logout(cfg: Config, session_string: str) -> bool:
    """End the session on Telegram's side. False if it was already invalid."""
    client = new_client(cfg, session_string)
    await client.connect()
    try:
        if not await client.is_user_authorized():
            return False
        return bool(await client.log_out())
    finally:
        if client.is_connected():
            await client.disconnect()


async def list_chats(
    cfg: Config, session_string: str, include_users: bool = False
) -> list[dict[str, Any]]:
    """Every channel and group of the account (and users/bots if asked) with its id."""
    client = new_client(cfg, session_string)
    await client.connect()
    try:
        if not await client.is_user_authorized():
            raise NotLoggedIn("Telegram no longer accepts this session; run 'signaltap login'")
        rows = []
        async for dialog in client.iter_dialogs():
            kind = chat_kind(dialog.entity)
            if kind in ("user", "bot") and not include_users:
                continue
            username = chat_username(dialog.entity)
            rows.append(
                {
                    "id": dialog.id,
                    "kind": kind,
                    "title": dialog.name or chat_title(dialog.entity) or "?",
                    "username": f"@{username}" if username else None,
                    "access": "public" if username else "private",
                    "members": getattr(dialog.entity, "participants_count", None),
                }
            )
        return rows
    finally:
        await client.disconnect()
