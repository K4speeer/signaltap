"""What an agent sees: claim, ack, fail, pause and the JSON payload."""

from datetime import timedelta

from conftest import CHAT, NOW, make_config

from signaltap import consumer
from signaltap.ingest import Incoming, ingest, ingest_deletion
from signaltap.store import Store, check_health, iso

CFG = make_config()


def put(store, text, msg_id=1, when=NOW, edited=None):
    return ingest(
        store,
        CFG,
        Incoming(
            chat_id=CHAT,
            msg_id=msg_id,
            text=text,
            sent_at=NOW,
            edited_at=edited,
            chat_title="Signals VIP",
            chat_username=None,
        ),
        when,
    )


def test_claim_hands_out_oldest_first_and_only_once(store):
    put(store, "buy BTC", 1)
    put(store, "sell ETH", 2)
    first = consumer.claim(store, "hermes", NOW)["event"]
    second = consumer.claim(store, "hermes", NOW)["event"]
    assert (first["message"]["id"], second["message"]["id"]) == (1, 2)
    assert first["status"] == "claimed" and first["consumer"] == "hermes"
    assert consumer.claim(store, "hermes", NOW) == {"event": None, "paused": False}


def test_payload_shape_for_a_signal(store):
    put(store, "BUY BTC 65000 sl 64000")
    event = consumer.claim(store, now=NOW + timedelta(seconds=7))["event"]
    assert event["kind"] == "signal"
    assert event["chat"] == {"id": CHAT, "title": "Signals VIP", "username": None}
    assert event["message"]["text"] == "BUY BTC 65000 sl 64000"
    assert event["message"]["keywords"] == ["buy"]
    assert event["previous"] is None and event["history"] == []
    assert event["age_seconds"] == 7


def test_update_payload_points_at_what_was_acted_on(store):
    put(store, "buy BTC sl 64000")
    original = consumer.claim(store, now=NOW)["event"]
    consumer.finish(store, original["id"], "done", "order 77", NOW)
    put(store, "buy BTC sl 63500", edited=NOW, when=NOW + timedelta(minutes=1))
    update = consumer.claim(store, now=NOW + timedelta(minutes=1))["event"]
    assert update["kind"] == "update"
    assert update["previous"]["text"] == "buy BTC sl 64000"
    assert update["previous"]["event_id"] == original["id"]
    assert update["previous"]["event_status"] == "done"
    assert update["history"][0]["note"] == "order 77"


def test_delete_payload(store):
    put(store, "buy BTC")
    taken = consumer.claim(store, now=NOW)["event"]
    ingest_deletion(store, [CHAT], [1], NOW)
    event = consumer.claim(store, now=NOW)["event"]
    assert event["kind"] == "delete"
    assert event["message"]["deleted_at"] is not None
    assert event["previous"]["event_id"] == taken["id"]


def test_ack_and_fail_only_work_on_claimed_events(store):
    put(store, "buy BTC", 1)
    put(store, "sell ETH", 2)
    assert consumer.finish(store, 1, "done", now=NOW)["ok"] is False  # not claimed yet
    first = consumer.claim(store, now=NOW)["event"]
    done = consumer.finish(store, first["id"], "done", "filled", NOW)
    assert done["ok"] and done["event"]["status"] == "done" and done["event"]["note"] == "filled"
    again = consumer.finish(store, first["id"], "failed", "x", NOW)
    assert again == {
        "ok": False,
        "error": f"event #{first['id']} is 'done', only a claimed event can be finished",
    }
    second = consumer.claim(store, now=NOW)["event"]
    failed = consumer.finish(store, second["id"], "failed", "risk rule: size", NOW)
    assert failed["event"]["status"] == "failed"
    assert consumer.finish(store, 999, "done", now=NOW) == {"ok": False, "error": "no event #999"}


def test_pause_stops_the_hand_out_but_not_the_recording(store):
    store.set_paused(True, by="test")
    put(store, "buy BTC")
    assert consumer.claim(store, now=NOW) == {"event": None, "paused": True}
    store.set_paused(False)
    assert consumer.claim(store, now=NOW)["event"] is not None


def test_two_processes_never_claim_the_same_event(tmp_path):
    a, b = Store(tmp_path / "q.db"), Store(tmp_path / "q.db")
    put(a, "buy BTC")
    got = [consumer.claim(s, now=NOW)["event"] for s in (a, b)]
    assert sum(e is not None for e in got) == 1


def test_health_reflects_heartbeat_and_connection(store):
    assert check_health(store, NOW)[0] is False
    store.set_meta("heartbeat", iso(NOW))
    store.set_meta("connected", "1")
    assert check_health(store, NOW + timedelta(seconds=30))[0] is True
    assert check_health(store, NOW + timedelta(seconds=300))[0] is False
    store.set_meta("connected", "0")
    assert check_health(store, NOW + timedelta(seconds=10))[0] is False


def test_new_database_is_private(tmp_path):
    path = tmp_path / "new.db"
    Store(path).close()
    assert path.stat().st_mode & 0o777 == 0o600
