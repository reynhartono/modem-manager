"""Huawei write-path unit tests (Phase 3): stubbed client/connection, no network."""

from __future__ import annotations

from collections import OrderedDict
from types import SimpleNamespace

from huawei_lte_api.exceptions import ResponseErrorWrongSessionToken

from modem_manager.adapters.huawei import HuaweiAdapter


class StubUserSession:
    def login(self, username=None, password=None, force_new_login=False):
        pass


class StubSms:
    def __init__(self) -> None:
        self.sent: list[tuple] = []
        self.deleted: list = []

    def send_sms(self, phones, message, text_mode=None):
        self.sent.append((list(phones), message, text_mode))
        return {}

    def delete_sms(self, sms_id):
        self.deleted.append(sms_id)
        return {}


class StubUssd:
    def __init__(self) -> None:
        self.status_result = "1"
        self.get_content = "menu text"

    def status(self):
        return {"result": self.status_result}

    def get(self):
        return {"content": self.get_content}


class StubConfigStk:
    def config(self):
        return {"config": {"enable": "1", "page_size": "9"}}


class StubConnection:
    def __init__(self, responses: list[dict] | None = None) -> None:
        self.user_session = StubUserSession()
        self.responses = list(responses or [])
        self.posts: list[tuple[str, Any]] = []
        self.gets: list[str] = []
        self.reload_calls = 0
        self.token_failures = 0
        self.raise_on_posts: set[int] = set()
        self.post_error_exc: Exception | None = None

    def reload(self) -> None:
        self.reload_calls += 1

    def post_get(self, endpoint, payload):
        self.posts.append((endpoint, payload))
        if self.token_failures > 0:
            self.token_failures -= 1
            raise ResponseErrorWrongSessionToken("wrong session token", 125003)
        if len(self.posts) in self.raise_on_posts and self.post_error_exc is not None:
            raise self.post_error_exc
        if self.responses:
            return self.responses.pop(0)
        return {}

    def get(self, endpoint):
        self.gets.append(endpoint)
        return {}


from typing import Any  # noqa: E402


def make_adapter(responses: list[dict] | None = None):
    conn = StubConnection(responses)
    client = SimpleNamespace(
        sms=StubSms(), ussd=StubUssd(), config_stk=StubConfigStk()
    )
    adapter = HuaweiAdapter(
        "modem-1", url="http://modem.example", username="u", password="p",
        _client=client, _connection=conn,
    )
    return adapter, client, conn


def menu_resp(cmd_index="5"):
    return {
        "CmdType": "0",
        "CmdIndex": cmd_index,
        "STKData": {
            "Field": [
                {"Name": "Main title"},
                {"Name": "Balance"},
                {"Name": "Help"},
            ]
        },
    }


def test_send_sms_ascii_uses_seven_bit() -> None:
    adapter, client, _conn = make_adapter()
    adapter.send_sms(["+15550001001"], "hello")
    phones, message, mode = client.sms.sent[0]
    assert phones == ["+15550001001"]
    assert message == "hello"
    assert mode.name == "SEVEN_BIT"


def test_send_sms_unicode_uses_ucs2() -> None:
    adapter, client, _conn = make_adapter()
    adapter.send_sms(["+15550001001"], "héllo")
    assert client.sms.sent[0][2].name == "UCS2"


def test_delete_message_converts_index() -> None:
    adapter, client, _conn = make_adapter()
    adapter.delete_message("40001")
    assert client.sms.deleted == [40001]


def test_ussd_send_payload_shape() -> None:
    adapter, _client, conn = make_adapter()
    adapter.ussd_send("*123#")
    endpoint, payload = conn.posts[0]
    assert endpoint == "ussd/send"
    assert payload == OrderedDict(
        [("content", "*123#"), ("codeType", 0), ("timeout", "")]
    )


def test_ussd_poll_dialog_mapping() -> None:
    adapter, client, _conn = make_adapter()
    result = adapter.ussd_poll()
    assert result.has_dialog is True
    assert result.content == "menu text"
    client.ussd.status_result = "0"
    assert adapter.ussd_poll().has_dialog is False


def test_ussd_release_uses_get() -> None:
    adapter, _client, conn = make_adapter()
    adapter.ussd_release()
    assert conn.gets == ["ussd/release"]


def test_stk_post_refreshes_tokens_and_retries_wrong_token() -> None:
    responses = [menu_resp(), {"CmdType": "99", "CmdIndex": "7", "STKData": {}}]
    adapter, _client, conn = make_adapter(responses)
    conn.token_failures = 1  # first STK post raises 125003; retry succeeds
    result = adapter.run_stk([])
    assert result.status == "success"
    assert conn.reload_calls >= 2  # before the post + before the retry
    assert len(conn.posts) == 3  # failed attempt + retry + end-session post


def test_stk_select_sends_field_value() -> None:
    resp = {
        "CmdType": "0",
        "CmdIndex": "5",
        "STKData": {
            "Field": [
                {"Name": "Main title"},
                {"Name": "Cradle", "Value": "128"},
            ]
        },
    }
    responses = [resp, {"CmdType": "99", "CmdIndex": "7", "STKData": {}}]
    adapter, _client, conn = make_adapter(responses)
    result = adapter.run_stk([{"action": "select", "value": "Cradle"}])
    assert result.status == "success"
    assert conn.posts[1][1]["Data"] == 128  # Field.Value, not position 1
    assert conn.posts[1][1]["IsJumpPage"] == 0


