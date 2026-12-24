"""Store tests (docs/03): dedupe, upsert, retention, commands, snapshot."""

from __future__ import annotations

import sqlite3

from modem_manager.adapters.base import (
    Message,
    RawCapture,
    SignalInfo,
    TrafficStat,
)
from modem_manager.store import Store

CAP = RawCapture(
    endpoint="sms/sms-list",
    method="POST",
    request_body="<request><PageIndex>1</PageIndex></request>",
    response_body="<response><Messages><Message><Index>1</Index></Message></Messages></response>",
    http_status=200,
)


def make_message(**overrides) -> Message:
    kwargs = dict(
        modem_index="40001",
        box="inbox",
        phone="+15550001001",
        content="hello archive",
        modem_date_raw="2026-07-19 01:32:37",
        modem_date_epoch=None,
        read=False,
        raw_capture=CAP,
        raw_element="<Message><Index>40001</Index></Message>",
    )
    kwargs.update(overrides)
    return Message(**kwargs)


def test_user_read_overlay_merges_with_modem_flag(tmp_path) -> None:
    store = Store(tmp_path / "a.db")
    msg = make_message()  # read=False by default
    store.upsert_message("modem-1", msg)
    assert store.conversations("modem-1")[0]["unread"] == 1
    assert store.conversations_unread_total("modem-1") == 1
    assert store.mark_conversation_read("modem-1", msg.phone) == 1
    assert store.mark_conversation_read("modem-1", msg.phone) == 0
    assert store.conversations("modem-1")[0]["unread"] == 0
    assert store.conversations_unread_total("modem-1") == 0
    # A resync with the modem still reporting unread must not clear the overlay.
    store.upsert_message("modem-1", make_message())
    assert store.conversations("modem-1")[0]["unread"] == 0
    assert store.unread_inbox_count("modem-1") == 0


def test_conversations_grouped_by_instance_paged_and_searchable(tmp_path) -> None:
    store = Store(tmp_path / "t.db")
    store.upsert_message(
        "modem-1",
        make_message(content="same number, modem one", modem_date_raw="2026-07-19 01:00:00"),
    )
    store.upsert_message(
        "modem-2",
        make_message(content="same number, modem two", modem_date_raw="2026-07-19 02:00:00"),
    )
    store.upsert_message(
        "modem-1",
        make_message(
            phone="+15550002002", content="second thread",
            modem_date_raw="2026-07-19 03:00:00", modem_index="40002",
        ),
    )
    convs = store.conversations()
    assert store.conversations_total() == 3
    keys = {(c["instance_id"], c["phone"]) for c in convs}
    assert keys == {
        ("modem-1", "+15550001001"),
        ("modem-2", "+15550001001"),
        ("modem-1", "+15550002002"),
    }
    by_key = {(c["instance_id"], c["phone"]): c for c in convs}
    assert by_key[("modem-1", "+15550001001")]["last_preview"] == "same number, modem one"
    assert by_key[("modem-2", "+15550001001")]["last_preview"] == "same number, modem two"
    assert by_key[("modem-1", "+15550001001")]["unread"] == 1
    assert len(store.conversations(limit=2, offset=2)) == 1
    found = store.conversations(q="modem two")
    assert [(c["instance_id"], c["phone"]) for c in found] == [("modem-2", "+15550001001")]
    both = store.conversations(phone="+15550001001")
    assert {(c["instance_id"], c["phone"]) for c in both} == {
        ("modem-1", "+15550001001"), ("modem-2", "+15550001001"),
    }
    one = store.conversations(instance="modem-1", phone="+15550001001")
    assert [(c["instance_id"], c["phone"]) for c in one] == [("modem-1", "+15550001001")]
    assert store.distinct_phones("modem-1") == ["+15550001001", "+15550002002"]
    assert store.distinct_phones() == ["+15550001001", "+15550002002"]
    store.close()


def test_list_order_second_sort_is_modem_date(tmp_path) -> None:
    """Bulk-sync ties on first_seen_at must break by modem date (latest first)."""
    store = Store(tmp_path / "t.db")
    # Inserted out of modem-date order, as a paged bulk sync would deliver.
    store.upsert_message("modem-1", make_message(content="middle", modem_date_raw="2026-07-19 12:00:00", modem_index="1"))
    store.upsert_message("modem-1", make_message(content="newest", modem_date_raw="2026-07-19 15:00:00", modem_index="2"))
    store.upsert_message("modem-1", make_message(content="huawei fmt newest", modem_date_raw="26/07/19,16:00:00+08", modem_index="3"))
    store.upsert_message("modem-1", make_message(content="oldest", modem_date_raw="2026-07-19 09:00:00", modem_index="4"))
    with store._lock:  # simulate one bulk-sync timestamp for the whole batch
        store._conn.execute("UPDATE messages SET first_seen_at=1000")
    _total, rows = store.list_messages(instance="modem-1")
    assert [r["content"] for r in rows] == ["huawei fmt newest", "newest", "middle", "oldest"]
    convs = store.conversations(instance="modem-1")
    assert convs[0]["last_preview"] == "huawei fmt newest"
    store.close()


