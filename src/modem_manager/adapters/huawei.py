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

import calendar
import logging
import re
import time
from collections import OrderedDict
from datetime import datetime, timezone
from typing import Any, Callable, TypeVar
from urllib.parse import urlparse

# Pin BEFORE any Connection is constructed (docs/07 logging hygiene).
logging.getLogger("huawei_lte_api").setLevel(logging.WARNING)

import requests  # noqa: E402
from huawei_lte_api.Client import Client  # noqa: E402
from huawei_lte_api.Connection import Connection  # noqa: E402
from huawei_lte_api.enums.sms import BoxTypeEnum, SortTypeEnum, TextModeEnum  # noqa: E402
from huawei_lte_api.exceptions import (  # noqa: E402
    LoginErrorInvalidCredentialsException,
    LoginErrorUsernamePasswordModifyException,
    LoginErrorUsernamePasswordOverrunException,
    ResponseErrorLoginCsrfException,
    ResponseErrorLoginRequiredException,
    ResponseErrorWrongSessionToken,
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
    StkRunResult,
    StkStep,
    TrafficStat,
    UssdPollResult,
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
# Minimum gap between session-recovering relogins (see _call): a wedged
# session must not turn into a login storm when calls retry every cycle.
_RELOGIN_MIN_INTERVAL = 30.0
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

# STK proactive-command names (firmware stk.js g_stk_cmd_type) and the
# safety-blocked set: these are never auto-answered (docs/02 § SIM Toolkit).
_STK_CMD_NAMES = {
    0: "SetupMenu", 1: "DisplayText", 2: "GetInkey", 3: "GetInput",
    4: "SetupCall", 5: "PlayTone", 6: "SelItem", 7: "Refresh",
    8: "SendSs", 9: "SendSms", 10: "SendUssd", 11: "LaunchBrowser",
    12: "IdleModeText", 99: "EndSession",
}
_STK_BLOCKED = frozenset({4, 5, 7, 8, 9, 10, 11})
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


# Firmware numeric radio-access-technology codes, verified live on B310
# hardware (both code spaces observed while camped on LTE):
#   net/current_plmn `Rat`                    7  -> LTE
#   monitoring/status `CurrentNetworkType`    19 -> LTE
# Unknown codes pass through raw — never guess a mapping.
_RAT_PLMN_NAMES = {"7": "LTE"}
_NETWORK_TYPE_NAMES = {"19": "LTE"}


def _rat_name(value: Any, names: dict[str, str]) -> str:
    if value is None:
        return ""
    text = str(value).strip()
    return names.get(text, text)


def _numeric_text(value: Any) -> str | None:
    # Firmware sends unit suffixes ("-82dBm", live-verified Phase 1) and,
    # at the edges of its reporting range, comparator-saturated values
    # (">=-51dBm" RSSI ceiling, live 2026-12-20). The numeric part is the
    # saturation bound; raw captures preserve the exact string.
    if value is None:
        return None
    return str(value).strip().lstrip("><=").strip() or None


def _as_int(value: Any) -> int | None:
    text = _numeric_text(value)
    match = _NUMBER_RE.match(text) if text is not None else None
    return int(float(match.group(1))) if match else None


def _as_float(value: Any) -> float | None:
    text = _numeric_text(value)
    match = _NUMBER_RE.match(text) if text is not None else None
    return float(match.group(1)) if match else None


def _lower_dict(d: dict[str, Any]) -> dict[str, Any]:
    # Firmware/library shapes vary (None for empty elements, bare "OK", lists):
    # a non-dict section reads as empty instead of wedging the whole poll.
    if not isinstance(d, dict):
        return {}
    return {str(k).lower(): v for k, v in d.items()}


def _parse_tz_offset(value: Any) -> int | None:
    """SNTP timezone field -> offset seconds east of UTC (None if unparseable)."""
    if value is None:
        return None
    s = str(value).strip()
    if re.fullmatch(r"\d{1,3}", s) and int(s) > 14:
        return None  # firmware timezone index code (e.g. "40"), not an offset
    m = re.search(r"(?:UTC|GMT)\s*([+-]?\d{1,2})(?::?(\d{2}))?", s, re.IGNORECASE)
    if m is None:
        m = re.fullmatch(r"([+-]?\d{1,2})(?::?(\d{2}))?", s)
    if m is not None:
        hours = int(m.group(1))
        sign = -1 if hours < 0 else 1
        return sign * (abs(hours) * 3600 + int(m.group(2) or 0) * 60)
    try:  # IANA name, e.g. Asia/Jakarta (needs tzdata; best-effort)
        from zoneinfo import ZoneInfo

        return int(datetime.now(ZoneInfo(s)).utcoffset().total_seconds())  # type: ignore[union-attr]
    except Exception:
        return None


def _parse_modem_epoch(value: Any, tz_seconds: int | None) -> int | None:
    """SNTP time field -> true epoch: bare epoch, or wall time minus tz offset."""
    if value is None:
        return None
    s = str(value).strip()
    if re.fullmatch(r"\d{12,14}", s):  # compact wall time YYYYMMDDHHMM[SS]
        for fmt in ("%Y%m%d%H%M%S", "%Y%m%d%H%M"):
            try:
                dt = datetime.strptime(s, fmt)
            except ValueError:
                continue
            naive = calendar.timegm(dt.timetuple())
            return naive - tz_seconds if tz_seconds is not None else naive
    if re.fullmatch(r"\d{9,}", s):
        v = int(s)
        return v // 1000 if v > 10**12 else v
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y/%m/%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
        try:
            dt = datetime.strptime(s[:19], fmt)
        except ValueError:
            continue
        naive = calendar.timegm(dt.timetuple())
        return naive - tz_seconds if tz_seconds is not None else naive
    return None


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
        supports_send=True,
        supports_mark_read=False,
        supports_delete=True,
        supports_ussd=True,
        supports_stk=True,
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
        self._last_relogin_at = 0.0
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
        self._last_relogin_at = time.monotonic()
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
        except AttributeError as exc:
            # A library-internal AttributeError on the POST/session paths
            # usually means the token/session handling wedged (2026-12-24
            # incident: every cycle failed for ~3 days because no recovery
            # path engaged; only a process restart forced a fresh login).
            # Fresh login is the in-process equivalent — rate-limited so a
            # deterministic shape bug retries at most once per interval
            # instead of login-storming the modem every cycle.
            if time.monotonic() - self._last_relogin_at < _RELOGIN_MIN_INTERVAL:
                raise SessionExpiredError(type(exc).__name__) from exc
            self._relogin()
            self._captures.clear()
            try:
                result = fn()
            except (AttributeError, *_EXPIRED_ERRORS) as exc2:
                raise SessionExpiredError(type(exc2).__name__) from exc2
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
        pci = _pick(sig, ("pci",)) or _pick(sta, ("pci",))
        signal_bars = _as_int(_pick(sig, ("signalbar", "signalbars", "bars")))
        if signal_bars is None:  # B310-class: bars live in monitoring/status
            signal_bars = _as_int(_pick(sta, ("signalicon", "maxsignal")))
        return SignalInfo(
            rsrp_dbm=_as_int(_pick(sig, ("rsrp",))),
            rsrq_db=_as_float(_pick(sig, ("rsrq",))),
            sinr_db=_as_float(_pick(sig, ("sinr",))),
            rssi_dbm=_as_int(_pick(sig, ("rssi",))),
            signal_bars=signal_bars,
            network_type=_rat_name(network_type, _NETWORK_TYPE_NAMES) or None,
            band=str(band) if band is not None else None,
            cell_id=str(cell_id) if cell_id is not None else None,
            pci=str(pci) if pci is not None else None,
            plmn=str(plmn) if plmn is not None else None,
            operator=str(operator) if operator is not None else None,
            raw_capture=self._last_capture(caps, "device/signal"),
            status_capture=self._last_capture(status_caps, "monitoring/status"),
        )

    def get_device_state(self) -> dict[str, Any]:
        def _section(fn: Any) -> dict[str, Any]:
            try:
                data, _caps = self._call(fn)
            except Exception:
                # Best-effort snapshot: any section failure (modem error or a
                # library/shape surprise) skips only this section. The poller
                # logs section failures on transition (see cycle_once).
                return {}
            return _lower_dict(data or {})

        def _str(d: dict[str, Any], key: str) -> str | None:
            v = _pick(d, (key,))
            return None if v is None else str(v)

        def _count_of(v: Any) -> int | None:
            if v is None:
                return None
            if isinstance(v, list):
                return len(v)
            if isinstance(v, dict):
                return 1
            s = str(v).strip()
            if not s:
                return 0
            return int(s) if s.isdigit() else s.count(",") + 1

        pin = _section(lambda: self._client.pin.status())
        lock = _section(lambda: self._client.pin.simlock())
        notes = _section(lambda: self._client.monitoring.check_notifications())
        plmn = _section(lambda: self._client.net.current_plmn())
        netmode = _section(lambda: self._client.net.net_mode())
        antenna = _section(lambda: self._client.device.antenna_status())
        smscfg = _section(lambda: self._client.sms.config())
        ident = _section(lambda: self._client.device.information())
        conn = _section(lambda: self._client.dial_up.connection())
        dsw = _section(lambda: self._client.dial_up.mobile_dataswitch())
        csps = _section(lambda: self._client.net.csps_state())
        upd = _section(lambda: self._client.online_update.status())
        sendst = _section(lambda: self._client.sms.send_status())
        wifibasic = _section(lambda: self._client.wlan.basic_settings())
        monthlim = _section(lambda: self._client.monitoring.start_date())
        wifi_clients: int | None = None
        try:
            hosts_data, _caps = self._call(lambda: self._client.wlan.host_list())
            hosts_val: Any = hosts_data
            if isinstance(hosts_data, dict):
                hosts_val = _pick(_lower_dict(hosts_data), ("hosts",))
            if isinstance(hosts_val, list):
                wifi_clients = len(hosts_val)
            elif isinstance(hosts_val, dict):
                inner = next((v for v in hosts_val.values() if isinstance(v, list)), None)
                wifi_clients = len(inner) if inner is not None else 1
            elif hosts_val is not None:
                wifi_clients = _as_int(hosts_val)
        except Exception:
            wifi_clients = None
        state: dict[str, Any] = {
            "sim_state": _str(pin, "simstate"),
            "pin_opt_state": _str(pin, "pinoptstate"),
            "sim_pin_times": _as_int(_pick(pin, ("simpintimes",))),
            "sim_puk_times": _as_int(_pick(pin, ("simpuktimes",))),
            "simlock_enable": _as_int(_pick(lock, ("simlockenable",))),
            "simlock_remain_times": _as_int(_pick(lock, ("simlockremaintimes",))),
            "sms_storage_full": _as_int(_pick(notes, ("smsstoragefull",))),
            "unread_message": _as_int(_pick(notes, ("unreadmessage",))),
            "online_update_status": _as_int(_pick(notes, ("onlineupdatestatus",))),
            "carrier_full": _str(plmn, "fullname"),
            "carrier_short": _str(plmn, "shortname"),
            "plmn_numeric": _str(plmn, "numeric"),
            "rat": _rat_name(_str(plmn, "rat"), _RAT_PLMN_NAMES),
            "reg_state": _str(plmn, "state"),
            "lte_band": _str(netmode, "lteband"),
            "network_band": _str(netmode, "networkband"),
            "network_mode": _str(netmode, "networkmode"),
            "antenna1_status": _str(antenna, "antenna1_status"),
            "antenna2_status": _str(antenna, "antenna2_status"),
            "smsc": _str(smscfg, "sca"),
            "sms_save_mode": _str(smscfg, "savemode"),
            "sms_send_type": _str(smscfg, "sendtype"),
            "sms_validity": _str(smscfg, "validity"),
            "serial_number": _str(ident, "serialnumber"),
            "hardware_version": _str(ident, "hardwareversion"),
            "wan_ip": _str(ident, "wanipaddress"),
            "wan_ipv6": _str(ident, "wanipv6address"),
            "imei": _str(ident, "imei"),
            "imsi": _str(ident, "imsi"),
            "iccid": _str(ident, "iccid"),
            # Firmware reports empty / the literal "Unknown" when the SIM
            # has no number provisioned; display "unknown" (stock UI shows
            # the same state) instead of inventing or hiding the field.
            "msisdn": next(
                (
                    v
                    for v in [_str(ident, "msisdn")]
                    if v and v.lower() not in ("unknown", "none", "-")
                ),
                "unknown",
            ),
            "dataswitch_enabled": _as_int(_pick(dsw, ("dataswitch",))),
            "dial_connect_mode": _str(conn, "connectmode"),
            "dial_auto_switch": _str(conn, "auto_dial_switch"),
            "pdp_always_on": _str(conn, "pdp_always_on"),
            "cs_state": _str(csps, "csstate"),
            "ps_state": _str(csps, "psstate"),
            "update_status": _str(upd, "currentcomponentstatus"),
            "update_progress": _as_int(_pick(upd, ("downloadprogress",))),
            "update_autodownload": _str(upd, "autodownload"),
            "send_index": _as_int(_pick(sendst, ("curindex",))),
            "send_total": _as_int(_pick(sendst, ("totalcount",))),
            "send_succeeded": _count_of(sendst.get("sucphone")),
            "send_failed": _count_of(sendst.get("failphone")),
            "wifi_enabled": _as_int(_pick(wifibasic, ("wifienable",))),
            "wifi_hidden": _as_int(_pick(wifibasic, ("wifihide",))),
            "wifi_channel": _str(wifibasic, "wifichannel"),
            "wifi_mode": _str(wifibasic, "wifimode"),
            "wifi_ssid": _str(wifibasic, "ssid") or _str(wifibasic, "wifissid"),
            "wifi_clients": wifi_clients,
            "month_start_day": _str(monthlim, "startday"),
            "month_data_limit": _str(monthlim, "datalimit"),
            "month_turnoff_switch": _str(monthlim, "turnoffdataswitch"),
        }
        return {k: v for k, v in state.items() if v is not None}

    def get_modem_clock(self) -> dict[str, Any]:
        try:
            data, _caps = self._call(lambda: self._client.s_ntp.get_settings())
        except Exception:
            return {"epoch": None, "tz_offset_seconds": None}
        lowered = _lower_dict(data or {})
        tz_seconds = _parse_tz_offset(_pick(lowered, ("timezone",)))
        return {
            "epoch": _parse_modem_epoch(_pick(lowered, ("time",)), tz_seconds),
            "tz_offset_seconds": tz_seconds,
        }

    def get_phonebook(self) -> list[dict[str, Any]]:
        by_number: dict[str, str] = {}
        for save_type in (0, 1):  # SIM storage, then modem-local storage
            page = 1
            while page <= 100:  # safety bound; Count stops us normally
                data, _caps = self._call(
                    lambda page=page, save_type=save_type: self._client.pb.get_pb_list(
                        page=page, read_count=50, save_type=save_type
                    )
                )
                lowered = _lower_dict(data or {})
                raw_items = lowered.get("phonebooks")
                if isinstance(raw_items, dict):
                    inner = {str(k).lower(): v for k, v in raw_items.items()}
                    raw_items = inner.get("phonebook") or []
                if isinstance(raw_items, list):
                    items = raw_items
                elif raw_items:
                    items = [raw_items]
                else:
                    items = []
                seen_this_page = 0
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    low = _lower_dict(item)
                    fields: dict[str, Any] = {}
                    raw_fields = low.get("field") or []
                    if isinstance(raw_fields, dict):
                        raw_fields = [raw_fields]
                    for f in raw_fields:
                        if isinstance(f, dict):
                            flow = _lower_dict(f)
                            fname = flow.get("name")
                            if fname:
                                fields[str(fname).lower()] = flow.get("value")
                    number = (
                        fields.get("mobilephone") or fields.get("homephone")
                        or fields.get("workphone")
                        or _pick(low, ("number", "phone", "phonenumber", "num", "mobilephone"))
                    )
                    name = fields.get("formattedname") or _pick(
                        low, ("name", "nickname", "displayname")
                    )
                    if number:
                        key = str(number)
                        if key not in by_number or (name and not by_number[key]):
                            by_number[key] = str(name or "")
                        seen_this_page += 1
                count = _as_int(_pick(lowered, ("count",)))
                if not items or seen_this_page == 0 or (
                    count is not None and page * 50 >= count
                ):
                    break
                page += 1
        return [{"number": n, "name": nm} for n, nm in by_number.items()]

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
        live = _lower_dict(totals)
        session_up = _as_int(_pick(live, ("currentupload",)))
        session_down = _as_int(_pick(live, ("currentdownload",)))
        rate_up = _as_int(_pick(live, ("currentuploadrate",)))
        rate_down = _as_int(_pick(live, ("currentdownloadrate",)))
        session_connect = _as_int(_pick(live, ("currentconnecttime",)))
        total_connect = _as_int(_pick(live, ("totalconnecttime",)))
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
            session_up_bytes=session_up,
            session_down_bytes=session_down,
            rate_up_bps=rate_up,
            rate_down_bps=rate_down,
            session_connect_seconds=session_connect,
            total_connect_seconds=total_connect,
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
        # Shape-guard: empty boxes arrive as Messages=None (xmltodict) and a
        # wedged session can yield bare non-dict results; both read as empty.
        messages_node = result.get("Messages") if isinstance(result, dict) else None
        if not isinstance(messages_node, dict):
            messages_node = {}
        raw_messages = messages_node.get("Message", [])
        if raw_messages is None:
            raw_messages = []
        if isinstance(raw_messages, dict):
            raw_messages = [raw_messages]
        capture = self._last_capture(caps, "sms/sms-list")
        slices = self._slice_messages(capture.response_body) if capture else []
        aligned = len(slices) == len(raw_messages)
        messages: list[Message] = []
        for idx, raw in enumerate(raw_messages):
            if not isinstance(raw, dict):
                continue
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

    # -- Phase 3: send / delete ------------------------------------------------
    def send_sms(self, phone_numbers: list[str], message: str) -> list[RawCapture]:
        mode = TextModeEnum.SEVEN_BIT if message.isascii() else TextModeEnum.UCS2
        _result, caps = self._call(
            lambda: self._client.sms.send_sms(
                list(phone_numbers), message, text_mode=mode
            )
        )
        return caps

    def delete_message(self, modem_index: str) -> list[RawCapture]:
        try:
            index: int | str = int(modem_index)
        except (TypeError, ValueError):
            index = modem_index
        _result, caps = self._call(
            lambda: self._client.sms.delete_sms(index)  # type: ignore[arg-type]
        )
        return caps

    # -- Phase 3: USSD ------------------------------------------------------------
    def ussd_send(self, code: str) -> list[RawCapture]:
        # Payload shape mirrors firmware ussd.js sendCommonByUssd
        # ({content, codeType, timeout}); codeType 0 = string code.
        payload = OrderedDict(
            [("content", code), ("codeType", 0), ("timeout", "")]
        )
        _result, caps = self._call(
            lambda: self._connection.post_get("ussd/send", payload)
        )
        return caps

    def ussd_reply(self, text: str) -> list[RawCapture]:
        return self.ussd_send(text)

    def ussd_poll(self) -> UssdPollResult:
        status, status_caps = self._call(lambda: self._client.ussd.status())
        got, get_caps = self._call(lambda: self._client.ussd.get())
        content = got.get("content") or ""
        if not isinstance(content, str):
            content = str(content)
        # Firmware: result 1 = dialog active, 0 = no dialog (ussd.js).
        return UssdPollResult(
            has_dialog=str(status.get("result", "")).strip() == "1",
            content=content.strip(),
            captures=[*status_caps, *get_caps],
        )

    def ussd_release(self) -> list[RawCapture]:
        _result, caps = self._call(lambda: self._connection.get("ussd/release"))
        return caps

    # -- Phase 3: scripted SIM Toolkit ---------------------------------------------
    @staticmethod
    def _stk_payload(cmd_type, cmd_index, result, data_type, data,
                     menu_level, page_index, page_size, is_jump_page):
        return OrderedDict(
            [
                ("CmdType", cmd_type),
                ("CmdIndex", cmd_index),
                ("Result", result),
                ("DataType", data_type),
                ("Data", data),
                ("MenuLevel", menu_level),
                ("PageIndex", page_index),
                ("ReadCount", page_size),
                ("IsJumpPage", is_jump_page),
            ]
        )

    def _stk_post(self, endpoint: str, payload: Any):
        # STK responses do not replenish the verification-token queue the
        # way SMS/USSD responses do, so a later STK POST can arrive with a
        # stale token (125003). Refresh tokens before each STK post — a
        # reload fetches fresh CSRF tokens without a re-login, which would
        # drop the modem-side STK session — and retry once after a refresh
        # if the token still raced us. STK posts also get the firmware's
        # 30s timeout (stk.js g_STK_TIMEOUT) instead of the adapter's 10s.
        old_timeout = getattr(self._connection, "timeout", None)
        if old_timeout is not None:
            self._connection.timeout = 30.0
        try:
            reload_fn = getattr(self._connection, "reload", None)
            if callable(reload_fn):
                reload_fn()
            try:
                result, caps = self._call(
                    lambda: self._connection.post_get(endpoint, payload)
                )
            except ResponseErrorWrongSessionToken:
                if callable(reload_fn):
                    reload_fn()
                result, caps = self._call(
                    lambda: self._connection.post_get(endpoint, payload)
                )
            return result, self._last_capture(caps, endpoint)
        finally:
            if old_timeout is not None:
                self._connection.timeout = old_timeout

    @staticmethod
    def _stk_parse(resp: dict[str, Any]):
        cmd_type = _as_int(resp.get("CmdType"))
        cmd_index = _as_int(resp.get("CmdIndex"))
        data = resp.get("STKData")
        items: list[str] = []
        item_values: list[Any] = []
        text = ""
        if isinstance(data, dict):
            field = data.get("Field")
            entries: list[Any] = []
            if isinstance(field, list):
                entries = field
            elif isinstance(field, dict):
                entries = [field]
            names: list[str] = []
            values: list[Any] = []
            for entry in entries:
                if isinstance(entry, dict):
                    names.append(str(entry.get("Name", "")))
                    values.append(entry.get("Value"))
                elif entry is not None:
                    names.append(str(entry))
                    values.append(None)
            if names:
                text = names[0]  # Field[0] is the menu title (stk.js)
                items = names[1:]
                item_values = values[1:]
            for key in ("TextInfo", "Text", "Data", "Name", "Title"):
                value = data.get(key)
                if isinstance(value, dict):
                    value = value.get("#text")
                if isinstance(value, str) and value:
                    text = value
                    break
        elif isinstance(data, str):
            text = data
        if not text:
            for key in ("Text", "Data"):
                value = resp.get(key)
                if isinstance(value, str) and value:
                    text = value
                    break
        return cmd_type, cmd_index, text, items, item_values

    @staticmethod
    def _stk_resolve_select(value: Any, items: list[str]) -> int | None:
        if isinstance(value, bool):
            return None
        if isinstance(value, int):
            return value if 1 <= value <= len(items) else None
        text = str(value).strip()
        for idx, item in enumerate(items, start=1):
            if item == text:
                return idx
        folded = text.casefold()
        for idx, item in enumerate(items, start=1):
            if item.casefold() == folded:
                return idx
        return None

    def run_stk(self, script: list[dict[str, Any]]) -> StkRunResult:
        """Scripted STK traversal (docs/02): select/input/display-ack only.

        Any other proactive command aborts as `blocked_cmdtype` with the
        transcript preserved; a blocked command is never answered.
        """
        for i, step in enumerate(script):
            if not isinstance(step, dict) or step.get("action") not in (
                "select", "input", "back", "ok", "cancel",
            ):
                return StkRunResult("error", [], f"invalid script step {i}")
            if step["action"] in ("select", "input") and "value" not in step:
                return StkRunResult("error", [], f"script step {i} missing value")
        steps: list[StkStep] = []
        try:
            cfg, _cap = self.stk_config()
            cfg_inner = cfg.get("config", cfg) if isinstance(cfg, dict) else {}
            if not isinstance(cfg_inner, dict):
                cfg_inner = {}
            if str(cfg_inner.get("enable", "")).strip() not in ("1", "true", "True"):
                return StkRunResult("error", steps, "STK not enabled on unit")
            page_size = _as_int(cfg_inner.get("page_size")) or 9
        except Exception as exc:
            detail = f"{type(exc).__name__}:{getattr(exc, 'code', '')}".rstrip(":")
            return StkRunResult("error", steps, detail)

        depth = 255  # stk.js init: 255 = "no current menu"
        backed = False
        pending_iter = iter(script)
        pending = next(pending_iter, None)
        seq = 0
        try:
            resp, cap = self._stk_post(
                "stk/stk-get-main",
                self._stk_payload(0, 0, 15, 0, 0, 255, 1, page_size, 0),
            )
            for _ in range(60):
                cmd_type, cmd_index, text, items, item_values = self._stk_parse(resp)
                name = (
                    _STK_CMD_NAMES.get(cmd_type, "Unknown")
                    if cmd_type is not None
                    else "Unknown"
                )
                step_rec = StkStep(
                    seq=seq, cmd_type=cmd_type, cmd_type_name=name,
                    cmd_index=cmd_index, text=text, items=items, raw_capture=cap,
                )
                steps.append(step_rec)
                seq += 1
                if cmd_type is None:
                    return StkRunResult("error", steps, "unparseable STK response")
                if cmd_type == 99:  # EndSession
                    return StkRunResult("success", steps)
                if cmd_type in (0, 6):  # SetupMenu / SelItem
                    if depth == 255:
                        depth = 0
                    elif backed:
                        backed = False
                    else:
                        depth += 1
                    if pending is None:
                        end_payload = self._stk_payload(
                            cmd_type, cmd_index or 0, 0, 15, 0, depth, 1,
                            page_size, 0 if depth == 255 else 1,
                        )
                        step_rec.response_sent = dict(end_payload)
                        endpoint = (
                            "stk/stk-get-main" if depth == 255 else "stk/stk-get-sub"
                        )
                        try:
                            self._stk_post(endpoint, end_payload)
                        except Exception:
                            pass  # session may already be closed
                        return StkRunResult("success", steps)
                    action = pending.get("action")
                    if action == "back":
                        if depth == 0:
                            return StkRunResult(
                                "error", steps, "script back at main menu"
                            )
                        back_payload = self._stk_payload(
                            cmd_type, cmd_index or 0, 3, 0, 0, depth, 1,
                            page_size, 0,
                        )
                        step_rec.response_sent = dict(back_payload)
                        endpoint = (
                            "stk/stk-get-main" if depth == 1 else "stk/stk-get-sub"
                        )
                        depth -= 1
                        backed = True
                        pending = next(pending_iter, None)
                        resp, cap = self._stk_post(endpoint, back_payload)
                        continue
                    if action != "select":
                        return StkRunResult(
                            "error", steps,
                            f"script action {action!r} cannot answer a menu",
                        )
                    value = pending.get("value")
                    index = self._stk_resolve_select(value, items)
                    if index is None:
                        return StkRunResult(
                            "error", steps,
                            f"select target not in menu: {value!r}"[:200],
                        )
                    # Firmware sends the item's Field.Value as Data (the
                    # menu link's value attr), not its 1-based position.
                    data_value = (
                        item_values[index - 1]
                        if index - 1 < len(item_values)
                        else index
                    )
                    if data_value is None:
                        data_value = index
                    elif isinstance(data_value, str) and data_value.isdigit():
                        data_value = int(data_value)
                    sel_payload = self._stk_payload(
                        cmd_type, cmd_index or 0, 1, 0, data_value, depth, 1,
                        page_size, 0,
                    )
                    step_rec.response_sent = dict(sel_payload)
                    pending = next(pending_iter, None)
                    resp, cap = self._stk_post("stk/stk-get-sub", sel_payload)
                    continue
                if cmd_type in (1, 12):  # DisplayText / IdleModeText: user OK/Cancel
                    action = (pending or {}).get("action")
                    if action not in ("ok", "cancel"):
                        return StkRunResult(
                            "error", steps,
                            "STK DisplayText awaiting OK/Cancel step",
                        )
                    if action == "ok":  # firmware pop_OK terminal response
                        # pop_OK's generic branch: DataType=Number(0), Data=0
                        ack = self._stk_payload(
                            cmd_type, cmd_index or 0, 1, 0, 0, depth, 1,
                            page_size, 0,
                        )
                    else:  # cancel: pop_Cancel EndSession response
                        ack = self._stk_payload(
                            cmd_type, cmd_index or 0, 0, 0, 0, depth, 1,
                            page_size, 0,
                        )
                    step_rec.response_sent = dict(ack)
                    pending = next(pending_iter, None)
                    endpoint = (
                        "stk/stk-get-main" if depth == 255 else "stk/stk-get-sub"
                    )
                    resp, cap = self._stk_post(endpoint, ack)
                    continue
                if cmd_type in (2, 3):  # GetInkey / GetInput
                    if pending is None or pending.get("action") != "input":
                        return StkRunResult(
                            "error", steps,
                            "STK expects input but script has no input step",
                        )
                    inp = self._stk_payload(
                        cmd_type, cmd_index or 0, 1, 1,
                        str(pending.get("value", "")), depth, 1, page_size,
                        0 if depth == 255 else 1,
                    )
                    step_rec.response_sent = dict(inp)
                    pending = next(pending_iter, None)
                    endpoint = (
                        "stk/stk-get-main" if depth == 255 else "stk/stk-get-sub"
                    )
                    resp, cap = self._stk_post(endpoint, inp)
                    continue
                # Blocked (SetupCall/PlayTone/Refresh/SendSs/SendSms/SendUssd/
                # LaunchBrowser) or unknown: never answer it.
                return StkRunResult(
                    "blocked_cmdtype", steps,
                    f"blocked CmdType {cmd_type} ({name})",
                )
            return StkRunResult("timeout", steps, "STK iteration limit reached")
        except Exception as exc:
            detail = f"{type(exc).__name__}:{getattr(exc, 'code', '')}".rstrip(":")
            return StkRunResult("error", steps, detail)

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

    # -- stateful STK session (one-step-at-a-time, mirroring stk.js) ----------
    # State is a plain JSON-serializable dict owned by the poller; every
    # method performs exactly one modem exchange and folds the proactive
    # response into the state (kind: menu/display/input/ended/blocked).

    def _stk_session_apply(self, state: dict[str, Any], resp: dict[str, Any]) -> None:
        cmd_type, cmd_index, text, items, item_values = self._stk_parse(resp)
        name = (
            _STK_CMD_NAMES.get(cmd_type, "Unknown")
            if cmd_type is not None
            else "Unknown"
        )
        state["transcript"].append(
            {
                "seq": len(state["transcript"]) + 1,
                "cmd_type": cmd_type,
                "cmd_type_name": name,
                "cmd_index": cmd_index,
                "text": text or "",
                "items": list(items),
            }
        )
        state["pending_cmd_type"] = cmd_type
        state["pending_cmd_index"] = cmd_index or 0
        if cmd_type in (0, 6):  # SetupMenu / SelItem
            state["kind"] = "menu"
            state["title"] = text or ""
            state["prompt_text"] = ""
            state["items"] = [
                {
                    "name": item_name,
                    "value": (
                        item_values[i]
                        if i < len(item_values) and item_values[i] is not None
                        else i + 1
                    ),
                }
                for i, item_name in enumerate(items)
            ]
        elif cmd_type in (1, 12):  # DisplayText / IdleModeText
            state["kind"] = "display"
            state["prompt_text"] = text or ""
        elif cmd_type in (2, 3):  # GetInkey / GetInput
            state["kind"] = "input"
            state["prompt_text"] = text or ""
            data = resp.get("STKData") if isinstance(resp, dict) else None
            if isinstance(data, dict):
                state["rsp_format"] = data.get("RspFormat")
                state["pack_mode"] = data.get("PackMode")
        elif cmd_type == 99:  # EndSession
            state["kind"] = "ended"
            state["prompt_text"] = text or ""
        else:  # blocked proactive commands are never answered
            state["kind"] = "blocked"
            state["prompt_text"] = text or ""

    def _stk_session_page_size(self) -> int:
        cfg, _cap = self.stk_config()
        cfg_inner = cfg.get("config", cfg) if isinstance(cfg, dict) else {}
        if not isinstance(cfg_inner, dict):
            cfg_inner = {}
        if str(cfg_inner.get("enable", "")).strip() not in ("1", "true", "True"):
            raise ModemError("STK not enabled on unit")
        return _as_int(cfg_inner.get("page_size")) or 9

    def stk_session_start(self) -> tuple[dict[str, Any], list[RawCapture]]:
        page_size = self._stk_session_page_size()
        state: dict[str, Any] = {
            "depth": 0,
            "page_index": 1,
            "page_size": page_size,
            "kind": "starting",
            "title": "",
            "items": [],
            "pending_cmd_type": 0,
            "pending_cmd_index": 0,
            "prompt_text": "",
            "rsp_format": None,
            "pack_mode": None,
            "back_stack": [],
            "transcript": [],
            "path": [{"action": "start"}],
        }
        resp, cap = self._stk_post(
            "stk/stk-get-main",
            self._stk_payload(0, 0, 15, 0, 0, 255, 1, page_size, 0),
        )
        self._stk_session_apply(state, resp)
        return state, [c for c in (cap,) if c is not None]

    def stk_session_select(
        self, state: dict[str, Any], index: int
    ) -> tuple[dict[str, Any], list[RawCapture]]:
        items = state.get("items") or []
        if state.get("kind") != "menu" or not (1 <= int(index) <= len(items)):
            raise ModemError(f"invalid STK select index {index!r}")
        item = items[int(index) - 1]
        value: Any = item.get("value")
        if isinstance(value, str) and value.isdigit():
            value = int(value)
        if value is None:
            value = int(index)
        state["back_stack"].append(
            {
                "depth": state.get("depth", 0),
                "page_index": state.get("page_index", 1),
                "title": state.get("title", ""),
                "items": list(items),
                "cmd_type": state.get("pending_cmd_type"),
                "cmd_index": state.get("pending_cmd_index", 0),
            }
        )
        depth = int(state.get("depth", 0))
        state["path"].append({"action": "select", "value": item.get("name")})
        resp, cap = self._stk_post(
            "stk/stk-get-sub",
            self._stk_payload(
                state.get("pending_cmd_type") or 0,
                state.get("pending_cmd_index") or 0,
                1, 0, value,
                depth, 1, int(state.get("page_size") or 9), 0,
            ),
        )
        state["depth"] = depth + 1
        self._stk_session_apply(state, resp)
        return state, [c for c in (cap,) if c is not None]

    def stk_session_input(
        self, state: dict[str, Any], text: str
    ) -> tuple[dict[str, Any], list[RawCapture]]:
        if state.get("kind") != "input":
            raise ModemError("STK session is not awaiting input")
        data: Any = text
        fmt = state.get("rsp_format")
        if fmt is not None:  # firmware prefixes RspFormat+PackMode (pop_OK)
            data = f"{fmt}{state.get('pack_mode') or ''}{text}"
        depth = int(state.get("depth", 0))
        state["path"].append({"action": "input", "value": text})
        resp, cap = self._stk_post(
            "stk/stk-get-main" if depth == 255 else "stk/stk-get-sub",
            self._stk_payload(
                state.get("pending_cmd_type") or 0,
                state.get("pending_cmd_index") or 0,
                1, 1, data,
                depth, 1, int(state.get("page_size") or 9), 0,
            ),
        )
        self._stk_session_apply(state, resp)
        return state, [c for c in (cap,) if c is not None]

    def _stk_session_dialog(
        self, state: dict[str, Any], action: str
    ) -> tuple[dict[str, Any], list[RawCapture]]:
        if state.get("kind") != "display":
            raise ModemError("STK session is not showing a display prompt")
        depth = int(state.get("depth", 0))
        if action == "ok":  # pop_OK generic branch: Result=OK, DataType=Number
            payload = self._stk_payload(
                state.get("pending_cmd_type") or 0,
                state.get("pending_cmd_index") or 0,
                1, 0, 0,
                depth, 1, int(state.get("page_size") or 9), 0,
            )
        else:  # cancel: pop_Cancel EndSession response
            payload = self._stk_payload(
                state.get("pending_cmd_type") or 0,
                state.get("pending_cmd_index") or 0,
                0, 0, 0,
                depth, 1, int(state.get("page_size") or 9), 0,
            )
        state["path"].append({"action": action})
        resp, cap = self._stk_post(
            "stk/stk-get-main" if depth == 255 else "stk/stk-get-sub", payload
        )
        self._stk_session_apply(state, resp)
        return state, [c for c in (cap,) if c is not None]

    def stk_session_ok(
        self, state: dict[str, Any]
    ) -> tuple[dict[str, Any], list[RawCapture]]:
        return self._stk_session_dialog(state, "ok")

    def stk_session_cancel(
        self, state: dict[str, Any]
    ) -> tuple[dict[str, Any], list[RawCapture]]:
        return self._stk_session_dialog(state, "cancel")

    def stk_session_back(
        self, state: dict[str, Any]
    ) -> tuple[dict[str, Any], list[RawCapture]]:
        if not state.get("back_stack"):
            raise ModemError("STK session has no previous menu")
        depth = int(state.get("depth", 0))
        state["back_stack"].pop()
        state["path"].append({"action": "back"})
        endpoint = "stk/stk-get-main" if depth == 1 else "stk/stk-get-sub"
        resp, cap = self._stk_post(
            endpoint,
            self._stk_payload(
                state.get("pending_cmd_type") or 0,
                state.get("pending_cmd_index") or 0,
                3, 0, 0,
                depth, 1, int(state.get("page_size") or 9), 0,
            ),
        )
        state["depth"] = max(0, depth - 1)
        self._stk_session_apply(state, resp)
        return state, [c for c in (cap,) if c is not None]

    def stk_session_end(
        self, state: dict[str, Any]
    ) -> tuple[dict[str, Any], list[RawCapture]]:
        caps: list[RawCapture] = []
        if state.get("kind") in ("menu", "display", "input"):
            depth = int(state.get("depth", 0))
            try:
                _resp, cap = self._stk_post(
                    "stk/stk-get-main" if depth == 255 else "stk/stk-get-sub",
                    self._stk_payload(
                        state.get("pending_cmd_type") or 0,
                        state.get("pending_cmd_index") or 0,
                        0, 15, 0,
                        depth, 1, int(state.get("page_size") or 9),
                        0 if depth == 255 else 1,
                    ),
                )
                if cap is not None:
                    caps.append(cap)
            except Exception:
                pass  # best effort: the modem session times out on its own
        state["kind"] = "ended"
        return state, caps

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
