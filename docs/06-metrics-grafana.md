# 06 — Metrics & Grafana

Prometheus exposition at `GET /metrics`, rendered from poller caches and
store counters. Scrapes never touch the modem. Prefix is vendor-neutral
(`modem_`); brand/model are labels, values are plain numbers.

## Metrics

Gauges (current poller cache; absent fields are omitted, never zero-filled):

| Metric | Labels | Notes |
|---|---|---|
| `modem_up` | `instance` | 1 when last poll cycle succeeded (any part), else 0 |
| `modem_signal_rsrp_dbm`, `modem_signal_rsrq_db`, `modem_signal_sinr_db`, `modem_signal_rssi_dbm` | `instance` | Emitted per reported field |
| `modem_signal_bars` | `instance` | As reported (0–5 typical) |
| `modem_sms_unread` | `instance` | Unread inbox count on modem |
| `modem_sms_inbox_on_modem` | `instance` | Modem inbox count |
| `modem_sms_archived` | `instance`, `box` | Archive row counts |
| `modem_month_bytes` | `instance`, `direction` (`up\|down\|total`) | Current-period cumulative counters as reported; resets at modem period rollover — graph with reset awareness |
| `modem_storage_used_ratio` | `instance` | Only when adapter exposes capacity |
| `modem_poll_last_success_timestamp_seconds` | `instance` | Staleness alerting |
| `modem_backup_last_success_timestamp_seconds` | `instance` (or empty) | From backup job (`07-backup-and-ops.md`) |

Info-style:

| Metric | Labels | Notes |
|---|---|---|
| `modem_device_info` | `instance`, `brand`, `model`, `firmware`, `network_type`, `plmn`, `band`, `cell_id` | Value 1; label values are whatever the last poll reported. `cell_id`/`band` churn makes this a poor join key — panels should prefer `instance` |

Counters:

| Metric | Labels | Notes |
|---|---|---|
| `modem_sms_sent_total` | `instance` | Successful modem-accepted sends |
| `modem_sms_received_total` | `instance` | Newly archived inbox messages |
| `modem_ussd_runs_total` | `instance`, `result` | `success\|timeout\|error` |
| `modem_stk_runs_total` | `instance`, `result` | `success\|timeout\|error\|blocked_cmdtype` |
| `modem_poll_errors_total` | `instance`, `class` | Error class from `docs/02-adapters.md`, no free-text labels; healthy pollers emit `class="none" 0` so panels show 0, not "No data" |
| `modem_webhook_alerts_total` | `instance`, `status` | Alertmanager→SMS sends (`firing\|resolved`) |

**No phone-number labels, ever** (cardinality + privacy). Conversation-level
analysis belongs in archive queries (`docs/05-api.md`), not metrics.

## Dashboard (planned deliverable, Phase 4)

Stat panels: up/down, network type + PLMN, signal bars, unread SMS,
storage ratio, last poll, last backup. Time-series panels: RSRP/RSRQ/SINR
history, month bytes by direction, archived vs on-modem counts, poll errors
rate, sends/USSD rate. One dashboard JSON in this repo (`dashboards/`),
provisioned/copied into the operator's Grafana by their IaC — this repo
does not own the operator's Grafana.

## Alert rules (planned deliverable, Phase 4)

Example thresholds (operator-tunable, shipped as examples):

- `ModemDown`: `modem_up == 0` for 2m → critical (this is the LTE path's
  own dead-man's switch; route via the normal alert pipeline)
- `ModemWeakSignal`: `modem_signal_rsrp_dbm < -115` for 15m → warning
- `ModemPollStale`: `time() - modem_poll_last_success_timestamp_seconds > 600` → warning
- `ModemSmsStorageHigh`: `modem_storage_used_ratio > 0.85` for 1h → warning
  (SIM/modem SMS storage fills silently; incoming SMS then stop)
- `ModemBackupStale`: `time() - modem_backup_last_success_timestamp_seconds > 129600` (36h) → warning

Wiring (scrape job, dashboard provisioning, rule files) into the operator's
monitoring stack is a Phase 4 deployment task done in the operator's IaC —
this repo ships the metric contract + example dashboard/rules only.
