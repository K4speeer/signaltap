"""The Telegram layer, with a fake client (no network)."""

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from conftest import BASE, CHAT

from signaltap import listener
from signaltap.config import ConfigWatcher, write_raw
from signaltap.listener import (
    Listener,
    Monitor,
    chat_kind,
    chat_username,
    incoming_from_message,
    sweep,
)
from signaltap.store import Store

GROUP = -4001234  # a basic group


class Channel(SimpleNamespace):
    """Shaped like telethon.tl.types.Channel (chat_kind looks at the class name)."""


class Chat(SimpleNamespace):
    """Shaped like telethon.tl.types.Chat."""


class User(SimpleNamespace):
    pass


PRIVATE = Channel(title="Private Signals", username=None, usernames=None, broadcast=True)
PUBLIC = Channel(title="Public", username="public_sig", usernames=None, broadcast=True)
COLLECTIBLE = Channel(
    title="Fancy",
    username=None,
    broadcast=False,
    usernames=[SimpleNamespace(username="fancy", active=True)],
)
BASIC = Chat(title="Old group")
FRIEND = User(first_name="Ann", last_name=None, bot=False, username="ann")

DIALOGS = {CHAT: PRIVATE, -1005550001: PUBLIC, -1005550002: COLLECTIBLE, GROUP: BASIC, 42: FRIEND}


def tg(msg_id, text, minutes_ago=1, action=None, edit_date=None):
    date = datetime.now(UTC) - timedelta(minutes=minutes_ago)
    return SimpleNamespace(
        id=msg_id,
        message=text,
        date=date,
        edit_date=edit_date,
        sender_id=1,
        media=None,
        action=action,
    )


class FakeClient:
    def __init__(self, messages=None, dialogs=None):
        self.messages = messages or {}  # peer id -> newest-first list
        self.dialogs = dict(DIALOGS if dialogs is None else dialogs)
        self.dialog_loads = 0
        self.fetched = []

    async def iter_dialogs(self):
        self.dialog_loads += 1
        for peer_id, entity in self.dialogs.items():
            yield SimpleNamespace(id=peer_id, entity=entity, name=getattr(entity, "title", None))

    async def iter_messages(self, entity, limit):
        peer_id = next(k for k, v in self.dialogs.items() if v is entity)
        self.fetched.append(peer_id)
        for message in self.messages.get(peer_id, [])[:limit]:
            yield message

    async def get_entity(self, entry):
        if entry == "@outsider":
            return Channel(title="Not joined", username="outsider", left=True, broadcast=True)
        raise ValueError("No user has that username")

    def is_connected(self):
        return True


def run(coro):
    return asyncio.run(coro)


@pytest.fixture
def setup(tmp_path):
    path = tmp_path / "config.yaml"

    def configure(channels, **extra):
        write_raw(
            {
                **BASE,
                "channels": channels,
                "keywords": ["buy", "sell"],
                "stale_after": 600,
                **extra,
            },
            path,
        )
        return ConfigWatcher(path)

    store = Store(tmp_path / "q.db")
    yield configure, store
    store.close()


# ------------------------------------------------------------------ helpers


def test_chat_helpers():
    assert chat_kind(PRIVATE) == "channel" and chat_kind(COLLECTIBLE) == "supergroup"
    assert chat_kind(BASIC) == "group" and chat_kind(FRIEND) == "user"
    assert chat_username(COLLECTIBLE) == "fancy" and chat_username(PRIVATE) is None


def test_incoming_from_message():
    naive = datetime(2026, 12, 12, 12, 0, 0)
    fake = SimpleNamespace(
        id=7, message="buy BTC", date=naive, edit_date=None, sender_id=9, media=None
    )
    out = incoming_from_message(fake, chat_id=CHAT, chat=PRIVATE, source="live")
    assert (out.msg_id, out.text, out.chat_title, out.chat_username) == (
        7,
        "buy BTC",
        "Private Signals",
        None,
    )
    assert out.sent_at.tzinfo is not None and out.has_media is False


def test_incoming_from_message_handles_missing_fields():
    out = incoming_from_message(
        SimpleNamespace(id=8, message=None, media=object()), chat_id=1, chat=None, source="live"
    )
    assert out.text == "" and out.has_media is True and out.chat_title is None


# ------------------------------------------------------------------ monitor


def test_monitor_resolves_private_ids_bare_ids_and_usernames():
    monitor = Monitor(FakeClient())
    run(monitor.load_dialogs())
    added = run(monitor.refresh((str(CHAT), "5550001", "@FANCY", str(GROUP))))
    assert set(added) == {CHAT, -1005550001, -1005550002, GROUP}
    assert monitor.wants(CHAT) and not monitor.wants(42)


def test_monitor_skips_unknown_chats_and_warns(caplog):
    monitor = Monitor(FakeClient())
    run(monitor.load_dialogs())
    run(monitor.refresh(("-1009999999999", "@nobody_here")))
    assert monitor.ids == frozenset()
    assert "join it first" in caplog.text and "cannot resolve @nobody_here" in caplog.text


def test_monitor_warns_about_channels_the_account_has_not_joined(monkeypatch, caplog):
    monkeypatch.setattr(listener, "_peer_id", lambda entity: -1007777)
    monitor = Monitor(FakeClient())
    run(monitor.load_dialogs())
    assert run(monitor.refresh(("@outsider",))) == [-1007777]
    assert "has not joined" in caplog.text


def test_monitor_reloads_dialogs_once_for_newly_joined_chats():
    client = FakeClient(dialogs={})
    monitor = Monitor(client)
    run(monitor.load_dialogs())
    client.dialogs = {CHAT: PRIVATE}  # joined meanwhile
    assert run(monitor.refresh((str(CHAT),))) == [CHAT]
    assert client.dialog_loads == 2
    assert run(monitor.refresh((str(CHAT),))) == []  # unchanged config: no work


