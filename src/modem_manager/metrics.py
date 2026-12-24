"""Prometheus exporter rendering (docs/06-metrics-grafana.md).

Rendered from store + poller state on each scrape — scrapes never touch
a modem. No phone numbers or message content ever become labels/values.
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

from .poller import ModemPoller
from .store import Store


def _escape_label(value: Any) -> str:
    return (
        str(value)
        .replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\n", "\\n")
    )


def _labels(pairs: dict[str, Any]) -> str:
    if not pairs:
        return ""
    inner = ",".join(f'{key}="{_escape_label(value)}"' for key, value in pairs.items())
    return "{" + inner + "}"


def _fmt(value: Any) -> str:
    if isinstance(value, float):
        return "%g" % value
    return str(value)


class _Renderer:
    def __init__(self) -> None:
        self.lines: list[str] = []
        self._families: set[str] = set()

    def add(self, name: str, labels: dict[str, Any] | None, value: Any, mtype: str, help_text: str) -> None:
        if name not in self._families:
            self.lines.append(f"# HELP {name} {help_text}")
            self.lines.append(f"# TYPE {name} {mtype}")
            self._families.add(name)
        self.lines.append(f"{name}{_labels(labels or {})} {_fmt(value)}")


def _latest_backup_ts(backup_dir: str | Path | None) -> int | None:
    if not backup_dir:
        return None
    directory = Path(backup_dir)
    if not directory.is_dir():
        return None
    mtimes = [
        path.stat().st_mtime
        for path in directory.glob("*.db")
        if path.is_file()
    ]
    return int(max(mtimes)) if mtimes else None


def render_metrics(
    store: Store,
    pollers: dict[str, ModemPoller],
    backup_dir: str | Path | None = None,
) -> str:
    r = _Renderer()
    _firing, queued, resolved = store.webhook_audit_totals()
    send_instance = next(
        (
            iid
            for iid in sorted(pollers)
            if pollers[iid].adapter.capabilities.supports_send
        ),
        None,
    )

    for instance_id in sorted(pollers):
        poller = pollers[instance_id]
        base = {"instance": instance_id}
        state = store.get_sync_state(instance_id) or {}
        last_poll_at = state.get("last_poll_at") if state else None
        fresh = last_poll_at is not None and (time.time() - float(last_poll_at)) < 300
        up = 1 if state and int(state.get("consecutive_errors") or 0) == 0 and fresh else 0
        r.add("modem_up", base, up, "gauge", "Whether the last poll cycle succeeded (1) or not (0).")

        signal = store.latest_signal(instance_id)
        if signal:
            for metric, column, help_text in (
                ("modem_signal_rsrp_dbm", "rsrp_dbm", "Latest RSRP in dBm."),
                ("modem_signal_rsrq_db", "rsrq_db", "Latest RSRQ in dB."),
                ("modem_signal_sinr_db", "sinr_db", "Latest SINR in dB."),
                ("modem_signal_rssi_dbm", "rssi_dbm", "Latest RSSI in dBm."),
                ("modem_signal_bars", "signal_bars", "Latest signal bars (0-5)."),
            ):
                if signal.get(column) is not None:
                    r.add(metric, base, signal[column], "gauge", help_text)

        r.add("modem_sms_unread", base, store.unread_inbox_count(instance_id),
              "gauge", "Unread inbox messages currently on the modem (archive view).")
        r.add("modem_sms_inbox_on_modem", base, store.inbox_on_modem_count(instance_id),
              "gauge", "Inbox messages currently present on the modem.")
        archived = store.archived_counts(instance_id)
        for box, count in sorted(archived.items()):
            r.add(
                "modem_sms_archived", {"instance": instance_id, "box": box}, count,
                "gauge", "Messages ever archived, by box.",
            )
        r.add("modem_sms_received_total", base, archived.get("inbox", 0),
              "counter", "Inbox messages ever archived (rows are never deleted).")

        traffic = store.latest_traffic(instance_id)
        if traffic:
            for direction, column in (
                ("up", "up_bytes"), ("down", "down_bytes"), ("total", "total_bytes"),
            ):
                if traffic.get(column) is not None:
                    r.add(
                        "modem_month_bytes",
                        {"instance": instance_id, "direction": direction},
                        traffic[column], "gauge",
                        "Current-period cumulative bytes (resets at counter rollover/clear).",
                    )

        if traffic:
            for direction, column in (
                ("up", "session_up_bytes"), ("down", "session_down_bytes"),
            ):
                if traffic.get(column) is not None:
                    r.add(
                        "modem_traffic_session_bytes",
                        {"instance": instance_id, "direction": direction},
                        traffic[column], "gauge",
                        "Bytes since current connection (live counters).",
                    )
            for direction, column in (
                ("up", "rate_up_bps"), ("down", "rate_down_bps"),
            ):
                if traffic.get(column) is not None:
                    r.add(
                        "modem_traffic_rate_bytes_per_second",
                        {"instance": instance_id, "direction": direction},
                        traffic[column], "gauge",
                        "Current throughput in bytes/s at last poll (live counters).",
                    )
            for kind, column in (
                ("session", "session_connect_seconds"),
                ("total", "total_connect_seconds"),
            ):
                if traffic.get(column) is not None:
                    r.add(
                        "modem_traffic_connect_seconds",
                        {"instance": instance_id, "kind": kind},
                        traffic[column], "gauge",
                        "Connection uptime seconds (live counters).",
                    )

        signal = store.latest_signal(instance_id) or {}
        try:
            cell_num = int(str(signal["cell_id"])) if signal.get("cell_id") is not None else None
        except (TypeError, ValueError):
            cell_num = None
        if cell_num is not None:
            r.add(
                "modem_serving_cell_id", {"instance": instance_id}, cell_num, "gauge",
                "Serving cell identity (decimal cell_id).",
            )
            r.add(
                "modem_cell_info",
                {
                    "instance": instance_id,
                    "cell_id": str(cell_num),
                    "enb": str(cell_num >> 8),
                    "cell": str(cell_num & 0xFF),
                    "pci": str(signal.get("pci") or ""),
                },
                1, "gauge", "Serving cell identity (info metric).",
            )
        if signal.get("pci") is not None:
            try:
                r.add(
                    "modem_serving_pci", {"instance": instance_id},
                    int(str(signal["pci"])), "gauge", "Serving cell PCI.",
                )
            except (TypeError, ValueError):
                pass

        device_state = store.get_device_state(instance_id) or {}
        for metric, key, help_text in (
            ("modem_simlock_enabled", "simlock_enable", "SIM lock enabled on modem (1/0)."),
            ("modem_simlock_remain_times", "simlock_remain_times", "SIM lock attempts remaining."),
            ("modem_sim_pin_attempts_remaining", "sim_pin_times", "SIM PIN attempts remaining."),
            ("modem_sim_puk_attempts_remaining", "sim_puk_times", "SIM PUK attempts remaining."),
            ("modem_sms_storage_full", "sms_storage_full", "Modem SMS storage full flag (1/0)."),
            ("modem_dataswitch_enabled", "dataswitch_enabled", "Mobile data switch enabled (1/0)."),
            ("modem_wlan_clients", "wifi_clients", "WiFi stations associated."),
            ("modem_wifi_enabled", "wifi_enabled", "WiFi radio enabled (1/0)."),
            ("modem_update_download_progress_percent", "update_progress", "Firmware update download progress percent."),
            ("modem_sms_send_succeeded", "send_succeeded", "Last SMS send_status succeeded count."),
            ("modem_sms_send_failed", "send_failed", "Last SMS send_status failed count."),
            ("modem_sms_send_total", "send_total", "Last SMS send_status total count."),
        ):
            if device_state.get(key) is not None:
                r.add(metric, {"instance": instance_id}, device_state[key], "gauge", help_text)
        if device_state.get("sim_state") is not None:
            r.add(
                "modem_sim_state_info",
                {"instance": instance_id, "state": str(device_state["sim_state"])},
                1, "gauge", "SIM state reported by modem.",
            )

        if device_state.get("plmn_numeric") or device_state.get("carrier_short"):
            carrier = str(
                device_state.get("carrier_full") or device_state.get("carrier_short") or ""
            )
            plmn = str(device_state.get("plmn_numeric") or "")
            # Adapters canonicalize firmware RAT codes (e.g. Huawei 7 -> LTE);
            # the exporter passes the canonical value through untouched.
            rat_label = str(device_state.get("rat") or "")
            reg_state = str(device_state.get("reg_state") or "")
            r.add(
                "modem_network_info",
                {
                    "instance": instance_id,
                    "carrier": carrier,
                    "plmn": plmn,
                    "rat": rat_label,
                    "state": reg_state,
                },
                1, "gauge", "Serving network reported by modem (info metric).",
            )

        if state.get("last_poll_at"):
            r.add(
                "modem_poll_last_success_timestamp_seconds", base,
                int(state["last_poll_at"]), "gauge",
                "Epoch of the last poll cycle attempt.",
            )

        info = store.get_device_info(instance_id) or {}
        signal = signal or {}
        r.add(
            "modem_device_info",
            {
                "instance": instance_id,
                "brand": poller.adapter.slug,
                "model": info.get("model") or "",
                "firmware": info.get("firmware") or "",
                "network_type": signal.get("network_type") or "",
                "plmn": signal.get("plmn") or "",
                "band": signal.get("band") or "",
                "cell_id": signal.get("cell_id") or "",
            },
            1, "gauge", "Static device descriptor (latest known values).",
        )

        sent = store.command_counts(instance_id, "sms_send", "success")
        r.add("modem_sms_sent_total", base, sent, "counter",
              "SMS send commands completed successfully.")

        for status, count in sorted(store.ussd_status_counts(instance_id).items()):
            mapped = {"success": "success", "timeout": "timeout", "error": "error"}.get(status)
            if mapped and count:
                r.add(
                    "modem_ussd_runs_total",
                    {"instance": instance_id, "result": mapped},
                    count, "counter", "USSD runs by outcome.",
                )
        for status, count in sorted(store.stk_status_counts(instance_id).items()):
            if status in ("success", "timeout", "error", "blocked_cmdtype") and count:
                r.add(
                    "modem_stk_runs_total",
                    {"instance": instance_id, "result": status},
                    count, "counter", "SIM Toolkit scripted runs by outcome.",
                )

        if poller.error_counts:
            for error_class, count in sorted(poller.error_counts.items()):
                r.add(
                    "modem_poll_errors_total",
                    {"instance": instance_id, "class": error_class},
                    count, "counter", "Poll cycle errors by exception class name.",
                )
        else:
            # Zero baseline: an absent counter series renders as "No data"
            # in Grafana. class="none" holds the panel at a flat 0 while the
            # poller is healthy and disappears once real classes emit.
            r.add(
                "modem_poll_errors_total",
                {"instance": instance_id, "class": "none"},
                0, "counter", "Poll cycle errors by exception class name.",
            )

        if send_instance == instance_id:
            if queued:
                r.add(
                    "modem_webhook_alerts_total",
                    {"instance": instance_id, "status": "firing"},
                    queued, "counter", "Alertmanager firing alerts turned into SMS sends.",
                )
            if resolved:
                r.add(
                    "modem_webhook_alerts_total",
                    {"instance": instance_id, "status": "resolved"},
                    resolved, "counter", "Alertmanager resolved alerts (no SMS sent).",
                )

    backup_ts = _latest_backup_ts(backup_dir)
    if backup_ts:
        r.add(
            "modem_backup_last_success_timestamp_seconds", {"instance": ""},
            backup_ts, "gauge", "Epoch of the newest local archive snapshot.",
        )
    return "\n".join(r.lines) + "\n"
