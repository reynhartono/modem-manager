"""Poller sync tests against FakeAdapter + temp store (Phase 2)."""

from __future__ import annotations

import pytest

from fake_adapter import FakeAdapter, _msg
from modem_manager.poller import ModemPoller, PollSettings
from modem_manager.store import Store


@pytest.fixture()
def poller(tmp_path):
    store = Store(tmp_path / "archive.db")
    fake = FakeAdapter("modem-1")
    return ModemPoller(store, fake, PollSettings(page_size=2)), store, fake


def test_tz_offset_derived_from_recent_arrivals(poller) -> None:
    import time
    from datetime import datetime, timezone

    from fake_adapter import _msg

    poller, store, fake = poller
    fake.modem_clock = {"epoch": int(time.time()), "tz_offset_seconds": None}
    now = int(time.time())
    wall = datetime.fromtimestamp(now - 120 + 25200, tz=timezone.utc).strftime(
        "%Y-%m-%d %H:%M:%S"
    )
    for i in range(3):
        fake._boxes["inbox"].append(
            _msg(f"4003{i}", "inbox", "+155****6666", f"derive probe {i}", wall, None, False)
        )
    poller.sync_box_once("inbox", full=True)
    # Bulk-sync-like rows archived long after their modem date must not
    # poison the derivation (their deltas scatter far outside the lag window).
    store.upsert_message(
        "modem-1",
        _msg("40040", "inbox", "+155****6666", "bulk old one", "2024-05-17 07:03:55", None, False),
    )
    store.upsert_message(
        "modem-1",
        _msg("40041", "inbox", "+155****6666", "bulk old two", "2025-02-10 11:48:27", None, False),
    )
    poller.poll_status_once(phonebook_force=True)
    assert poller._tz_offset_seconds == 25200
    assert store.get_device_state("modem-1")["clock_tz_source"] == "derived"
    _total, rows = store.list_messages(instance="modem-1", box="inbox", q="derive probe")
    assert len(rows) == 3
    assert all(r["modem_date_epoch"] is not None for r in rows)


def test_modem_clock_backfills_epochs(poller) -> None:
    import calendar

    from fake_adapter import _msg

    poller, store, fake = poller
    fake.modem_clock = {"epoch": 1797630000, "tz_offset_seconds": 25200}
    fake._boxes["inbox"].append(
        _msg("40020", "inbox", "+155****5555", "clock probe", "2026-01-03 00:00:00", None, False)
    )
    poller.poll_status_once()
    poller.sync_box_once("inbox", full=True)
    _total, rows = store.list_messages(instance="modem-1", box="inbox", q="clock probe")
    assert rows[0]["modem_date_epoch"] == calendar.timegm((2026, 1, 3, 0, 0, 0, 0, 0, 0)) - 25200


def test_no_batch_registered_without_new_messages(poller) -> None:
    poller, store, _fake = poller
    poller.cycle_once(force_full=True)

    def batch_count() -> int:
        with store._lock:
            return int(store._conn.execute(
                "SELECT COUNT(*) FROM message_batches"
            ).fetchone()[0])

    assert batch_count() == 1
    poller.cycle_once(force_full=True)  # nothing new on the modem
    assert batch_count() == 1


def test_run_loop_survives_cycle_exception(poller) -> None:
    mp, _store, _fake = poller
    calls = {"n": 0}

    def flaky() -> None:
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("disk full")

    class _StubStop:
        def is_set(self) -> bool:
            return False

        def wait(self, timeout=None) -> bool:
            return False

    mp.cycle_once = flaky  # type: ignore[method-assign]
    mp._stop = _StubStop()  # type: ignore[assignment]
    mp.run_loop(cycles=3)  # must not raise
    assert calls["n"] == 3


def test_cleanup_after_archive_deletes_newly_archived(poller) -> None:
    mp, store, fake = poller
    mp.settings.modem_cleanup_after_archive = True
    stats = mp.sync_box_once("inbox", full=True)
    assert stats["created"] > 0
    assert stats["cleaned"] == stats["created"]
    assert fake._boxes["inbox"] == []
    assert store.present_modem_indexes("modem-1") == []
    assert store.archived_counts("modem-1")["inbox"] == stats["created"]
    stats2 = mp.sync_box_once("inbox", full=True)
    assert stats2["created"] == 0


def test_cleanup_sweep_deletes_all_present_copies(poller) -> None:
    mp, store, fake = poller
    mp.sync_box_once("inbox", full=True)
    mp.sync_box_once("sent", full=True)
    assert store.present_modem_indexes("modem-1")
    cmd_id, _created = store.enqueue_command("modem-1", "cleanup_modem_copies", {})
    assert mp.process_commands_once() >= 1
    cmd = store.get_command(cmd_id)
    assert cmd["status"] == "success"
    assert store.present_modem_indexes("modem-1") == []
    assert fake._boxes["inbox"] == [] and fake._boxes["sent"] == []


