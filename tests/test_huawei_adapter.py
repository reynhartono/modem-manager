"""HuaweiAdapter unit tests: stubbed client, no network (Phase 1)."""

from __future__ import annotations

import logging
from types import SimpleNamespace
from typing import Any

import pytest
from huawei_lte_api.exceptions import (
    LoginErrorUsernamePasswordWrongException,
    ResponseErrorLoginRequiredException,
)

from modem_manager.adapters.base import (
    ModemAuthError,
    ModemError,
    RawCapture,
    SessionExpiredError,
)
from modem_manager.adapters.huawei import HuaweiAdapter

SAMPLE_BODY = (
    "<response><Count>2</Count><Messages>"
    "<Message><Index>40001</Index><Smstat>0</Smstat><Phone>+15550001001</Phone>"
    "<Content>hello</Content><Date>26/01/03,10:30:00+08</Date>"
    "<Sca>+15550009999</Sca><SaveType>1</SaveType><Priority>0</Priority>"
    "<SmsType>1</SmsType><FutureField>x</FutureField></Message>"
    "<Message><Index>40002</Index><Smstat>1</Smstat><Phone>+15550001002</Phone>"
    "<Content>world</Content><Date>26/01/03,11:00:00+08</Date>"
    "<Sca>+15550009999</Sca><SaveType>0</SaveType><Priority>0</Priority>"
    "<SmsType>2</SmsType></Message>"
    "</Messages></response>"
)

SAMPLE_DICTS = {
    "Messages": {
        "Message": [
            {"Index": "40001", "Smstat": "0", "Phone": "+15550001001",
             "Content": "hello", "Date": "26/01/03,10:30:00+08",
             "Sca": "+15550009999", "SaveType": "1", "Priority": "0",
             "SmsType": "1", "FutureField": "x"},
            {"Index": "40002", "Smstat": "1", "Phone": "+15550001002",
             "Content": "world", "Date": "26/01/03,11:00:00+08",
             "Sca": "+15550009999", "SaveType": "0", "Priority": "0",
             "SmsType": "2"},
        ]
    }
}


class StubUserSession:
    def __init__(self) -> None:
        self.login_calls: list[tuple] = []

    def login(self, username=None, password=None, force_new_login=False):
        self.login_calls.append((username, password, force_new_login))


class StubDevice:
    def __init__(self) -> None:
        self.raise_exc: Exception | None = None

    def information(self):
        return {"SerialNumber": "SN123456", "HardwareVersion": "HW1", "IMEI": "123456789012345", "IMSI": "510100123456789", "ICCID": "8986001234567890123", "WanIPAddress": "10.0.0.2", "WanIPv6Address": "2001:db8::1", "Msisdn": "+62000"}

    def antenna_status(self):
        return {"antenna1_status": "1", "antenna2_status": "0"}

    def basic_information(self):
        if self.raise_exc is not None:
            raise self.raise_exc
        return {"DeviceName": "B310s-22", "SoftwareVersion": "21.0.fake"}

    def signal(self):
        # Firmware-shaped values (live-verified Phase 1): units, cell_id.
        return {"rsrp": "-82dBm", "rsrq": "-7dB", "sinr": "2dB",
                "rssi": "-53dBm", "cell_id": "13580360", "pci": "295", "mode": "7"}


class StubSntp:
    def __init__(self) -> None:
        self.settings = {"Time": "1797630000", "Timezone": "UTC+07:00"}

    def get_settings(self):
        return dict(self.settings)


class StubPb:
    def get_pb_list(self, page=1, key_word="", group_id=0, read_count=50, save_type=0, sort_type=1, ascending=1):
        if save_type == 0:
            return {"Count": "0", "Phonebooks": None}
        return {"Count": "2", "Phonebooks": {"Phonebook": [
            {"Index": "1", "GroupID": "0", "Field": [
                {"Name": "FormattedName", "Value": "Bob"},
                {"Name": "MobilePhone", "Value": "+15550001001"},
                {"Name": "HomePhone", "Value": None},
            ]},
            {"Index": "2", "GroupID": "0", "Field": [
                {"Name": "FormattedName", "Value": "Cid"},
                {"Name": "MobilePhone", "Value": "+15550001002"},
            ]},
        ]}}


class StubDialUp:
    def connection(self):
        return {"ConnectMode": "3", "auto_dial_switch": "1", "pdp_always_on": "1"}

    def mobile_dataswitch(self):
        return {"dataswitch": "1"}


class StubWLan:
    def host_list(self):
        return {"Hosts": [{"MacAddress": "00:11:22:33:44:55"}, {"MacAddress": "00:11:22:33:44:66"}]}

    def basic_settings(self):
        return {"WifiEnable": "1", "WifiHide": "0", "WifiChannel": "6", "WifiMode": "11bgn", "SSID": "TestNet"}


