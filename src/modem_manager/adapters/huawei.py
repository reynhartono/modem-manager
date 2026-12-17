"""Huawei HiLink adapter (B310 class) via huawei-lte-api (decision D13).

Phase 1 scope: read-only — check_health / get_status / get_sms_count /
get_messages. Write paths (send/USSD/STK) land in Phase 3 per roadmap.

Adapter-side extensions over the library (no fork):
- verbatim capture hook on a caller-supplied requests.Session (D11)
- one-shot relogin on LoginRequired, then SessionExpiredError
- library loggers pinned to WARNING (library DEBUG-logs bodies and, in
  Connection init, credentials — docs/07)
"""

from __future__ import annotations

import logging
import re
from collections import OrderedDict
from datetime import datetime, timezone
from typing import Any, Callable, TypeVar
from urllib.parse import urlparse

# Pin BEFORE any Connection is constructed (docs/07 logging hygiene).
logging.getLogger("huawei_lte_api").setLevel(logging.WARNING)

import requests  # noqa: E402
from huawei_lte_api.Client import Client  # noqa: E402
from huawei_lte_api.Connection import Connection  # noqa: E402
from huawei_lte_api.enums.sms import BoxTypeEnum, SortTypeEnum  # noqa: E402
from huawei_lte_api.exceptions import (  # noqa: E402
    LoginErrorInvalidCredentialsException,
    LoginErrorUsernamePasswordModifyException,
    LoginErrorUsernamePasswordOverrunException,
    ResponseErrorLoginCsrfException,
    ResponseErrorLoginRequiredException,
)

from .base import (  # noqa: E402
    Capabilities,
    DeviceInfo,
    Message,
    ModemAdapter,
    ModemAuthError,
    ModemError,
    RawCapture,
    SessionExpiredError,
    SignalInfo,
    TrafficStat,
    _check_box,
)

# Capture allowlist (subsystems only; auth/token/CSRF/index excluded).
_CAPTURE_PREFIXES = (
    "sms/",
    "ussd/",
    "stk/",
    "device/",
    "monitoring/",
    "net/",
    "pb/",
    "config/stk/",
)
_LOGIN_ERRORS = (
    LoginErrorInvalidCredentialsException,
    LoginErrorUsernamePasswordOverrunException,
    LoginErrorUsernamePasswordModifyException,
)
_EXPIRED_ERRORS = (
    ResponseErrorLoginRequiredException,
    ResponseErrorLoginCsrfException,
)
_BOX_TYPES = {
    "inbox": BoxTypeEnum.LOCAL_INBOX,
    "sent": BoxTypeEnum.LOCAL_SENT,
    "draft": BoxTypeEnum.LOCAL_DRAFT,
}
_COUNT_KEYS = {
    "inbox": ("localinbox", "siminbox", "inboxcount", "inbox"),
    "sent": ("localoutbox", "localsent", "simoutbox", "simsent", "sentcount", "sent"),
    "draft": ("localdraft", "simdraft", "draftcount", "draft"),
}
_NUMBER_RE = re.compile(r"\s*(-?\d+(?:\.\d+)?)")
_MESSAGE_RE = re.compile(r"<Message>.*?</Message>", re.DOTALL)
_TZ_SHORT_RE = re.compile(r"([+-]\d{2})$")

T = TypeVar("T")


def _decode_body(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, bytes):
        # Verbatim bytes decoded for TEXT storage; undecodable sequences
        # (e.g. CESU-8 emoji from firmware) become U+FFFD — parsed dicts
        # remain the mapping source, captures preserve structure/fields.
        return value.decode("utf-8", errors="replace")
    return str(value)


def _as_int(value: Any) -> int | None:
    # Firmware sends unit suffixes: "-82dBm", "-7dB" (live-verified Phase 1).
    match = _NUMBER_RE.match(str(value)) if value is not None else None
    return int(float(match.group(1))) if match else None


def _as_float(value: Any) -> float | None:
    match = _NUMBER_RE.match(str(value)) if value is not None else None
    return float(match.group(1)) if match else None


