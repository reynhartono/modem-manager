"""Adapter contract tests (docs/02): every adapter must pass, capability-aware."""

from __future__ import annotations

import pytest

from fake_adapter import FakeAdapter
from modem_manager.adapters.base import BOXES


@pytest.fixture()
def adapter() -> FakeAdapter:
    return FakeAdapter()


def test_health(adapter: FakeAdapter) -> None:
    info = adapter.check_health()
    assert info.model
    assert info.firmware


def test_status_fields(adapter: FakeAdapter) -> None:
    status = adapter.get_status()
    assert status.rsrp_dbm is not None
    assert status.rsrq_db is not None


def test_counts_match_lists(adapter: FakeAdapter) -> None:
    for box in BOXES:
        msgs = adapter.get_messages(box, page=1, page_size=100)
        assert adapter.get_sms_count(box) == len(msgs)
        assert all(m.box == box for m in msgs)


def test_paging_partitions(adapter: FakeAdapter) -> None:
    seen: list[str] = []
    page = 1
    while True:
        batch = adapter.get_messages("inbox", page=page, page_size=2)
        if not batch:
            break
        seen.extend(m.modem_index for m in batch)
        page += 1
    assert seen == ["50001", "50002", "50003"]
    assert len(seen) == len(set(seen))


def test_message_shape(adapter: FakeAdapter) -> None:
    msg = adapter.get_messages("inbox", page=1, page_size=1)[0]
    assert msg.modem_index == "50001"
    assert msg.phone.startswith("+1555")
    assert msg.content
    assert isinstance(msg.read, bool)


def test_unknown_box_rejected(adapter: FakeAdapter) -> None:
    with pytest.raises(ValueError):
        adapter.get_messages("spam")
    with pytest.raises(ValueError):
        adapter.get_sms_count("spam")


def test_capability_flags(adapter: FakeAdapter) -> None:
    caps = adapter.capabilities
    assert caps.supports_inbox
    assert caps.supports_outbox
    assert caps.needs_username is False
