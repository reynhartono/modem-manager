"""Canonical adapter contract (docs/01-domain.md, docs/02-adapters.md).

Adapters return these types only — never brand dicts. Every object that
came from a modem HTTP exchange carries the verbatim capture behind it
(decision D11); library-parsed dicts are mapping input only.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Literal

Box = Literal["inbox", "sent", "draft"]
BOXES: tuple[str, ...] = ("inbox", "sent", "draft")


class ModemError(Exception):
    """Base for adapter failures surfaced to core."""


class SessionExpiredError(ModemError):
    """Modem session died and relogin did not recover it."""


class ModemAuthError(ModemError):
    """Configured credentials were rejected by the modem."""


class NotSupportedError(ModemError):
    """Operation outside this adapter's capabilities (maps to HTTP 501)."""


@dataclass(frozen=True)
class RawCapture:
    """One verbatim HTTP exchange (request + response bodies as sent)."""

    endpoint: str
    method: str
    request_body: str | None
    response_body: str
    http_status: int


@dataclass(frozen=True)
class Capabilities:
    supports_inbox: bool = True
    supports_outbox: bool = False
    supports_draft: bool = False
    supports_send: bool = False
    supports_mark_read: bool = False
    supports_delete: bool = False
    supports_ussd: bool = False
    supports_stk: bool = False
    supports_contacts: bool = False
    needs_username: bool = True


@dataclass
class Message:
    modem_index: str
    box: str
    phone: str
    content: str
    modem_date_raw: str
    modem_date_epoch: int | None
    read: bool
    is_part: bool = False
    concat_ref: str | None = None
    part_index: int | None = None
    part_count: int | None = None
    raw_capture: RawCapture | None = None
    raw_element: str | None = None


@dataclass
class SignalInfo:
    rsrp_dbm: int | None = None
    rsrq_db: float | None = None
    sinr_db: float | None = None
    rssi_dbm: int | None = None
    signal_bars: int | None = None
    network_type: str | None = None
    band: str | None = None
    cell_id: str | None = None
    pci: str | None = None
    plmn: str | None = None
    operator: str | None = None
    raw_capture: RawCapture | None = None
    status_capture: RawCapture | None = None


@dataclass
class TrafficStat:
    """Cumulative counters for one period (adapter-reported, raw preserved)."""

    period_start: str | None = None  # ISO date YYYY-MM-DD of period start
    up_bytes: int | None = None
    down_bytes: int | None = None
    total_bytes: int | None = None
    session_up_bytes: int | None = None  # bytes since current connection (live counters)
    session_down_bytes: int | None = None
    rate_up_bps: int | None = None  # current throughput, bytes/s (live)
    rate_down_bps: int | None = None
    session_connect_seconds: int | None = None  # current connection uptime (live)
    total_connect_seconds: int | None = None  # cumulative connect time (live)
    raw_capture: RawCapture | None = None


@dataclass
class UssdPollResult:
    """One USSD dialog poll: content waiting + whether dialog is active."""

    has_dialog: bool
    content: str = ""
    captures: list[RawCapture] = field(default_factory=list)


@dataclass
class StkStep:
    """One proactive-command exchange in a scripted STK run (docs/01)."""

    seq: int
    cmd_type: int | None
    cmd_type_name: str
    cmd_index: int | None = None
    text: str = ""
    items: list[str] = field(default_factory=list)
    response_sent: dict[str, Any] | None = None
    raw_capture: RawCapture | None = None


@dataclass
class StkRunResult:
    status: str  # success | timeout | error | blocked_cmdtype
    steps: list[StkStep] = field(default_factory=list)
    error_detail: str | None = None


@dataclass
class DeviceInfo:
    model: str | None = None
    firmware: str | None = None
    raw_capture: RawCapture | None = None


def _check_box(box: str) -> str:
    if box not in BOXES:
        raise ValueError(f"unknown box {box!r}; expected one of {BOXES}")
    return box