class StubOnlineUpdate:
    def status(self):
        return {"CurrentComponentStatus": "1", "DownloadProgress": "40", "autodownload": "1"}


class StubNet:
    def csps_state(self):
        return {"CSState": "1", "PSState": "1"}

    def current_plmn(self):
        return {"FullName": "Test Carrier", "ShortName": "TestC", "Numeric": "51010", "Rat": "LTE", "State": "1"}

    def net_mode(self):
        return {"LTEBand": "3", "NetworkBand": "0", "NetworkMode": "LTE"}


class StubPin:
    def status(self):
        return {"PinOptState": "0", "SimPinTimes": "3", "SimPukTimes": "10", "SimState": "1"}

    def simlock(self):
        return {"SimLockEnable": "0", "SimLockRemainTimes": "5"}


class StubMonitoring:
    def status(self):
        return {"CurrentNetworkType": "19", "SignalIcon": "5"}

    def traffic_statistics(self):
        return {
            "TotalUpload": "111", "TotalDownload": "222",
            "CurrentUpload": "10", "CurrentDownload": "20",
            "CurrentUploadRate": "3", "CurrentDownloadRate": "4",
            "CurrentConnectTime": "3600", "TotalConnectTime": "7200",
        }

    def start_date(self):
        return {"StartDay": "1", "DataLimit": "102400", "turnoffdataswitch": "0"}

    def check_notifications(self):
        return {"OnlineUpdateStatus": "0", "SmsStorageFull": "1", "UnreadMessage": "2"}

    def month_statistics(self):
        return {"CurrentMonthUpload": "1000", "CurrentMonthDownload": "2000"}


class StubSms:
    def __init__(self) -> None:
        self.sms_count_exc: Exception | None = None
        self.sms_count_calls = 0
        self.on_list = None  # callback simulating the capture hook
        self.list_result: Any = None  # overrides SAMPLE_DICTS when set

    def send_status(self):
        return {"CurIndex": "1", "TotalCount": "2", "SucPhone": "+15550001001", "FailPhone": ""}

    def config(self):
        return {"Sca": "+62000", "SaveMode": "0", "SendType": "1", "UseSReport": "1", "Validity": "167"}

    def sms_count(self):
        self.sms_count_calls += 1
        if self.sms_count_exc is not None and self.sms_count_calls == 1:
            raise self.sms_count_exc
        return {"LocalInbox": "2", "LocalOutbox": "1", "LocalDraft": "0"}

    def get_sms_list(self, page=1, box_type=None, read_count=20,
                     sort_type=None, ascending=False):
        if self.on_list is not None:
            self.on_list()
        if self.list_result is not None:
            return self.list_result
        return SAMPLE_DICTS


class StubClient:
    def __init__(self) -> None:
        self.device = StubDevice()
        self.s_ntp = StubSntp()
        self.pb = StubPb()
        self.net = StubNet()
        self.dial_up = StubDialUp()
        self.wlan = StubWLan()
        self.online_update = StubOnlineUpdate()
        self.pin = StubPin()
        self.monitoring = StubMonitoring()
        self.sms = StubSms()


def make_adapter(client: StubClient | None = None):
    client = client or StubClient()
    conn = SimpleNamespace(user_session=StubUserSession())
    adapter = HuaweiAdapter(
        "modem-1",
        url="http://modem.example",
        username="admin",
        password="secret",
        _client=client,
        _connection=conn,
    )
    return adapter, client, conn


def test_health_mapping() -> None:
    adapter, _client, _conn = make_adapter()
    info = adapter.check_health()
    assert info.model == "B310s-22"
    assert info.firmware == "21.0.fake"


def test_status_mapping() -> None:
    adapter, _client, _conn = make_adapter()
    status = adapter.get_status()
    assert status.rsrp_dbm == -82
    assert status.rsrq_db == -7.0
    assert status.sinr_db == 2.0
    assert status.rssi_dbm == -53
    assert status.signal_bars == 5  # from monitoring/status SignalIcon
    assert status.cell_id == "13580360"
    assert status.pci == "295"
    assert status.network_type == "LTE"


def test_saturated_signal_values_parse() -> None:
    client = StubClient()
    client.device.signal = lambda: {
        "rsrp": "-82dBm", "rsrq": "-12dB", "rssi": ">=-51dBm", "sinr": "5dB",
    }
    adapter, _c, _conn = make_adapter(client)
    status = adapter.get_status()
    assert status.rssi_dbm == -51  # saturation bound from ">=-51dBm"
    assert status.rsrp_dbm == -82


