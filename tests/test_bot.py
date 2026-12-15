"""The status bot, without the network."""

from datetime import timedelta

import pytest
from conftest import BASE, CHAT, NOW, make_config

from signaltap.bot import StatusBot, bot_settings_problem, chunks, whoami
from signaltap.config import ConfigWatcher, write_raw
from signaltap.ingest import Incoming, ingest
from signaltap.store import iso

ADMIN = 1001


class NoAPI:
    def call(self, method, **params):  # pragma: no cover - never reached in these tests
        raise AssertionError("no network in tests")


@pytest.fixture
def bot(tmp_path, store):
    path = tmp_path / "config.yaml"
    write_raw({**BASE, "bot": {"admin_ids": [ADMIN], "stuck_after": 60}}, path)
    return StatusBot(NoAPI(), store, ConfigWatcher(path))


def put(store, text, msg_id=1, sent=NOW, when=NOW):
    return ingest(
        store,
        make_config(),
        Incoming(chat_id=CHAT, msg_id=msg_id, text=text, sent_at=sent, chat_title="VIP"),
        when,
    )


def beat(store, when=NOW, connected="1"):
    store.set_meta("heartbeat", iso(when))
    store.set_meta("connected", connected)


def test_strangers_get_no_reply_at_all(bot, store):
    assert bot.handle(555, "/status") is None
    assert bot.handle(555, "/pause") is None
    assert not store.paused()


def test_stuck_and_recent_commands(bot, store):
    assert "No stuck claims" in bot.handle(ADMIN, "/stuck")
    put(store, "buy SOL", 1)
    store.claim_next(iso(NOW), "hermes")  # NOW is in the past, so the claim is old
    reply = bot.handle(ADMIN, "/stuck")
    assert "#1" in reply and "claimed by hermes" in reply
    assert "buy SOL" in bot.handle(ADMIN, "/recent 3")


class FakeUpdates:
    def __init__(self, updates):
        self.updates = updates
        self.calls = []

    def call(self, method, **params):
        self.calls.append((method, params))
        return self.updates if "offset" not in params else []


def test_whoami_lists_senders_and_confirms_updates():
    api = FakeUpdates(
        [
            {
                "update_id": 7,
                "message": {
                    "chat": {"id": 42, "type": "private"},
                    "from": {"first_name": "Ada", "username": "ada"},
                },
            },
            {"update_id": 8, "message": {"chat": {"id": 42, "type": "private"}, "from": {}}},
        ]
    )
    assert whoami(api, 1) == [{"id": 42, "type": "private", "name": "", "username": None}]
    assert api.calls[-1] == ("getUpdates", {"offset": 9, "timeout": 0})


def test_bot_settings_problem():
    assert "no bot token" in bot_settings_problem((1,), None)
    assert "bot.admin_ids" in bot_settings_problem((), "t")
    assert bot_settings_problem((1,), "t") is None


def test_status_and_help(bot, store):
    beat(store)
    put(store, "buy BTC")
    assert "/pause" in bot.handle(ADMIN, "/help")
    assert "events: new=1" in bot.handle(ADMIN, "/status@SignalTapBot")


def test_pause_and_resume_from_telegram(bot, store):
    assert "Paused" in bot.handle(ADMIN, "/pause")
    assert store.paused() and store.get_meta("paused_by") == f"bot:{ADMIN}"
    assert "PAUSED" in bot.handle(ADMIN, "/status")
    bot.handle(ADMIN, "/resume")
    assert not store.paused()


def test_pending_and_last(bot, store):
    assert bot.handle(ADMIN, "/pending") == "Nothing pending."
    put(store, "buy BTC 65000", 1)
    put(store, "sell ETH", 2)
    assert "buy BTC 65000" in bot.handle(ADMIN, "/pending")
    assert bot.handle(ADMIN, "/last 1").count("#") == 1


def test_health_alerts_on_change_only(bot, store):
    assert "Listener problem" in bot.collect(NOW)[0]  # nothing running yet
    assert bot.collect(NOW) == []
    beat(store)
    assert "back" in bot.collect(NOW)[0]
    assert bot.collect(NOW + timedelta(seconds=10)) == []
    assert "Listener problem" in bot.collect(NOW + timedelta(minutes=5))[0]


def test_new_events_are_announced_once_but_not_old_catchup(bot, store):
    beat(store)
    bot.collect(NOW)
    put(store, "buy BTC 65000", 1)
    put(store, "sell OLD", 2, sent=NOW - timedelta(hours=2))  # expired on arrival
    notes = bot.collect(NOW)
    assert len(notes) == 1 and "Signal #1" in notes[0] and "buy BTC 65000" in notes[0]
    assert bot.collect(NOW) == []
    assert store.get_meta("bot_last_event_id") == "2"


def test_expired_failed_and_stuck_alerts(bot, store):
    beat(store)
    bot.finished_check = iso(NOW)
    bot.collect(NOW)
    put(store, "buy BTC", 1)
    put(store, "sell ETH", 2)
    later = NOW + timedelta(minutes=11)
    beat(store, later)
    store.expire_due(iso(later))  # both expired unclaimed
    notes = bot.collect(later)
    assert sum("expired" in n for n in notes) == 2

    put(store, "buy SOL", 3, sent=later, when=later)
    claimed = store.claim_next(iso(later), "hermes")
    stuck_time = later + timedelta(minutes=2)
    beat(store, stuck_time)
    notes = bot.collect(stuck_time)
    assert any("still not acknowledged" in n for n in notes)
    assert not any("still not acknowledged" in n for n in bot.collect(stuck_time))

    store.finish(claimed["id"], "failed", iso(stuck_time), "exchange down")
    notes = bot.collect(stuck_time)
    assert any("failed: exchange down" in n for n in notes)


def test_notify_signals_off_keeps_alerts_only(tmp_path, store):
    path = tmp_path / "config.yaml"
    write_raw({**BASE, "bot": {"admin_ids": [ADMIN], "notify_signals": False}}, path)
    quiet = StatusBot(NoAPI(), store, ConfigWatcher(path))
    beat(store)
    quiet.collect(NOW)
    put(store, "buy BTC")
    assert quiet.collect(NOW) == []


def test_chunks_respect_the_limit():
    parts = chunks(["a" * 60, "b" * 60, "c" * 60], limit=130)
    assert parts == ["a" * 60 + "\n\n" + "b" * 60, "c" * 60]