class ModemAdapter(ABC):
    """One adapter instance per modem instance, owned by its poller."""

    slug: str = ""
    capabilities: Capabilities = Capabilities()

    def __init__(self, instance_id: str) -> None:
        self.instance_id = instance_id

    @abstractmethod
    def check_health(self) -> DeviceInfo:
        """Lightweight authenticated call proving the session works."""

    @abstractmethod
    def get_status(self) -> SignalInfo:
        """Current signal/status sample."""

    @abstractmethod
    def get_sms_count(self, box: str) -> int:
        """Message count for one box."""

    @abstractmethod
    def get_messages(
        self, box: str, page: int = 1, page_size: int = 20
    ) -> list[Message]:
        """One page of a box, newest first."""

    def get_modem_clock(self) -> dict[str, Any]:
        """Modem SNTP clock: {epoch (true), tz_offset_seconds east of UTC}."""
        return {"epoch": None, "tz_offset_seconds": None}

    def get_phonebook(self) -> list[dict[str, Any]]:
        """Stored phonebook entries ({number, name}); default: none."""
        return []

    def get_device_state(self) -> dict[str, Any]:
        """Latest SIM/network/notification state snapshot (best-effort subset)."""
        return {}

    def get_traffic(self) -> TrafficStat:
        """Cumulative counter snapshot. Default: unsupported."""
        raise NotSupportedError(f"adapter '{self.slug}' has no traffic counter")

    # -- Phase 3 write paths (default: unsupported) ----------------------------
    def send_sms(self, phone_numbers: list[str], message: str) -> list[RawCapture]:
        """Send an SMS; returns captures for audit. Default: unsupported."""
        raise NotSupportedError(f"adapter '{self.slug}' cannot send SMS")

    def delete_message(self, modem_index: str) -> list[RawCapture]:
        """Delete the modem-side copy only. Default: unsupported."""
        raise NotSupportedError(f"adapter '{self.slug}' cannot delete messages")

    def ussd_send(self, code: str) -> list[RawCapture]:
        """Start a USSD dialog. Default: unsupported."""
        raise NotSupportedError(f"adapter '{self.slug}' has no USSD")

    def ussd_poll(self) -> UssdPollResult:
        """Poll the active USSD dialog once. Default: unsupported."""
        raise NotSupportedError(f"adapter '{self.slug}' has no USSD")

    def ussd_reply(self, text: str) -> list[RawCapture]:
        """Reply inside an active USSD dialog. Default: unsupported."""
        raise NotSupportedError(f"adapter '{self.slug}' has no USSD")

    def ussd_release(self) -> list[RawCapture]:
        """Release/abandon the active USSD dialog. Default: unsupported."""
        raise NotSupportedError(f"adapter '{self.slug}' has no USSD")

    def run_stk(self, script: list[dict[str, Any]]) -> StkRunResult:
        """Execute a scripted SIM Toolkit traversal. Default: unsupported."""
        raise NotSupportedError(f"adapter '{self.slug}' has no SIM Toolkit")

    def stk_session_start(self) -> tuple[dict[str, Any], list[RawCapture]]:
        """Start a stateful STK session; returns (state, captures)."""
        raise NotSupportedError(f"adapter '{self.slug}' has no stateful SIM Toolkit session")

    def stk_session_select(self, state: dict[str, Any], index: int) -> tuple[dict[str, Any], list[RawCapture]]:
        """Select the 1-based menu item in a stateful STK session."""
        raise NotSupportedError(f"adapter '{self.slug}' has no stateful SIM Toolkit session")

    def stk_session_input(self, state: dict[str, Any], text: str) -> tuple[dict[str, Any], list[RawCapture]]:
        """Answer a pending GetInput/GetInkey prompt in a stateful session."""
        raise NotSupportedError(f"adapter '{self.slug}' has no stateful SIM Toolkit session")

    def stk_session_ok(self, state: dict[str, Any]) -> tuple[dict[str, Any], list[RawCapture]]:
        """Confirm a pending DisplayText in a stateful STK session."""
        raise NotSupportedError(f"adapter '{self.slug}' has no stateful SIM Toolkit session")

    def stk_session_cancel(self, state: dict[str, Any]) -> tuple[dict[str, Any], list[RawCapture]]:
        """Cancel a pending DisplayText (EndSession response) in a session."""
        raise NotSupportedError(f"adapter '{self.slug}' has no stateful SIM Toolkit session")

    def stk_session_back(self, state: dict[str, Any]) -> tuple[dict[str, Any], list[RawCapture]]:
        """Go back one menu level in a stateful STK session."""
        raise NotSupportedError(f"adapter '{self.slug}' has no stateful SIM Toolkit session")

    def stk_session_end(self, state: dict[str, Any]) -> tuple[dict[str, Any], list[RawCapture]]:
        """End a stateful STK session (best effort on the modem side)."""
        raise NotSupportedError(f"adapter '{self.slug}' has no stateful SIM Toolkit session")

    def close(self) -> None:
        """Release the modem session. Default: nothing to release."""