def test_modem_clock_parsing() -> None:
    import calendar

    adapter, client, _conn = make_adapter()
    assert adapter.get_modem_clock() == {"epoch": 1797630000, "tz_offset_seconds": 25200}
    client.s_ntp.settings = {"Time": "2026-01-03 07:00:00", "Timezone": "+07:00"}
    clock = adapter.get_modem_clock()
    assert clock["epoch"] == calendar.timegm((2026, 1, 3, 0, 0, 0, 0, 0, 0))
    assert clock["tz_offset_seconds"] == 25200
    client.s_ntp.settings = {"Time": "20261219044557", "Timezone": "40"}
    clock = adapter.get_modem_clock()
    assert clock["epoch"] == calendar.timegm((2026, 12, 19, 4, 45, 57, 0, 0, 0))
    assert clock["tz_offset_seconds"] is None  # firmware index code, not an offset


def test_phonebook_parsing() -> None:
    adapter, _client, _conn = make_adapter()
    entries = adapter.get_phonebook()
    assert entries == [
        {"number": "+15550001001", "name": "Bob"},
        {"number": "+15550001002", "name": "Cid"},
    ]


def test_device_state_parsing() -> None:
    adapter, _client, _conn = make_adapter()
    state = adapter.get_device_state()
    assert state["sim_state"] == "1"
    assert state["sim_pin_times"] == 3
    assert state["simlock_remain_times"] == 5
    assert state["sms_storage_full"] == 1
    assert state["unread_message"] == 2
    assert state["carrier_full"] == "Test Carrier"
    assert state["plmn_numeric"] == "51010"
    assert state["rat"] == "LTE"
    assert state["lte_band"] == "3"
    assert state["antenna1_status"] == "1"
    assert state["smsc"] == "+62000"
    assert state["serial_number"] == "SN123456"
    assert state["imei"] == "123456789012345"
    assert state["msisdn"] == "+62000"
    assert state["dataswitch_enabled"] == 1
    assert state["wifi_clients"] == 2
    assert state["update_progress"] == 40
    assert state["send_succeeded"] == 1
    assert state["send_failed"] == 0
    assert state["month_data_limit"] == "102400"


def test_msisdn_unknown_when_modem_reports_none() -> None:
    for reported in ("Unknown", "", None):
        client = StubClient()
        client.device.information = lambda reported=reported: {"Msisdn": reported}
        adapter, _c, _conn = make_adapter(client)
        assert adapter.get_device_state()["msisdn"] == "unknown"


def test_traffic_mapping_prefers_month_counters() -> None:
    adapter, _client, _conn = make_adapter()
    traffic = adapter.get_traffic()
    assert traffic.up_bytes == 1000
    assert traffic.down_bytes == 2000
    assert traffic.total_bytes == 3000
    assert traffic.session_up_bytes == 10
    assert traffic.session_down_bytes == 20
    assert traffic.rate_up_bps == 3
    assert traffic.rate_down_bps == 4
    assert traffic.session_connect_seconds == 3600
    assert traffic.total_connect_seconds == 7200


def test_count_mapping() -> None:
    adapter, _client, _conn = make_adapter()
    assert adapter.get_sms_count("inbox") == 2
    assert adapter.get_sms_count("sent") == 1
    assert adapter.get_sms_count("draft") == 0


def test_messages_mapping_and_slicing() -> None:
    adapter, client, _conn = make_adapter()
    body = SAMPLE_BODY

    def on_list() -> None:
        adapter._captures.append(
            RawCapture("sms/sms-list", "POST", "<request/>", body, 200)
        )

    client.sms.on_list = on_list
    msgs = adapter.get_messages("inbox")
    assert len(msgs) == 2
    first, second = msgs
    assert first.modem_index == "40001"
    assert first.read is False
    assert first.is_part is False
    assert second.read is True
    assert second.is_part is True
    from datetime import datetime, timedelta, timezone

    expected_epoch = int(
        datetime(2026, 1, 3, 10, 30, tzinfo=timezone(timedelta(hours=8))).timestamp()
    )
    assert first.modem_date_epoch == expected_epoch
    assert first.raw_capture is not None
    assert first.raw_capture.endpoint == "sms/sms-list"
    assert first.raw_element is not None
    assert "<FutureField>x</FutureField>" in first.raw_element
    assert second.raw_element is not None and "40002" in second.raw_element


def test_slice_mismatch_falls_back_to_capture_only() -> None:
    adapter, client, _conn = make_adapter()

    def on_list() -> None:
        adapter._captures.append(
            RawCapture(
                "sms/sms-list", "POST", "<r/>",
                "<response><Messages><Message><Index>1</Index></Message>"
                "</Messages></response>",
                200,
            )
        )

    client.sms.on_list = on_list
    msgs = adapter.get_messages("inbox")
    assert all(m.raw_element is None for m in msgs)
    assert all(m.raw_capture is not None for m in msgs)