def test_sync_upserts_oldest_first_regardless_of_modem_order(poller) -> None:
    poller, store, fake = poller
    # Modem returns pages newest-scrambled (page_size=2 in the fixture);
    # the archive must still be stamped oldest-first, deterministically.
    fake._boxes["inbox"] = [
        _msg("40003", "inbox", "+628001", "third", "2025-03-01 10:00:00", None, True),
        _msg("40001", "inbox", "+628002", "first", "2025-01-01 10:00:00", None, True),
        _msg("40002", "inbox", "+628003", "second", "2025-02-01 10:00:00", None, True),
    ]
    poller.cycle_once(force_full=True)
    with store._lock:
        dates = [
            row[0]
            for row in store._conn.execute(
                "SELECT modem_date_raw FROM messages WHERE box = 'inbox' ORDER BY id"
            ).fetchall()
        ]
    assert dates == [
        "2025-01-01 10:00:00",
        "2025-02-01 10:00:00",
        "2025-03-01 10:00:00",
    ]


def test_full_sync_not_due_again_immediately(poller) -> None:
    poller, _store, _fake = poller
    poller.cycle_once(force_full=True)
    summary = poller.cycle_once()
    assert "full_sync" not in summary


def test_full_sync_archives_all_boxes(poller) -> None:
    poller_obj, store, _fake = poller
    summary = poller_obj.cycle_once(force_full=True)
    assert summary["errors"] == []
    counts = store.archived_counts("modem-1")
    assert counts == {"inbox": 3, "sent": 1, "draft": 1}
    assert store.latest_signal("modem-1")["rsrp_dbm"] == -95
    assert store.latest_traffic("modem-1")["total_bytes"] == 300
    assert store.get_device_info("modem-1")["model"] == "FakeModem 3000"
    state = store.get_sync_state("modem-1")
    assert state["last_count_json"]
    assert state["consecutive_errors"] == 0


def test_second_cycle_no_duplicate_messages(poller) -> None:
    poller_obj, store, _fake = poller
    poller_obj.cycle_once(force_full=True)
    summary = poller_obj.cycle_once(force_full=True)
    assert store.archived_counts("modem-1") == {"inbox": 3, "sent": 1, "draft": 1}
    assert summary["full_sync"]["inbox"]["created"] == 0


def test_absent_flip_on_full_sync_only(poller) -> None:
    poller_obj, store, fake = poller
    poller_obj.cycle_once(force_full=True)
    # Modem loses a message (e.g. deleted in stock UI).
    fake._boxes["inbox"] = fake._boxes["inbox"][:2]
    summary = poller_obj.cycle_once(force_full=True)
    assert summary["full_sync"]["inbox"]["absent"] == 1
    total, rows = store.list_messages(instance="modem-1", box="inbox", limit=10)
    assert total == 3  # archive never deletes
    assert sum(r["present_on_modem"] for r in rows) == 2


def test_unknown_command_type_marks_unsupported(poller) -> None:
    poller_obj, store, _fake = poller
    cmd_id, _created = store.enqueue_command(
        "modem-1", "bogus_type", {}, idempotency_key="k1"
    )
    assert poller_obj.process_commands_once() == 1
    cmd = store.get_command(cmd_id)
    assert cmd["status"] == "unsupported"


# -- Error detail + transition logging (2026-12-24 incident) -----------------

def _boom_status(fake, exc: Exception) -> None:
    def boom():
        raise exc
    fake.get_status = boom  # type: ignore[method-assign]


def test_cycle_records_shape_error_detail(poller) -> None:
    poller_obj, store, fake = poller
    _boom_status(fake, AttributeError("'str' object has no attribute 'get'"))
    summary = poller_obj.cycle_once(force_full=True)
    assert "AttributeError" in summary["errors"]
    state = store.get_sync_state("modem-1")
    assert state["consecutive_errors"] >= 1
    assert "AttributeError" in (state["last_error_detail"] or "")
    assert "no attribute 'get'" in state["last_error_detail"]


def test_cycle_clears_error_detail_on_success(poller) -> None:
    poller_obj, store, fake = poller
    orig = fake.get_status
    _boom_status(fake, AttributeError("shape boom"))
    poller_obj.cycle_once(force_full=True)
    assert store.get_sync_state("modem-1")["last_error_detail"]
    fake.get_status = orig  # type: ignore[method-assign]
    poller_obj.cycle_once(force_full=True)
    state = store.get_sync_state("modem-1")
    assert state["last_error_detail"] is None
    assert state["consecutive_errors"] == 0


def test_cycle_detail_skips_modem_errors(poller) -> None:
    from modem_manager.adapters.base import ModemError

    poller_obj, store, fake = poller
    _boom_status(fake, ModemError("100003: No rights (needs login)"))
    poller_obj.cycle_once(force_full=True)
    state = store.get_sync_state("modem-1")
    assert state["last_error_class"] == "ModemError"
    assert state["last_error_detail"] is None


def test_cycle_logs_section_failure_once_per_signature(poller, caplog) -> None:
    import logging

    poller_obj, _store, fake = poller
    _boom_status(fake, AttributeError("shape boom"))
    with caplog.at_level(logging.ERROR, logger="modem_manager.poller"):
        poller_obj.cycle_once(force_full=True)
        poller_obj.cycle_once(force_full=True)
    hits = [r for r in caplog.records if "shape boom" in r.getMessage()]
    assert len(hits) == 1
