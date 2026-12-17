"""Poller sync tests against FakeAdapter + temp store (Phase 2)."""

from __future__ import annotations

import pytest

from fake_adapter import FakeAdapter
from modem_manager.poller import ModemPoller, PollSettings
from modem_manager.store import Store


@pytest.fixture()
def poller(tmp_path):
    store = Store(tmp_path / "archive.db")
    fake = FakeAdapter("modem-1")
    return ModemPoller(store, fake, PollSettings(page_size=2)), store, fake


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
