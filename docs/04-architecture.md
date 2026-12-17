# 04 — Architecture

Single process, single container (planned). One poller **per modem instance**
thread; everything else is served from poller-owned state.

```text
                    ┌─────────────────────────────┐
  browser (UI) ───▶ │ REST API (token auth)       │
  scripts / HA ───▶ │                             │──┐
  Alertmanager ───▶ │  ├─ POST /sms/send          │  │ command queue
                    │  ├─ POST /ussd              │  ▼
                    │  └─ POST /webhooks/alertmgr │ ┌──────────────────────┐
                    │                             │ │ Poller (per modem)   │
  Prometheus ─────▶ │  ├─ GET /metrics            │ │  owns adapter+session│
                    │  └─ GET /health             │ │  ├─ poll sms/status  │
                    │                             │ │  ├─ execute queued   │
  Archive reads ──▶ │  └─ GET /messages, /status  │ │  │  sends/USSD       │
                    └──────────────┬──────────────┘ │  └─ write archive    │
                                   │                └──────────┬───────────┘
                                   ▼                           ▼
                          SQLite archive (local)      ModemAdapter (brand)
                          WAL; VACUUM INTO backups    HiLink / goform / …
```

## Component responsibilities

- **Poller (per instance):** owns the adapter instance and modem session.
  Loops: `sms-count` check → paged sync on change/full-sync cadence;
  status/signal/traffic sample; process queued commands (send/USSD/delete)
  serially with rate spacing; relogin with backoff on `SessionExpiredError`.
  Writes archive, verbatim captures (`raw_captures`), + sync_state. Publishes latest status into shared cache
  for API/metrics. Optional new-SMS webhook push after archive commit.
- **Store:** the only writer to SQLite is the poller path (via store
  helpers); API reads use short-lived read connections. Store owns
  migrations, upserts by `content_hash`, snapshot backup (`VACUUM INTO`).
- **API:** transport only. Validates token + input, enqueues commands to
  the owning poller, serves archive queries and cached status. Never calls
  adapters directly (invariant 2, `AGENTS.md`).
- **Web UI:** static single-page app served by the API process at `/`
  (vanilla JS + minimal CSS, no build step). It consumes only this REST
  API (browser login: API token → httpOnly session cookie) — it never
  talks to a modem, holds modem credentials, or bypasses the poller
  queue. Pages: dashboard, messages (archive search/threading/send),
  USSD console, STK browser, instance status. LAN-only, same token auth
  as the API (decision D14).
- **Metrics:** rendered from poller cache + store counters into Prometheus
  exposition format (`docs/06-metrics-grafana.md`). Scrapes never trigger
  modem traffic.

## Config & secrets

Two layers, both gitignored when filled (examples committed):

- `config.yaml` — structure: instances (id, brand, URL **env var name**,
  username/password **env var names**), poll intervals, archive/backup
  toggles. Shape: see `config.example.yaml`.
- Env file (`secrets.env`-style, mode 600 on host) — actual URLs,
  usernames, passwords, API token. Adapter constructors receive resolved
  values; config objects never print them.

Per-instance overrides beat global poll defaults. Unknown brands, missing
env refs, or a missing API token are startup-fatal with a clear message
(fail closed, like comparable gateways refuse to start without auth).

## Deployment shape (planned, Phase 4+)

- One container on the operator's always-on LAN host, DB on a local
  persistent volume, container recreated by the operator's usual stack
  tooling. **Real hostnames, ports, and stack wiring live in the operator's
  IaC repo, not here** — this repo ships `docker-compose.example.yml` with
  placeholders only.
- LAN/VLAN reachability: the host must route to each modem's management
  network. Placement is an operator decision documented at deploy time.
- Reverse-proxy exposure: none by default. The web UI is LAN-only behind
  the operator's existing authenticated LAN proxy if proxied at all —
  never public (messages contain OTPs/PII).

## Failure behavior

| Failure | Behavior |
|---|---|
| Modem unreachable | Instance down (`modem_up=0`), archive intact, API reads still serve history, sends queue-fail with clear error |
| Session expiry storm | Backoff login (cap 5 min); `modem_poll_errors_total` climbs; alert rule fires |
| DB write error | Poller stops syncing that cycle, keeps modem copies untouched, logs class only |
| API process restart | Pollers re-login once, resume from `sync_state` + count diff; max one missed-poll gap, no message loss (modem still holds copies) |
| Backup copy failure | Snapshot still written locally; failure logged + metric; next night retries. Local snapshots retention-bounded so disk cannot fill |