def _lower_dict(d: dict[str, Any]) -> dict[str, Any]:
    return {str(k).lower(): v for k, v in d.items()}


def _pick(d_lower: dict[str, Any], candidates: tuple[str, ...]) -> Any:
    for key in candidates:
        if key in d_lower and d_lower[key] not in (None, ""):
            return d_lower[key]
    return None


def _parse_huawei_date(raw: str) -> int | None:
    """HiLink dates look like '26/01/03,10:30:00+08' (yy/mm/dd,hh:mm:ss±tz)."""
    if not raw:
        return None
    text = raw.strip()
    normalized = _TZ_SHORT_RE.sub(r"\1:00", text)
    for fmt in (
        "%y/%m/%d,%H:%M:%S%z",
        "%y/%m/%d,%H:%M:%S",
        "%Y-%m-%dT%H:%M:%S%z",
        "%Y-%m-%d %H:%M:%S%z",
        "%Y-%m-%d %H:%M:%S",
    ):
        try:
            dt = datetime.strptime(normalized, fmt)
        except ValueError:
            continue
        return int(dt.timestamp()) if dt.tzinfo is not None else None
    try:
        dt = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    return int(dt.timestamp()) if dt.tzinfo is not None else None


class HuaweiAdapter(ModemAdapter):
    slug = "huawei"
    capabilities = Capabilities(
        supports_inbox=True,
        supports_outbox=True,
        supports_draft=True,
        supports_mark_read=False,
        supports_delete=False,
        supports_ussd=False,
        supports_stk=False,
        needs_username=True,
    )

    def __init__(
        self,
        instance_id: str,
        url: str = "",
        username: str | None = None,
        password: str | None = None,
        timeout: float = 10.0,
        _client: Any = None,
        _connection: Any = None,
    ) -> None:
        super().__init__(instance_id)
        self._username = username
        self._password = password
        self._captures: list[RawCapture] = []
        if _client is not None:
            # Test seam: stub client/connection, no network objects.
            self._client = _client
            self._connection = _connection
            return
        session = requests.Session()
        session.hooks["response"].append(self._record_response)
        self._connection = Connection(
            url,
            username=username,
            password=password,
            timeout=timeout,
            requests_session=session,
        )
        self._client = Client(self._connection)

    # -- capture hook -----------------------------------------------------
    def _record_response(self, response: Any, *args: Any, **kwargs: Any) -> None:
        try:
            self._append_capture(response)
        except Exception:
            pass  # capture must never break a modem call

    def _append_capture(self, response: Any) -> None:
        path = urlparse(str(getattr(response, "url", ""))).path
        endpoint = path[len("/api/"):] if path.startswith("/api/") else path.lstrip("/")
        if not endpoint.startswith(_CAPTURE_PREFIXES):
            return
        request = getattr(response, "request", None)
        body = getattr(response, "content", None)
        if body is None:
            body = getattr(response, "text", "")
        self._captures.append(
            RawCapture(
                endpoint=endpoint,
                method=str(getattr(request, "method", "") or ""),
                request_body=_decode_body(getattr(request, "body", None)),
                response_body=_decode_body(body) or "",
                http_status=int(getattr(response, "status_code", 0) or 0),
            )
        )

    def _take_captures(self) -> list[RawCapture]:
        caps = list(self._captures)
        self._captures.clear()
        return caps

    @staticmethod
    def _last_capture(
        caps: list[RawCapture], suffix: str | None = None
    ) -> RawCapture | None:
        for cap in reversed(caps):
            if suffix is None or cap.endpoint.endswith(suffix):
                return cap
        return None

    # -- relogin-aware call wrapper ---------------------------------------
    def _relogin(self) -> None:
        user_session = getattr(self._connection, "user_session", None)
        if user_session is None:
            raise SessionExpiredError("no user session (credentials not configured)")
        try:
            user_session.login(
                self._username or "admin",
                self._password,
                force_new_login=True,
            )
        except _LOGIN_ERRORS as exc:
            raise ModemAuthError(type(exc).__name__) from exc

    def _call(self, fn: Callable[[], T]) -> tuple[T, list[RawCapture]]:
        self._captures.clear()
        try:
            result = fn()
        except _EXPIRED_ERRORS:
            self._relogin()
            self._captures.clear()
            try:
                result = fn()
            except _EXPIRED_ERRORS as exc:
                raise SessionExpiredError(type(exc).__name__) from exc
        except _LOGIN_ERRORS as exc:
            raise ModemAuthError(type(exc).__name__) from exc
        return result, self._take_captures()

    # -- Phase 1 read-only surface -----------------------------------------
    def check_health(self) -> DeviceInfo:
        info, caps = self._call(self._client.device.basic_information)
        lowered = _lower_dict(info)
        model = _pick(
            lowered,
            ("devicename", "modelname", "model", "productname", "devname"),
        )
        firmware = _pick(
            lowered,
            ("softwareversion", "swversion", "firmwareversion", "versionstr", "version"),
        )
        return DeviceInfo(
            model=str(model) if model is not None else None,
            firmware=str(firmware) if firmware is not None else None,
            raw_capture=self._last_capture(caps),
        )

    def get_status(self) -> SignalInfo:
        signal, caps = self._call(self._client.device.signal)
        status: dict[str, Any] = {}
        status_caps: list[RawCapture] = []
        try:
            status, status_caps = self._call(self._client.monitoring.status)
        except ModemError:
            status, status_caps = {}, []
        sig = _lower_dict(signal)
        sta = _lower_dict(status)
        network_type = _pick(
            sta, ("currentnetworktype", "networktype", "currentsystemtype")
        ) or _pick(sig, ("currentnetworktype", "networktype"))
        operator = _pick(sta, ("providername", "fullname", "operatorname", "plmnname"))
        plmn = _pick(sta, ("plmn", "currentplmn")) or _pick(sig, ("plmn",))
        band = _pick(sta, ("band", "currentband")) or _pick(sig, ("band",))
        cell_id = _pick(sta, ("cellid", "cell_id", "cid")) or _pick(
            sig, ("cell_id", "cellid", "cid")
        )
        signal_bars = _as_int(_pick(sig, ("signalbar", "signalbars", "bars")))
        if signal_bars is None:  # B310-class: bars live in monitoring/status
            signal_bars = _as_int(_pick(sta, ("signalicon", "maxsignal")))
        return SignalInfo(
            rsrp_dbm=_as_int(_pick(sig, ("rsrp",))),
            rsrq_db=_as_float(_pick(sig, ("rsrq",))),
            sinr_db=_as_float(_pick(sig, ("sinr",))),
            rssi_dbm=_as_int(_pick(sig, ("rssi",))),
            signal_bars=signal_bars,
            network_type=str(network_type) if network_type is not None else None,
            band=str(band) if band is not None else None,
            cell_id=str(cell_id) if cell_id is not None else None,
            plmn=str(plmn) if plmn is not None else None,
            operator=str(operator) if operator is not None else None,
            raw_capture=self._last_capture(caps, "device/signal"),
            status_capture=self._last_capture(status_caps, "monitoring/status"),
        )

    def get_traffic(self) -> TrafficStat:
        totals, total_caps = self._call(
            lambda: self._client.monitoring.traffic_statistics()
        )
        try:
            month, month_caps = self._call(
                lambda: self._client.monitoring.month_statistics()
            )
        except ModemError:
            month, month_caps = {}, []
        merged = _lower_dict(totals)
        merged.update(_lower_dict(month))  # month counters win (docs/06)
        up = _as_int(_pick(merged, ("currentmonthupload", "totalup", "upbytes", "upload", "up")))
        down = _as_int(
            _pick(merged, ("currentmonthdownload", "totaldown", "downbytes", "download", "down"))
        )
        total = _as_int(_pick(merged, ("totalbytes", "total")))
        if total is None and up is not None and down is not None:
            total = up + down
        capture = self._last_capture(month_caps, "month_statistics") or self._last_capture(
            total_caps, "traffic-statistics"
        )
        return TrafficStat(
            period_start=datetime.now(timezone.utc).strftime("%Y-%m-01"),
            up_bytes=up,
            down_bytes=down,
            total_bytes=total,
            raw_capture=capture,
        )

    def get_sms_count(self, box: str) -> int:
        _check_box(box)
        counts, _caps = self._call(self._client.sms.sms_count)
        lowered = _lower_dict(counts)
        value = _pick(lowered, _COUNT_KEYS[box])
        result = _as_int(value)
        if result is None:
            raise ModemError(f"sms-count response missing {box} counter")
        return result

    def get_messages(
        self, box: str, page: int = 1, page_size: int = 20
    ) -> list[Message]:
        _check_box(box)
        result, caps = self._call(
            lambda: self._client.sms.get_sms_list(
                page=page,
                box_type=_BOX_TYPES[box],
                read_count=page_size,
                sort_type=SortTypeEnum.DATE,
                ascending=False,
            )
        )
        raw_messages = result.get("Messages", {}).get("Message", [])
        if isinstance(raw_messages, dict):
            raw_messages = [raw_messages]
        capture = self._last_capture(caps, "sms/sms-list")
        slices = self._slice_messages(capture.response_body) if capture else []
        aligned = len(slices) == len(raw_messages)
        messages: list[Message] = []
        for idx, raw in enumerate(raw_messages):
            content = raw.get("Content", "")
            if isinstance(content, dict):
                content = content.get("#text", "")
            date_raw = str(raw.get("Date", "") or "")
            messages.append(
                Message(
                    modem_index=str(raw.get("Index", "")),
                    box=box,
                    phone=str(raw.get("Phone", "") or ""),
                    content=str(content or ""),
                    modem_date_raw=date_raw,
                    modem_date_epoch=_parse_huawei_date(date_raw),
                    read=str(raw.get("Smstat", "")) == "1",
                    is_part=str(raw.get("SmsType", "")) == "2",
                    raw_capture=capture,
                    raw_element=slices[idx] if aligned else None,
                )
            )
        return messages

    @staticmethod
    def _slice_messages(body: str) -> list[str]:
        """Byte-exact <Message> element slices, in document order."""
        return _MESSAGE_RE.findall(body or "")

    def close(self) -> None:
        closer = getattr(self._connection, "close", None)
        if callable(closer):
            try:
                closer()
            except Exception:
                pass

    # -- Phase 1 probe helpers (read-only; used by modem_manager.probe) ----
    def probe_force_relogin(self) -> DeviceInfo:
        """Log out, then prove the next call re-authenticates (Phase 1 exit)."""
        user_session = getattr(self._connection, "user_session", None)
        if user_session is not None:
            try:
                user_session.logout()
            except Exception:
                pass
        return self.check_health()

    def stk_config(self) -> tuple[dict[str, Any], RawCapture | None]:
        """Fetch stk config flags (config/stk/config.xml; read-only)."""
        result, caps = self._call(lambda: self._client.config_stk.config())
        return result, self._last_capture(caps, "stk/config.xml")

    def stk_enter_main_menu(
        self, page_size: int = 10
    ) -> tuple[dict[str, Any], RawCapture | None]:
        """Enter the STK main menu once and return the proactive command.

        Payload mirrors the modem's own stk.js initial main request —
        dataInit sets MenuLevel=255 (meaning "no current menu") and
        PageIndex=1 before the first enter call (live-verified Phase 1:
        MenuLevel 0/PageIndex 0 is rejected with modem error 100010).
        No selection or input is ever sent back — the session is left
        to time out (Phase 1 spike).
        """
        payload = OrderedDict(
            [
                ("CmdType", 0),
                ("CmdIndex", 0),
                ("Result", 15),
                ("DataType", 0),
                ("Data", 0),
                ("MenuLevel", 255),
                ("PageIndex", 1),
                ("ReadCount", page_size),
                ("IsJumpPage", 0),
            ]
        )
        result, caps = self._call(
            lambda: self._connection.post_get("stk/stk-get-main", payload)
        )
        return result, self._last_capture(caps, "stk/stk-get-main")