# ------------------------------------------------------------------- sweeps


def test_catchup_queues_oldest_first_skips_service_messages(setup):
    configure, store = setup
    watcher = configure([str(CHAT)])
    client = FakeClient(
        messages={CHAT: [tg(3, "sell ETH"), tg(2, "pinned", action=object()), tg(1, "buy BTC", 2)]}
    )
    monitor = Monitor(client)
    run(monitor.load_dialogs())
    run(monitor.refresh(watcher.get().channels))
    assert run(sweep(client, store, watcher.get(), monitor, limit=50, source="catchup")) == 2
    rows = store.conn.execute("SELECT msg_id FROM events ORDER BY id").fetchall()
    assert [r["msg_id"] for r in rows] == [1, 3]


def test_sweep_is_idempotent_and_repairs_missed_edits(setup):
    configure, store = setup
    watcher = configure([str(CHAT)])
    client = FakeClient(messages={CHAT: [tg(1, "buy BTC sl 64000")]})
    monitor = Monitor(client)
    run(monitor.load_dialogs())
    run(monitor.refresh(watcher.get().channels))
    assert run(sweep(client, store, watcher.get(), monitor, limit=5, source="catchup")) == 1
    assert run(sweep(client, store, watcher.get(), monitor, limit=5, source="reconcile")) == 0
    client.messages[CHAT] = [tg(1, "buy BTC sl 63500", edit_date=datetime.now(UTC))]
    assert run(sweep(client, store, watcher.get(), monitor, limit=5, source="reconcile")) == 1
    assert store.latest_revision(CHAT, 1)["rev"] == 1


def test_failed_fetch_does_not_stop_the_sweep(setup):
    configure, store = setup
    watcher = configure([str(CHAT), str(GROUP)])

    class Flaky(FakeClient):
        async def iter_messages(self, entity, limit):
            if entity is PRIVATE:
                raise RuntimeError("flood wait")
            async for m in super().iter_messages(entity, limit):
                yield m

    client = Flaky(messages={GROUP: [tg(1, "buy SOL")]})
    monitor = Monitor(client)
    run(monitor.load_dialogs())
    run(monitor.refresh(watcher.get().channels))
    assert run(sweep(client, store, watcher.get(), monitor, limit=5, source="catchup")) == 1


# ---------------------------------------------------------------- live path


def _listener(setup, channels):
    configure, store = setup
    client = FakeClient()
    lst = Listener(client, store, configure(channels))
    run(lst.start())
    return lst, client, store


def live(chat_id, msg_id, text):
    return SimpleNamespace(chat_id=chat_id, message=tg(msg_id, text, minutes_ago=0))


def test_messages_from_other_chats_are_dropped(setup):
    lst, _, store = _listener(setup, [str(CHAT)])
    assert lst.wanted(live(CHAT, 1, "x")) and not lst.wanted(live(42, 1, "x"))
    run(lst.on_new(live(42, 1, "buy BTC")))  # a DM to the account
    run(lst.on_new(live(-1005550001, 1, "buy BTC")))  # a channel we do not monitor
    assert store.message_count() == 0
    run(lst.on_new(live(CHAT, 1, "buy BTC")))
    assert store.message_count() == 1
    assert store.latest_revision(CHAT, 1)["chat_title"] == "Private Signals"


def test_deletion_routing(setup):
    lst, _, store = _listener(setup, [str(CHAT), str(GROUP)])
    run(lst.on_new(live(CHAT, 5, "buy BTC")))
    run(lst.on_new(live(GROUP, 5, "buy ETH")))
    # Telegram names no chat for basic groups: only basic groups are candidates.
    run(lst.on_deleted(SimpleNamespace(chat_id=None, deleted_ids=[5])))
    assert store.latest_revision(CHAT, 5)["deleted_at"] is None
    assert store.latest_revision(GROUP, 5)["deleted_at"] is not None
    run(lst.on_deleted(SimpleNamespace(chat_id=-1005550001, deleted_ids=[5])))  # not ours
    assert store.latest_revision(CHAT, 5)["deleted_at"] is None
    run(lst.on_deleted(SimpleNamespace(chat_id=CHAT, deleted_ids=[5])))
    assert store.latest_revision(CHAT, 5)["deleted_at"] is not None


def test_config_reload_adds_a_chat_and_catches_up_only_that_chat(setup, tmp_path):
    lst, client, store = _listener(setup, [str(CHAT)])
    client.messages[GROUP] = [tg(1, "buy SOL")]
    client.fetched.clear()
    write_raw(
        {**BASE, "channels": [str(CHAT), str(GROUP)], "keywords": ["buy"]}, tmp_path / "config.yaml"
    )
    st = (tmp_path / "config.yaml").stat()
    import os

    os.utime(tmp_path / "config.yaml", ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))
    run(lst.apply_config())
    assert lst.monitor.wants(GROUP)
    assert client.fetched == [GROUP]
    assert store.latest_revision(GROUP, 1) is not None


def test_heartbeat_loop_writes_health_and_expires(setup, monkeypatch):
    lst, _, store = _listener(setup, [str(CHAT)])

    async def one_beat():
        task = asyncio.create_task(lst.heartbeat_loop())
        await asyncio.sleep(0.05)
        task.cancel()

    run(one_beat())
    assert store.get_meta("connected") == "1" and store.get_meta("heartbeat")


def test_a_garbage_session_string_is_a_clean_error():
    from signaltap.config import parse_config
    from signaltap.errors import SessionError

    with pytest.raises(SessionError, match="not a valid Telegram session"):
        listener.new_client(parse_config({**BASE}), "garbage")
