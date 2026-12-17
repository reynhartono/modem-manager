"""In-memory fake modem for contract tests (docs/08: ships before any live spike).

Deterministic, side-effect free, clearly-fake data only.
"""

from __future__ import annotations

from modem_manager.adapters.base import (
    Capabilities,
    DeviceInfo,
    Message,
    ModemAdapter,
    ModemError,
    SignalInfo,
    StkRunResult,
    StkStep,
    TrafficStat,
    UssdPollResult,
    _check_box,
)


def _msg(
    index: str,
    box: str,
    phone: str,
    content: str,
    date_raw: str,
    epoch: int | None,
    read: bool,
    **kw: object,
) -> Message:
    return Message(
        modem_index=index,
        box=box,
        phone=phone,
        content=content,
        modem_date_raw=date_raw,
        modem_date_epoch=epoch,
        read=read,
        **kw,  # type: ignore[arg-type]
    )


class FakeAdapter(ModemAdapter):
    slug = "fake"
    capabilities = Capabilities(
        supports_inbox=True,
        supports_outbox=True,
        supports_draft=True,
        supports_send=True,
        supports_delete=True,
        supports_ussd=True,
        supports_stk=True,
        needs_username=False,
    )

    def __init__(self, instance_id: str = "fake-1") -> None:
        super().__init__(instance_id)
        self._boxes: dict[str, list[Message]] = {
            "inbox": [
                _msg("50001", "inbox", "+15550001001", "fake hello",
                     "26/01/03,10:30:00+08", 1767254700, False),
                _msg("50002", "inbox", "+15550001002", "fake invoice ready",
                     "26/01/03,11:00:00+08", 1767256500, True),
                _msg("50003", "inbox", "+15550001001", "fake part two",
                     "26/01/03,11:05:00+08", 1767256800, False,
                     is_part=True, part_index=2, part_count=2),
            ],
            "sent": [
                _msg("50011", "sent", "+15550001003", "fake sent hello",
                     "26/01/03,09:00:00+08", 1767249300, True),
            ],
            "draft": [
                _msg("50021", "draft", "+155****1004", "fake draft",
                     "26/01/03,09:30:00+08", 1767251100, True),
            ],
        }
        self.sent: list[tuple[list[str], str]] = []
        self._ussd_dialog_open = False
        self._ussd_content = ""

    def check_health(self) -> DeviceInfo:
        return DeviceInfo(model="FakeModem 3000", firmware="FAKE 1.0.0")

    def get_status(self) -> SignalInfo:
        return SignalInfo(
            rsrp_dbm=-95, rsrq_db=-12.0, sinr_db=8.0, rssi_dbm=-68,
            signal_bars=3, network_type="LTE", operator="FakeTel",
        )

    def get_sms_count(self, box: str) -> int:
        return len(self._boxes[_check_box(box)])

    def get_traffic(self) -> TrafficStat:
        return TrafficStat(
            period_start="2026-12-01", up_bytes=100, down_bytes=200, total_bytes=300
        )

    def get_messages(
        self, box: str, page: int = 1, page_size: int = 20
    ) -> list[Message]:
        msgs = self._boxes[_check_box(box)]
        start = (page - 1) * page_size
        return msgs[start:start + page_size]

    # -- Phase 3 write paths (deterministic fake behavior) ---------------------
    def send_sms(self, phone_numbers, message):
        recipients = list(phone_numbers)
        self.sent.append((recipients, message))
        self._boxes["sent"].append(
            _msg(
                f"fake-{9000 + len(self.sent)}", "sent", recipients[0], message,
                "26/01/03,12:00:00+08", 1767258000, True,
            )
        )
        return []

    def delete_message(self, modem_index):
        for box in self._boxes.values():
            for i, msg in enumerate(box):
                if msg.modem_index == modem_index:
                    del box[i]
                    return []
        raise ModemError("fake modem index not found")

    def ussd_send(self, code):
        if code.startswith("*"):
            self._ussd_dialog_open = True
            self._ussd_content = "Fake menu: 1) Balance 2) Help"
        elif self._ussd_dialog_open and code.strip() == "1":
            self._ussd_content = "Fake balance: 0.00"
        elif self._ussd_dialog_open:
            self._ussd_content = "Fake unknown option"
        return []

    def ussd_reply(self, text):
        return self.ussd_send(text)

    def ussd_poll(self):
        if not self._ussd_dialog_open:
            return UssdPollResult(has_dialog=False, content="")
        content = self._ussd_content
        if content.startswith(("Fake balance", "Fake unknown")):
            self._ussd_dialog_open = False
            return UssdPollResult(has_dialog=False, content=content)
        return UssdPollResult(has_dialog=True, content=content)

    def ussd_release(self):
        self._ussd_dialog_open = False
        self._ussd_content = ""
        return []

    def run_stk(self, script):
        steps = [
            StkStep(
                seq=0, cmd_type=0, cmd_type_name="SetupMenu", cmd_index=0,
                text="Fake STK", items=["Balance", "Help"],
            )
        ]
        if not script:
            steps[0].response_sent = {"Result": 0}
            steps.append(StkStep(seq=1, cmd_type=99, cmd_type_name="EndSession", cmd_index=1))
            return StkRunResult(status="success", steps=steps)
        first = script[0]
        if first.get("action") != "select":
            return StkRunResult(status="error", steps=steps, error_detail="fake: first step must select")
        value = first.get("value")
        items = ["Balance", "Help"]
        index = None
        if isinstance(value, int) and not isinstance(value, bool):
            index = value if 1 <= value <= len(items) else None
        elif isinstance(value, str):
            for i, item in enumerate(items, start=1):
                if item.casefold() == value.strip().casefold():
                    index = i
        if index is None:
            return StkRunResult(status="error", steps=steps, error_detail="fake: select target not in menu")
        steps[0].response_sent = {"CmdType": 0, "Result": 1, "Data": index}
        steps.append(
            StkStep(
                seq=1, cmd_type=1, cmd_type_name="DisplayText", cmd_index=1,
                text="Fake balance: 0.00", response_sent={"Result": 1},
            )
        )
        steps.append(StkStep(seq=2, cmd_type=99, cmd_type_name="EndSession", cmd_index=2))
        return StkRunResult(status="success", steps=steps)