def test_stk_displaytext_waits_for_ok_step() -> None:
    display = {
        "CmdType": "1",
        "CmdIndex": "0",
        "STKData": {"TextInfo": "Please confirm", "TextFormat": "4"},
    }
    responses = [menu_resp(), display]
    adapter, _client, conn = make_adapter(responses)
    result = adapter.run_stk([{"action": "select", "value": "Balance"}])
    assert result.status == "error"
    assert "awaiting OK" in (result.error_detail or "")
    assert result.steps[-1].text == "Please confirm"
    assert len(conn.posts) == 2  # enter + select; no ack sent yet


def test_stk_displaytext_ok_step_acks_and_continues() -> None:
    display = {
        "CmdType": "1",
        "CmdIndex": "0",
        "STKData": {"TextInfo": "Please confirm", "TextFormat": "4"},
    }
    responses = [menu_resp(), display, {"CmdType": "99", "CmdIndex": "7", "STKData": {}}]
    adapter, _client, conn = make_adapter(responses)
    result = adapter.run_stk(
        [{"action": "select", "value": "Balance"}, {"action": "ok"}]
    )
    assert result.status == "success"
    assert conn.posts[2][1]["Result"] == 1
    assert conn.posts[2][1]["DataType"] == 0


def test_stk_session_start_select_display_ok_flow() -> None:
    display = {"CmdType": "1", "CmdIndex": "0", "STKData": {"TextInfo": "Please confirm"}}
    end = {"CmdType": "99", "CmdIndex": "7", "STKData": {}}
    adapter, _client, conn = make_adapter([menu_resp(), display, end])
    state, _caps = adapter.stk_session_start()
    assert state["kind"] == "menu"
    assert [i["name"] for i in state["items"]] == ["Balance", "Help"]
    state, _caps = adapter.stk_session_select(state, 1)
    assert state["kind"] == "display"
    assert state["prompt_text"] == "Please confirm"
    assert conn.posts[1][1]["Data"] == 1
    state, _caps = adapter.stk_session_ok(state)
    assert state["kind"] == "ended"
    names = [s["cmd_type_name"] for s in state["transcript"]]
    assert names == ["SetupMenu", "DisplayText", "EndSession"]


def test_stk_select_display_end_success() -> None:
    responses = [
        menu_resp(),
        {"CmdType": "1", "CmdIndex": "6", "STKData": {"Text": "Balance: 0"}},
        {"CmdType": "99", "CmdIndex": "7", "STKData": {}},
    ]
    adapter, _client, conn = make_adapter(responses)
    result = adapter.run_stk([{"action": "select", "value": "Balance"}, {"action": "ok"}])
    assert result.status == "success"
    assert [s.cmd_type for s in result.steps] == [0, 1, 99]
    assert result.steps[0].items == ["Balance", "Help"]
    assert result.steps[0].response_sent["Data"] == 1  # 1-based selection
    assert result.steps[0].response_sent["Result"] == 1
    assert conn.posts[1][0] == "stk/stk-get-sub"


def test_stk_input_flow() -> None:
    responses = [
        menu_resp(),
        {"CmdType": "3", "CmdIndex": "6", "STKData": {"Text": "Enter PIN"}},
        {"CmdType": "99", "CmdIndex": "7", "STKData": {}},
    ]
    adapter, _client, conn = make_adapter(responses)
    result = adapter.run_stk(
        [
            {"action": "select", "value": 1},
            {"action": "input", "value": "1234"},
        ]
    )
    assert result.status == "success"
    input_payload = conn.posts[2][1]
    assert input_payload["DataType"] == 1
    assert input_payload["Data"] == "1234"


def test_stk_blocked_cmdtype_never_answered() -> None:
    responses = [
        {"CmdType": "4", "CmdIndex": "5", "STKData": {"Text": "calling..."}},
    ]
    adapter, _client, conn = make_adapter(responses)
    result = adapter.run_stk([{"action": "select", "value": 1}])
    assert result.status == "blocked_cmdtype"
    assert len(result.steps) == 1
    assert result.steps[0].response_sent is None
    assert len(conn.posts) == 1  # enter only; blocked command not answered


def test_stk_empty_script_ends_session() -> None:
    responses = [menu_resp(), {"CmdType": "99", "CmdIndex": "6", "STKData": {}}]
    adapter, _client, conn = make_adapter(responses)
    result = adapter.run_stk([])
    assert result.status == "success"
    assert result.steps[0].response_sent["Result"] == 0  # EndSession


def test_stk_invalid_script_no_modem_calls() -> None:
    adapter, _client, conn = make_adapter([menu_resp()])
    result = adapter.run_stk([{"action": "dance", "value": 1}])
    assert result.status == "error"
    assert conn.posts == []


def test_stk_select_target_missing() -> None:
    adapter, _client, conn = make_adapter([menu_resp()])
    result = adapter.run_stk([{"action": "select", "value": "Nope"}])
    assert result.status == "error"
    assert len(conn.posts) == 1  # enter only
