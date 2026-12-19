# modem-manager

Vendor-agnostic LTE modem tooling built around four jobs:

1. **Archive SMS durably** — poll every configured modem/router, copy inbox +
   sent messages into our own SQLite archive, back it up off-host nightly.
   The archive survives SIM/modem storage being wiped or the modem replaced.
2. **Programmable API** — a small token-authenticated REST API to send SMS,
   run USSD codes, and query the archive/status. Scripts, automations, and
   Alertmanager can drive it.
3. **Replacement modem UI** — a small LAN web UI served by the app itself
   (dashboard, archived messages, send, USSD console, STK browser) that
   replaces the modem's stock interface for communications tasks. It is a
   client of the API above, never a second path to the modem.
4. **Grafana-stack citizen** — Prometheus exporter at `/metrics` (signal, traffic, SMS
   counts, poll health) plus a dashboard + alert-rule design that drops into
   an existing Prometheus/Grafana stack.

> **Status: Phases 1–5 implemented; deployed and in daily use on the
> operator's LAN.** Huawei HiLink (B310 class) is live-verified end to end:
> verbatim-raw archiving, REST API (send / interactive USSD / stateful STK),
> replacement web UI, Prometheus exporter + dashboard + alert rules, nightly
> snapshots, Dockerfile. ZTE is a registered skeleton pending a hardware
> spike. See `docs/09-roadmap.md` for per-phase findings. Remaining operator
> item: 7-day soak observation.

## Screenshots

Real UI against synthetic data (fictional modem, numbers, and identifiers).
Click a thumbnail for full size.

<table>
<tr>
<td align="center"><b>Dashboard</b><br><a href="docs/screenshots/dashboard.png"><img src="docs/screenshots/dashboard-thumb.png" width="440" alt="Dashboard"></a></td>
<td align="center"><b>Messages</b><br><a href="docs/screenshots/messages.png"><img src="docs/screenshots/messages-thumb.png" width="440" alt="Messages"></a></td>
</tr>
<tr>
<td align="center"><b>USSD console</b><br><a href="docs/screenshots/ussd.png"><img src="docs/screenshots/ussd-thumb.png" width="440" alt="USSD console"></a></td>
<td align="center"><b>SIM Toolkit</b><br><a href="docs/screenshots/stk.png"><img src="docs/screenshots/stk-thumb.png" width="440" alt="SIM Toolkit"></a></td>
</tr>
<tr>
<td colspan="2" align="center"><b>Status</b><br><a href="docs/screenshots/status.png"><img src="docs/screenshots/status-thumb.png" width="440" alt="Status"></a></td>
</tr>
</table>

## Why vendor-agnostic

One archive/API/exporter core, many modem brands behind a single adapter
contract: a brand registry + one abstract adapter interface + per-brand
capability flags. First target is Huawei HiLink (B310 class) via the mature
`huawei-lte-api` library; ZTE, Netgear, GL.iNet, and TP-Link adapters are
planned behind the same interface.

## Non-goals

- Not a public/hosted SMS gateway. LAN-only, single-operator.
- No public exposure of the API or any UI (messages contain OTPs/PII).
- No modem firmware modification, band locking, or AT-console features in v1.
- No router-admin clone: Wi-Fi settings, PIN management, firmware, and
  reboot stay in the modem's stock UI. Our UI covers communications
  (SMS/USSD/STK/status) only.
- No second poller/session owner per modem (see invariants in `AGENTS.md`).

## Docs map

| Doc | Contents |
|---|---|
| `docs/00-glossary.md` | Terms |
| `docs/01-domain.md` | Objects, lifecycles, rules |
| `docs/02-adapters.md` | Vendor-agnostic adapter contract + brand matrix |
| `docs/03-database.md` | SQLite schema intent, dedupe, backup |
| `docs/04-architecture.md` | Components, session ownership, config/secrets |
| `docs/05-api.md` | REST contract |
| `docs/06-metrics-grafana.md` | Metrics, dashboard, alert rules |
| `docs/07-backup-and-ops.md` | Backup/restore, logging, operations |
| `docs/08-repo-structure.md` | Current repo layout |
| `docs/09-roadmap.md` | Phases |
| `docs/10-decisions-and-questions.md` | Locked defaults + open questions |

## Stack

- Python 3.11+, FastAPI for API + metrics + web UI (single-page, vanilla
  JS against the REST API; no frontend build step), `prometheus-client`
- [`huawei-lte-api`](https://github.com/Salamek/huawei-lte-api) for the Huawei HiLink adapter
- SQLite (WAL) on local disk for the archive
- Single container, deployed LAN-only by the operator (real hostnames/ports
  live outside this repo — see `AGENTS.md`)

No third-party code is copied here except the vendored Lucide icon set
(`ui/lucide.min.js`, ISC — see its header).

MIT-licensed (see `LICENSE`). Deployment remains LAN-only, single-operator
by design.