def test_conversation_unread_ignores_present_on_modem(tmp_path) -> None:
    store = Store(tmp_path / "a.db")
    msg_id, _ = store.upsert_message(
        "modem-1",
        make_message(phone="+155****8888", content="cleaned copy", modem_index="40055"),
    )
    store.set_present_by_modem_index("modem-1", "40055", False)
    assert store.get_message(msg_id)["user_read_at"] is None
    assert store.conversations_unread_total(instance_id="modem-1") == 1


def test_mark_conversation_read_up_to_excludes_newer_arrivals(tmp_path) -> None:
    store = Store(tmp_path / "a.db")
    id1, _ = store.upsert_message(
        "modem-1", make_message(phone="+155****7777", content="old")
    )
    id2, _ = store.upsert_message(
        "modem-1", make_message(phone="+155****7777", content="new")
    )
    assert store.mark_conversation_read("modem-1", "+155****7777", up_to_message_id=id1) == 1
    assert store.get_message(id1)["user_read_at"] is not None
    assert store.get_message(id2)["user_read_at"] is None
    assert store.conversations_unread_total(instance_id="modem-1") == 1


def test_backfill_message_epochs(tmp_path) -> None:
    import calendar

    store = Store(tmp_path / "a.db")
    msg_id, _ = store.upsert_message("modem-1", make_message())
    assert store.get_message(msg_id)["modem_date_epoch"] is None
    assert len(store.naive_epoch_deltas("modem-1")) == 1
    assert store.backfill_message_epochs("modem-1", 25200) == 1
    expected = calendar.timegm((2026, 7, 19, 1, 32, 37, 0, 0, 0)) - 25200
    assert store.get_message(msg_id)["modem_date_epoch"] == expected
    assert store.backfill_message_epochs("modem-1", 25200) == 0


def test_phonebook_replace_and_list(tmp_path) -> None:
    store = Store(tmp_path / "a.db")
    store.replace_phonebook("modem-1", [
        {"number": "+15550001111", "name": "Bob"},
        {"number": "+15550002222", "name": ""},
    ])
    contacts = store.list_contacts("modem-1")
    assert [c["name"] for c in contacts] == ["", "Bob"]
    store.replace_phonebook("modem-1", [{"number": "+15550003333", "name": "Cid"}])
    assert [c["number"] for c in store.list_contacts("modem-1")] == ["+15550003333"]


def test_batch_id_not_restamped_on_reseen(tmp_path) -> None:
    store = Store(tmp_path / "a.db")
    b1 = store.start_batch("modem-1", "count-sync")
    msg_id, created = store.upsert_message("modem-1", make_message(content="first"), batch_id=b1)
    assert created
    b2 = store.start_batch("modem-1", "count-sync")
    _again, created2 = store.upsert_message(
        "modem-1", make_message(content="first"), batch_id=b2
    )
    assert not created2
    assert store.get_message(msg_id)["batch_id"] == b1


def test_message_batches_ordering_and_legacy_backfill(tmp_path) -> None:
    path = tmp_path / "t.db"
    store = Store(path)
    p1 = store.start_batch("modem-1", "count-sync")
    store.upsert_message("modem-1", make_message(content="p1 oldest", modem_date_raw="2026-07-19 09:00:00", modem_index="1"), batch_id=p1)
    store.upsert_message("modem-1", make_message(content="p1 newest", modem_date_raw="2026-07-19 15:00:00", modem_index="2"), batch_id=p1)
    p2 = store.start_batch("modem-1", "full-sync")
    assert p2 > p1
    store.upsert_message("modem-1", make_message(content="p2 older date", modem_date_raw="2026-07-19 08:00:00", modem_index="3"), batch_id=p2)
    _total, rows = store.list_messages(instance="modem-1")
    # Pull is primary: the p2 row wins despite its older modem date.
    assert [r["content"] for r in rows] == ["p2 older date", "p1 newest", "p1 oldest"]
    assert rows[0]["batch_id"] == p2
    convs = store.conversations(instance="modem-1")
    assert convs[0]["last_preview"] == "p2 older date"
    # A row archived without a batch backfills on reopen.
    store.upsert_message("modem-1", make_message(content="legacy row", modem_date_raw="2026-07-19 07:00:00", modem_index="4"))
    store.close()
    store2 = Store(path)
    legacy = store2.list_messages(instance="modem-1", q="legacy row")[1][0]
    assert legacy["batch_id"] is not None
    with store2._lock:
        src = store2._conn.execute(
            "SELECT source FROM message_batches WHERE id=?", (legacy["batch_id"],)
        ).fetchone()[0]
    assert src == "legacy-backfill"
    store2.close()


def test_capture_dedupe(tmp_path) -> None:
    store = Store(tmp_path / "t.db")
    first = store.store_capture("modem-1", CAP)
    second = store.store_capture("modem-1", CAP)
    assert first == second
    assert store.capture_count("modem-1") == 1
    store.close()


