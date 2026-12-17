"""In-memory fake modem for contract tests (docs/08: ships before any live spike).

Deterministic, side-effect free, clearly-fake data only.
"""

from __future__ import annotations

from modem_manager.adapters.base import (
    Capabilities,
    DeviceInfo,
    Message,
    ModemAdapter,
    SignalInfo,
    TrafficStat,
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
                _msg("50021", "draft", "+15550001004", "fake draft",
                     "26/01/03,09:30:00+08", 1767251100, True),
            ],
        }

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
