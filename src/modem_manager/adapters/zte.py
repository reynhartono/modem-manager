"""ZTE adapter — registered skeleton pending a hardware spike (Phase 5).

No ZTE LTE hardware is available in the lab to spike against (the ZTE
unit on the LAN is an ONT, not an SMS-capable CPE), so per docs/02 the
capability flags stay False and every operation raises
``NotSupportedError`` cleanly instead of guessing a protocol.

Spike checklist when hardware lands:
  1. Confirm auth flow (session cookie/token endpoints) and expiry.
  2. Catalog SMS list/count/signal endpoints from the device web UI JS,
     like the Huawei spike (docs/09 Phase 1 findings).
  3. Verify verbatim raw capture is possible on the transport; if the
     client library parses-and-discards, capture at the HTTP layer.
  4. Set capability flags only from live-verified behavior.
"""

from __future__ import annotations

from .base import (
    Capabilities,
    DeviceInfo,
    Message,
    ModemAdapter,
    NotSupportedError,
    SignalInfo,
)

_SPIKE_PENDING = (
    "ZTE adapter is a registered skeleton pending a hardware spike "
    "(docs/02 brand matrix); no operation is implemented yet"
)


class ZteAdapter(ModemAdapter):
    slug = "zte"
    capabilities = Capabilities(supports_inbox=False, needs_username=True)

    def __init__(self, instance_id: str, url: str, username: str, password: str) -> None:
        self.instance_id = instance_id
        self.url = url
        self._username = username
        self._password = password

    def _unsupported(self) -> NotSupportedError:
        return NotSupportedError(_SPIKE_PENDING)

    def check_health(self) -> DeviceInfo:
        raise self._unsupported()

    def get_status(self) -> SignalInfo:
        raise self._unsupported()

    def get_sms_count(self, box: str) -> int:
        raise self._unsupported()

    def get_messages(self, box: str, page: int = 1, page_size: int = 20) -> list[Message]:
        raise self._unsupported()
