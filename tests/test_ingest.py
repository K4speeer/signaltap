"""The signal lifecycle: messages, edits and deletions turning into queue events."""

import json
from datetime import timedelta

from conftest import CHAT, NOW, make_config

from signaltap.ingest import ARRIVED_STALE, Incoming, ingest, ingest_deletion
from signaltap.store import Store, iso


def msg(text, msg_id=1, sent=NOW, edited=None, source="live", chat_id=CHAT):
    return Incoming(
        chat_id=chat_id,
        msg_id=msg_id,
        text=text,
        sent_at=sent,
        edited_at=edited,
        source=source,
        chat_title="Signals VIP",
    )


def events(store):
    return [
        (r["kind"], r["status"]) for r in store.conn.execute("SELECT * FROM events ORDER BY id")
    ]


def claim(store, when=NOW):
    return store.claim_next(iso(when), "test")


CFG = make_config()

# ------------------------------------------------------------------ messages


def test_every_message_is_stored_but_only_matches_become_events(store):
    ingest(store, CFG, msg("BUY BTC 65000", 1), NOW)
    ingest(store, CFG, msg("good morning everyone", 2), NOW)
    assert store.message_count() == 2
    assert events(store) == [("signal", "new")]
    row = store.latest_revision(CHAT, 1)
    assert json.loads(row["keywords"]) == ["buy"] and row["matched"] == 1


def test_media_without_text_is_recorded(store):
    incoming = msg("", 3)
    incoming.has_media = True
    ingest(store, CFG, incoming, NOW)
    row = store.latest_revision(CHAT, 3)
    assert (row["has_media"], row["text"]) == (1, "")
    assert events(store) == []


def test_same_message_twice_is_stored_once(store):
    first = ingest(store, CFG, msg("buy x"), NOW)
    again = ingest(store, CFG, msg("buy x", source="reconcile"), NOW)
    assert (first.action, again.action) == ("inserted", "duplicate")
    assert store.message_count() == 1 and len(events(store)) == 1


# ----------------------------------------------------------------- freshness


def test_old_signal_is_recorded_as_expired(store):
    result = ingest(store, CFG, msg("buy BTC", sent=NOW - timedelta(minutes=30)), NOW)
    assert result.event_status == "expired"
    assert store.event(result.event_id)["note"] == ARRIVED_STALE


def test_signal_within_the_window_is_new_with_a_deadline(store):
    sent = NOW - timedelta(minutes=9)
    result = ingest(store, CFG, msg("buy BTC", sent=sent), NOW)
    event = store.event(result.event_id)
    assert event["status"] == "new"
    assert event["expires_at"] == iso(sent + timedelta(seconds=600))


def test_unclaimed_signal_expires_and_is_never_handed_out(store):
    ingest(store, CFG, msg("buy BTC"), NOW)
    assert claim(store, NOW + timedelta(minutes=11)) is None
    assert events(store) == [("signal", "expired")]


# --------------------------------------------------------- edits, not taken


def test_edit_before_claim_replaces_the_pending_signal(store):
    ingest(store, CFG, msg("buy BTC sl 64000"), NOW)
    later = NOW + timedelta(minutes=1)
    result = ingest(store, CFG, msg("buy BTC sl 63500", edited=later, source="edit"), later)
    assert result.superseded == 1
    assert events(store) == [("signal", "superseded"), ("signal", "new")]
    taken = claim(store, later)
    assert store.message(taken["message_row"])["text"] == "buy BTC sl 63500"


def test_keyword_removed_before_claim_cancels_quietly(store):
    ingest(store, CFG, msg("buy BTC"), NOW)
    ingest(store, CFG, msg("cancelled", edited=NOW, source="edit"), NOW)
    assert events(store) == [("signal", "superseded")]
    assert claim(store) is None


def test_message_becoming_a_signal_through_an_edit(store):
    ingest(store, CFG, msg("BTC looks interesting"), NOW)
    ingest(store, CFG, msg("BTC: buy now", edited=NOW, source="edit"), NOW)
    assert events(store) == [("signal", "new")]


