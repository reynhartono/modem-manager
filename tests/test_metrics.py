"""Metrics rendering + Phase 4 asset validation (dashboard JSON, alert rules)."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

from fake_adapter import FakeAdapter
from modem_manager.adapters.base import SignalInfo
from modem_manager.api import create_app
from modem_manager.poller import ModemPoller, PollSettings
from modem_manager.store import Store

ROOT = Path(__file__).resolve().parent.parent
BACKUP_TS = 1797400000


@pytest.fixture()
def env(tmp_path):
    store = Store(tmp_path / "archive.db")
    fake = FakeAdapter("modem-1")
    poller = ModemPoller(store, fake, PollSettings(page_size=2, send_spacing_seconds=0))
    poller.cycle_once(force_full=True)
    # one successful send command
    cmd_id, _ = store.enqueue_command(
        "modem-1", "sms_send", {"to": ["+15550001001"], "message": "hi"}
    )
    poller.process_commands_once()
    assert store.get_command(cmd_id)["status"] == "success"
    # finished ussd + stk runs
    run_id = store.create_ussd_run("modem-1", "*123#")
    store.update_ussd_run(run_id, status="success", finished=True)
    stk_id = store.create_stk_run("modem-1", [])
    store.finish_stk_run(stk_id, "blocked_cmdtype", "blocked CmdType 4 (SetupCall)")
    store.audit(
        "webhook", "alertmanager_webhook", "ok",
        detail=json.dumps({"firing": 1, "queued": 1, "resolved_skipped": 2}),
    )
    poller.error_counts["ModemError"] = 3
    backup_dir = tmp_path / "backups"
    backup_dir.mkdir()
    snapshot = backup_dir / "modem_manager-20261217T000000Z.db"
    snapshot.write_bytes(b"fake")
    os.utime(snapshot, (BACKUP_TS, BACKUP_TS))
    app = create_app(store, {"modem-1": poller}, "test-token", backup_dir=backup_dir)
    return TestClient(app)


def test_metrics_endpoint_open_and_content(env) -> None:
    resp = env.get("/metrics")  # no auth: scrape endpoint
    assert resp.status_code == 200
    text = resp.text
    assert 'modem_up{instance="modem-1"} 1' in text
    assert 'modem_signal_rsrp_dbm{instance="modem-1"} -95' in text
    assert 'modem_signal_bars{instance="modem-1"} 3' in text
    assert 'modem_sms_unread{instance="modem-1"} 2' in text
    assert 'modem_sms_archived{instance="modem-1",box="inbox"} 3' in text
    assert 'modem_month_bytes{instance="modem-1",direction="up"} 100' in text
    assert 'modem_month_bytes{instance="modem-1",direction="total"} 300' in text
    assert 'modem_device_info{' in text and "FakeModem 3000" in text
    assert 'modem_sms_sent_total{instance="modem-1"} 1' in text
    assert 'modem_sms_received_total{instance="modem-1"} 3' in text
    assert 'modem_ussd_runs_total{instance="modem-1",result="success"} 1' in text
    assert 'modem_stk_runs_total{instance="modem-1",result="blocked_cmdtype"} 1' in text
    assert 'modem_poll_errors_total{instance="modem-1",class="ModemError"} 3' in text
    assert 'modem_webhook_alerts_total{instance="modem-1",status="firing"} 1' in text
    assert 'modem_webhook_alerts_total{instance="modem-1",status="resolved"} 2' in text
    assert f'modem_backup_last_success_timestamp_seconds{{instance=""}} {BACKUP_TS}' in text
    assert 'modem_poll_last_success_timestamp_seconds{instance="modem-1"}' in text
    # Metrics must never carry message content or phone numbers as labels.
    assert "+155" not in text
    assert "invoice" not in text


def test_live_traffic_metrics(tmp_path) -> None:
    from modem_manager.metrics import render_metrics

    store = Store(tmp_path / "a.db")
    fake = FakeAdapter("modem-1")
    fake.rate_up_bps = 111
    fake.rate_down_bps = 222
    poller = ModemPoller(store, fake, PollSettings())
    poller.poll_status_once()
    traffic = store.latest_traffic("modem-1")
    assert traffic["session_up_bytes"] == 100
    assert traffic["rate_down_bps"] == 222
    text = render_metrics(store, {"modem-1": poller})
    assert 'modem_traffic_rate_bytes_per_second{instance="modem-1",direction="down"} 222' in text
    assert 'modem_traffic_connect_seconds{instance="modem-1",kind="session"} 3600' in text
    assert 'modem_traffic_connect_seconds{instance="modem-1",kind="total"} 7200' in text
    assert 'modem_traffic_session_bytes{instance="modem-1",direction="up"} 100' in text


def test_device_state_metrics(tmp_path) -> None:
    from modem_manager.metrics import render_metrics

    store = Store(tmp_path / "a.db")
    fake = FakeAdapter("modem-1")
    fake.device_state = {
        "sim_state": "1", "sim_pin_times": 2, "sim_puk_times": 9,
        "simlock_enable": 0, "simlock_remain_times": 0,
        "sms_storage_full": 1, "unread_message": 0,
        "carrier_full": "Test Carrier", "carrier_short": "TestC",
        "plmn_numeric": "51010", "rat": "LTE", "reg_state": "1", "lte_band": "3",
        "dataswitch_enabled": 1, "wifi_enabled": 1, "wifi_clients": 2,
        }
    poller = ModemPoller(store, fake, PollSettings())
    poller.poll_status_once()
    store.add_signal_sample("modem-1", SignalInfo(cell_id="13580360", pci="295"))
    assert store.get_device_state("modem-1")["sms_storage_full"] == 1
    assert store.list_contacts("modem-1")[0]["name"] == "Test Contact"
    text = render_metrics(store, {"modem-1": poller})
    assert 'modem_sms_storage_full{instance="modem-1"} 1' in text
    assert 'modem_sim_state_info{instance="modem-1",state="1"} 1' in text
    assert 'modem_dataswitch_enabled{instance="modem-1"} 1' in text
    assert 'modem_wlan_clients{instance="modem-1"} 2' in text
    assert 'modem_serving_cell_id{instance="modem-1"} 13580360' in text
    assert 'modem_cell_info{instance="modem-1",cell_id="13580360",enb="53048",cell="72",pci="295"} 1' in text
    assert 'modem_serving_pci{instance="modem-1"} 295' in text
    assert 'modem_network_info{instance="modem-1",carrier="Test Carrier",plmn="51010"' in text


def test_dashboard_json_valid() -> None:
    dashboard = json.loads(
        (ROOT / "dashboards" / "grafana" / "modem-manager.json").read_text()
    )
    assert dashboard["title"] == "modem-manager"
    titles = {panel["title"] for panel in dashboard["panels"]}
    assert "Modem up" in titles
    assert any("Signal" in title for title in titles)
    exprs = " ".join(
        target.get("expr", "")
        for panel in dashboard["panels"]
        for target in panel.get("targets", [])
    )
    assert "modem_signal_rsrp_dbm" in exprs
    assert "modem_month_bytes" in exprs


def test_alert_rules_valid() -> None:
    rules = yaml.safe_load((ROOT / "rules" / "modem-alerts.yml").read_text())
    names = [
        rule["alert"]
        for group in rules["groups"]
        for rule in group["rules"]
    ]
    assert names == [
        "ModemDown",
        "ModemWeakSignal",
        "ModemPollStale",
        "ModemSmsStorageHigh",
        "ModemBackupStale",
        "ModemSmsStorageFull",
        "ModemSimLocked",
        "ModemDataSwitchOff",
    ]


def test_poll_errors_zero_baseline_when_healthy(tmp_path) -> None:
    from modem_manager.metrics import render_metrics

    store = Store(tmp_path / "a.db")
    fake = FakeAdapter("modem-1")
    poller = ModemPoller(store, fake, PollSettings())
    text = render_metrics(store, {"modem-1": poller})
    assert 'modem_poll_errors_total{instance="modem-1",class="none"} 0' in text
    poller.error_counts["ModemError"] = 3
    text = render_metrics(store, {"modem-1": poller})
    assert 'modem_poll_errors_total{instance="modem-1",class="ModemError"} 3' in text
    assert 'class="none"' not in text