def test_message_upsert_idempotent_and_created_flag(tmp_path) -> None:
    store = Store(tmp_path / "t.db")
    msg_id, created = store.upsert_message("modem-1", make_message())
    assert created is True
    same_id, created_again = store.upsert_message(
        "modem-1", make_message(read=True, modem_index="40009")
    )
    assert same_id == msg_id
    assert created_again is False
    row = store.get_message(msg_id)
    assert row["read"] == 1
    assert row["modem_index"] == "40009"  # index refreshed on conflict
    assert store.archived_counts("modem-1") == {"inbox": 1}
    store.close()


def test_mark_absent_full_sync(tmp_path) -> None:
    store = Store(tmp_path / "t.db")
    store.upsert_message("modem-1", make_message())
    kept, _ = store.upsert_message(
        "modem-1",
        make_message(modem_index="40002", content="second", modem_date_raw="2026-07-19 02:00:00"),
    )
    from modem_manager.store import content_hash

    kept_hash = content_hash(
        "modem-1", "inbox", "+15550001001", "2026-07-19 02:00:00", "second"
    )
    flipped = store.mark_absent("modem-1", "inbox", {kept_hash})
    assert flipped == 1
    assert store.get_message(kept)["present_on_modem"] == 1
    store.close()


def test_signal_sample_prune_keeps_captures(tmp_path) -> None:
    store = Store(tmp_path / "t.db")
    signal = SignalInfo(rsrp_dbm=-82, raw_capture=CAP)
    store.add_signal_sample("modem-1", signal, ts=1_000_000)
    assert store.capture_count("modem-1") == 1
    store.add_signal_sample("modem-1", signal, ts=1_000_000 + 40 * 86400)
    history = store.signal_history("modem-1", since=0)
    assert len(history) == 1  # old sample pruned
    assert store.capture_count("modem-1") == 1  # captures never pruned with samples
    store.close()


def test_signal_history_limit_keeps_newest(tmp_path) -> None:
    store = Store(tmp_path / "t.db")
    for i in range(5):
        store.add_signal_sample(
            "modem-1", SignalInfo(rsrp_dbm=-80 - i, signal_bars=i), ts=1000 + i * 100
        )
    history = store.signal_history("modem-1", since=0, limit=2)
    assert [s["ts"] for s in history] == [1300, 1400]
    assert history[-1]["signal_bars"] == 4
    store.close()


def test_traffic_upsert_latest(tmp_path) -> None:
    store = Store(tmp_path / "t.db")
    store.upsert_traffic(
        "modem-1",
        TrafficStat(period_start="2026-12-01", up_bytes=10, down_bytes=20, total_bytes=30),
    )
    store.upsert_traffic(
        "modem-1",
        TrafficStat(period_start="2026-12-01", up_bytes=11, down_bytes=25, total_bytes=36),
    )
    latest = store.latest_traffic("modem-1")
    assert latest["up_bytes"] == 11
    assert latest["total_bytes"] == 36
    store.close()


def test_command_idempotency(tmp_path) -> None:
    store = Store(tmp_path / "t.db")
    first, created = store.enqueue_command(
        "modem-1", "sms_send", {"to": "+15550001001", "message": "hi"},
        idempotency_key="deploy-1",
    )
    again, created_again = store.enqueue_command(
        "modem-1", "sms_send", {"to": "+15550001001", "message": "hi"},
        idempotency_key="deploy-1",
    )
    assert first == again
    assert created is True and created_again is False
    store.update_command(first, "success", result={"ok": True})
    assert store.get_command(first)["status"] == "success"
    store.close()


def test_backup_snapshot_integrity(tmp_path) -> None:
    store = Store(tmp_path / "live.db")
    store.upsert_message("modem-1", make_message())
    target = tmp_path / "snap.db"
    store.backup_to(target)
    conn = sqlite3.connect(str(target))
    try:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM raw_captures").fetchone()[0] == 1
    finally:
        conn.close()
    store.close()


def test_sync_state_gains_error_detail_column_on_old_db(tmp_path) -> None:
    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    conn.execute(
        """CREATE TABLE sync_state (
            instance_id TEXT PRIMARY KEY, last_poll_at INTEGER,
            last_full_sync_at INTEGER, last_count_json TEXT,
            consecutive_errors INTEGER NOT NULL DEFAULT 0,
            last_error_class TEXT)"""
    )
    conn.execute(
        "INSERT INTO sync_state VALUES ('modem-1', 111, 222, NULL, 3, 'AttributeError')"
    )
    conn.commit()
    conn.close()
    store = Store(path)
    state = store.get_sync_state("modem-1")
    assert state["last_error_detail"] is None
    assert state["consecutive_errors"] == 3
    store.record_poll(
        "modem-1",
        error_class="AttributeError",
        error_detail="AttributeError: shape boom",
    )
    state = store.get_sync_state("modem-1")
    assert state["last_error_detail"] == "AttributeError: shape boom"
    store.record_poll("modem-1")
    assert store.get_sync_state("modem-1")["last_error_detail"] is None
    store.close()