def test_relogin_once_on_expiry() -> None:
    adapter, client, conn = make_adapter()
    client.sms.sms_count_exc = ResponseErrorLoginRequiredException(
        "login required", 100003
    )
    assert adapter.get_sms_count("inbox") == 2
    assert conn.user_session.login_calls == [("admin", "secret", True)]


def test_relogin_still_expired_raises() -> None:
    adapter, client, conn = make_adapter()

    def always() -> None:
        raise ResponseErrorLoginRequiredException("login required", 100003)

    client.sms.sms_count = always  # type: ignore[method-assign]
    with pytest.raises(SessionExpiredError):
        adapter.get_sms_count("inbox")
    assert len(conn.user_session.login_calls) == 1


def test_auth_error_mapped_no_retry() -> None:
    adapter, client, conn = make_adapter()
    client.device.raise_exc = LoginErrorUsernamePasswordWrongException(
        "bad credentials", 108001
    )
    with pytest.raises(ModemAuthError):
        adapter.check_health()
    assert conn.user_session.login_calls == []


def test_capture_filter_allowlist() -> None:
    adapter, _client, _conn = make_adapter()

    def resp(url: str):
        return SimpleNamespace(
            url=url,
            content=b"<response/>",
            status_code=200,
            request=SimpleNamespace(method="POST", body=b"<request/>"),
        )

    adapter._record_response(resp("http://modem.example/api/sms/sms-list"))
    adapter._record_response(resp("http://modem.example/api/webserver/SesTokInfo"))
    adapter._record_response(resp("http://modem.example/html/index.html"))
    adapter._record_response(resp("http://modem.example/api/user/login"))
    caps = adapter._captures
    assert [c.endpoint for c in caps] == ["sms/sms-list"]
    assert caps[0].response_body == "<response/>"
    assert caps[0].request_body == "<request/>"


def test_library_loggers_pinned() -> None:
    assert logging.getLogger("huawei_lte_api").getEffectiveLevel() >= logging.WARNING


def test_slice_messages_static() -> None:
    slices = HuaweiAdapter._slice_messages(SAMPLE_BODY)
    assert len(slices) == 2
    assert slices[0].startswith("<Message>")


# -- Shape hardening (2026-12-24 incident: AttributeError wedged every cycle) --

def test_get_messages_tolerates_none_messages_node() -> None:
    adapter, client, _conn = make_adapter()
    client.sms.list_result = {"Count": "0", "Messages": None}
    assert adapter.get_messages("inbox") == []


def test_get_messages_tolerates_bare_ok_result() -> None:
    adapter, client, _conn = make_adapter()
    client.sms.list_result = "OK"
    assert adapter.get_messages("inbox") == []


def test_get_messages_tolerates_none_message_list() -> None:
    adapter, client, _conn = make_adapter()
    client.sms.list_result = {"Count": "0", "Messages": {"Message": None}}
    assert adapter.get_messages("inbox") == []


def test_device_state_skips_non_dict_section() -> None:
    adapter, client, _conn = make_adapter()
    client.pin.status = lambda: "OK"  # type: ignore[method-assign]
    state = adapter.get_device_state()
    assert state["carrier_full"] == "Test Carrier"
    assert "sim_state" not in state


def test_sms_count_non_dict_is_modem_error() -> None:
    adapter, client, _conn = make_adapter()
    client.sms.sms_count = lambda: "OK"  # type: ignore[method-assign]
    with pytest.raises(ModemError):
        adapter.get_sms_count("inbox")


def test_get_status_tolerates_none_signal() -> None:
    adapter, client, _conn = make_adapter()
    client.device.signal = lambda: None  # type: ignore[method-assign]
    status = adapter.get_status()
    assert status.rsrp_dbm is None
    assert status.signal_bars == 5  # monitoring/status fallback still applies


def test_call_relogins_on_library_attribute_error() -> None:
    adapter, client, conn = make_adapter()
    client.sms.sms_count_exc = AttributeError("'str' object has no attribute 'get'")
    assert adapter.get_sms_count("inbox") == 2
    assert conn.user_session.login_calls == [("admin", "secret", True)]


def test_call_attribute_error_relogin_rate_limited() -> None:
    adapter, client, conn = make_adapter()

    def always_attr() -> None:
        raise AttributeError("wedged")

    client.sms.sms_count = always_attr  # type: ignore[method-assign]
    with pytest.raises(SessionExpiredError):
        adapter.get_sms_count("inbox")
    assert len(conn.user_session.login_calls) == 1
    with pytest.raises(SessionExpiredError):
        adapter.get_sms_count("inbox")
    assert len(conn.user_session.login_calls) == 1  # no second login within window