def test_edit_that_does_not_change_text_is_ignored(store):
    ingest(store, CFG, msg("buy BTC"), NOW)
    result = ingest(store, CFG, msg("buy BTC", edited=NOW + timedelta(seconds=5)), NOW)
    assert result.action == "duplicate" and store.message_count() == 1


def test_edit_noticed_by_recheck_without_edit_date_counts_as_fresh(store):
    ingest(store, CFG, msg("buy BTC sl 1"), NOW)
    later = NOW + timedelta(hours=3)  # the original is long expired...
    ingest(store, CFG, msg("buy BTC sl 2", source="reconcile"), later)
    assert events(store)[-1] == ("signal", "new")  # ...but the edit was just noticed


# ------------------------------------------------------------ edits, taken


def test_edit_after_claim_is_an_update_even_without_keywords(store):
    ingest(store, CFG, msg("buy BTC 65000"), NOW)
    claim(store)
    much_later = NOW + timedelta(hours=2)
    result = ingest(
        store, CFG, msg("CANCELLED - do not enter", edited=much_later, source="edit"), much_later
    )
    assert (result.event_kind, result.event_status) == ("update", "new")
    update = store.event(result.event_id)
    assert update["expires_at"] is None  # amendments never expire
    assert claim(store, much_later + timedelta(days=1))["id"] == result.event_id


def test_second_edit_supersedes_an_unclaimed_update(store):
    ingest(store, CFG, msg("buy BTC sl 1"), NOW)
    claim(store)
    ingest(store, CFG, msg("buy BTC sl 2", edited=NOW, source="edit"), NOW)
    ingest(store, CFG, msg("buy BTC sl 3", edited=NOW, source="edit"), NOW)
    assert events(store) == [("signal", "claimed"), ("update", "superseded"), ("update", "new")]


# ----------------------------------------------------------------- deletions


def test_deleting_a_taken_signal_queues_a_delete(store):
    ingest(store, CFG, msg("buy BTC"), NOW)
    claim(store)
    queued = ingest_deletion(store, [CHAT], [1], NOW)
    assert len(queued) == 1
    assert events(store) == [("signal", "claimed"), ("delete", "new")]
    assert store.latest_revision(CHAT, 1)["deleted_at"] == iso(NOW)


def test_deleting_before_claim_cancels_quietly(store):
    ingest(store, CFG, msg("buy BTC"), NOW)
    assert ingest_deletion(store, [CHAT], [1], NOW) == []
    assert events(store) == [("signal", "superseded")]


def test_deleting_an_ordinary_message_only_marks_it(store):
    ingest(store, CFG, msg("hello"), NOW)
    assert ingest_deletion(store, [CHAT], [1], NOW) == []
    assert events(store) == []
    assert store.latest_revision(CHAT, 1)["deleted_at"] is not None


def test_deletion_is_recorded_once_and_unknown_ids_are_ignored(store):
    ingest(store, CFG, msg("buy BTC"), NOW)
    claim(store)
    ingest_deletion(store, [CHAT], [1, 999], NOW)
    ingest_deletion(store, [CHAT], [1], NOW)
    assert events(store) == [("signal", "claimed"), ("delete", "new")]


def test_deletion_only_touches_the_given_chats(store):
    ingest(store, CFG, msg("buy BTC"), NOW)
    assert ingest_deletion(store, [-555], [1], NOW) == []
    assert store.latest_revision(CHAT, 1)["deleted_at"] is None


def test_edits_after_deletion_are_ignored(store):
    ingest(store, CFG, msg("buy BTC"), NOW)
    ingest_deletion(store, [CHAT], [1], NOW)
    result = ingest(store, CFG, msg("buy BTC again", edited=NOW, source="reconcile"), NOW)
    assert result.action == "duplicate"


def test_store_uses_wal_and_survives_reopen(tmp_path):
    path = tmp_path / "q.db"
    first = Store(path)
    assert first.conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    ingest(first, CFG, msg("buy"), NOW)
    first.close()
    second = Store(path)
    assert second.message_count() == 1 and len(events(second)) == 1
