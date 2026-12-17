# 09 — Roadmap

Phases are explicit-start: nothing begins without an operator go-ahead.
Each phase ends with committed docs+code on `main` and a report of what was
verified live (never claim hardware-verified behavior from fake tests).

## Phase 0 — Docs (this scaffold)

- [x] Repo, `AGENTS.md` invariants, numbered docs `00`–`10`
- [x] Adapter contract + brand matrix, DB schema intent, API + metrics contracts
- [x] Backup/restore design, decisions with defaults

## Phase 1 — Huawei adapter spike (read-only)

- Package skeleton (`src/`), fake adapter + contract tests
- `adapters/huawei.py` against `huawei-lte-api`: `check_health`,
  `get_status`, `get_sms_count`, `get_inbox/outbox` (decode verified)
- Capture hook verified live: stored bodies byte-identical to modem
  responses, per-message slices pair with parsed order, auth endpoints/
  headers absent, identical bodies deduped
- **Live read-only probe** on the operator's B310-class modem: credentials
  only via host env file (never git/chat); read endpoints only — no send,
  no USSD, no delete. Verify every capability flag in `docs/02` for this
  firmware; correct the matrix from evidence.
- Exit: probe output sane (signal/status/counts parse), session-expiry
  relogin path exercised once deliberately, zero secrets in logs. If the
  unit reports `stk_enabled`, fetch the STK main menu only (enter, list
  items, back out — no selection/input) and verify CmdType handling against
  `docs/02` § SIM Toolkit before setting `supports_stk`.

## Phase 2 — Archive poller + backup

- Poller loop, command queue skeleton, SQLite store + migrations
- Sync/dedupe per `docs/03`; `sync_state`; mark-read/cleanup remain off
- Read-only web UI v0: dashboard (status/signal) + archive message
  browser/search (served by the app; API client only — see `docs/04`)
- Nightly `VACUUM INTO` snapshot + checksum + off-host copy (target set by
  operator at deploy time); restore drill passes against a temp DB
- Exit: 7 days unattended archiving on the live modem, restore test green

## Phase 3 — Programmable API + web UI

- Token auth; `GET /modems`, `/messages` search, `/conversations`
- `POST /sms/send` (idempotency + rate spacing + audit)
- `POST /ussd` + `GET /ussd/{run_id}` interactive sessions (serialized per
  instance): `POST /ussd/{run_id}/reply` for menu steps within the carrier
  timeout; single-shot codes are the one-step case
- `POST /stk/run` scripted SIM Toolkit runs (Huawei; select/input/ack only,
  `blocked_cmdtype` safety abort, transcript archived) + `GET /stk/{run_id}`
- Web UI consoles: send compose, USSD console (live transcript + reply),
  STK browser (same blocked-command safety abort as scripted runs)
- `POST /webhooks/alertmanager` → SMS template send
- Live send/USSD only to operator-approved numbers/codes; audit rows verified
- Optional outbound new-SMS webhook (default off; Q6)

## Phase 4 — Grafana & packaging

- `/metrics` complete per `docs/06`; example dashboard JSON + alert rules
- Dockerfile + `docker-compose.example.yml`; resource caps sane for a
  shared always-on host
- Operator deployment wiring (their IaC, separate change): scrape job,
  dashboard provisioning, rules, backup target, restore drill schedule
- Exit: dashboard shows signal/traffic/archive panels from live data;
  `ModemDown` rule fires in a controlled test

## Phase 5 — More brands / optional extras

- ZTE adapter spike first (largest reference base), then others per
  operator hardware availability — each gated by its own live read-only
  probe and capability-matrix update
- Multipart reassembly in poller if a brand requires it (Q5)
- UI polish driven by actual use (core communications UI ships in Phases 2–3)

## Explicitly not in the roadmap

- Public/internet exposure, multi-user accounts, public SMS gateway features
- Modem firmware flashing, band locking, AT console
- Deleting archive rows (no archive-delete API in v1)
