"""ZTE skeleton tests (Phase 5): registered, cleanly unsupported, no network."""

from __future__ import annotations

import pytest

from modem_manager.adapters import ADAPTER_META, get_adapter
from modem_manager.adapters.base import NotSupportedError


@pytest.fixture()
def zte_adapter():
    # Dummy credentials only; construction must not touch the network.
    return get_adapter(
        "zte", "modem-zte", url="http://192.0.2.1", username="u", password="p"
    )


def test_zte_registered_and_factory_creates(zte_adapter) -> None:
    assert zte_adapter.slug == "zte"
    assert zte_adapter.instance_id == "modem-zte"
    assert "zte" in ADAPTER_META
    assert "huawei" in ADAPTER_META


def test_zte_capabilities_all_unsupported(zte_adapter) -> None:
    caps = zte_adapter.capabilities
    assert caps.supports_inbox is False
    assert caps.supports_outbox is False
    assert caps.supports_send is False
    assert caps.supports_ussd is False
    assert caps.supports_stk is False
    assert caps.supports_delete is False


def test_zte_operations_raise_not_supported(zte_adapter) -> None:
    with pytest.raises(NotSupportedError):
        zte_adapter.check_health()
    with pytest.raises(NotSupportedError):
        zte_adapter.get_status()
    with pytest.raises(NotSupportedError):
        zte_adapter.get_sms_count("inbox")
    with pytest.raises(NotSupportedError):
        zte_adapter.get_messages("inbox")
    # Inherited Phase 3 defaults behave the same way.
    with pytest.raises(NotSupportedError):
        zte_adapter.send_sms(["+15550001001"], "hi")


def test_unknown_brand_lists_accepted() -> None:
    with pytest.raises(ValueError, match="huawei"):
        get_adapter("bogus", "x", url="http://192.0.2.1", username="u", password="p")
