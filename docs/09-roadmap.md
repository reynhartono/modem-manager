# 09 — Roadmap

Phases are explicit-start: nothing begins without an operator go-ahead.
Each phase ends with committed docs+code on `main` and a report of what was
verified live (never claim hardware-verified behavior from fake tests).

**Current state:** Phases 0–5 implemented; maintenance phase (small
documented changes). Deploy wiring is complete on the operator's LAN; a
7-day soak observation remains outstanding.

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

### Phase 1 spike findings (live, read-only probe)

- Unit is B310-class as expected; library login (RSA + rotating tokens)
  works, and a deliberate logout → next-call relogin succeeded.
- `device/signal` values carry units (e.g. dBm/dB suffixes) — the adapter
  extracts the numeric prefix. `cell_id` is present; bars come from
  `monitoring/status` (`SignalIcon`), not the signal payload.
  PLMN/operator/band are not exposed by this firmware (stay null).
- `CurrentNetworkType` is a numeric code (observed on LTE) — stored raw
  for now; code→name mapping deferred.
- `sms-count` sent counter is `LocalOutbox` (not `LocalSent`).
- Message `Date` is naive device-local `YYYY-MM-DD HH:MM:SS` — raw stamp
  preserved verbatim, `modem_date_epoch` stays null (no tz guessing).
- Verbatim capture hook verified live: `raw_captures` bodies byte-match
  what the library parses, and per-message `<Message>` slices aligned
  1:1 with parsed rows (full first page + sent box).
- STK is enabled on the unit (`config.enable=1`, `page_size=9`); fetching
  the main menu only (stk.js init payload: `MenuLevel=255, PageIndex=1`)
  returned a SetupMenu command. No selection/input was sent.
- Probe output contained no credentials, phone numbers, or message
  content — metadata and hashes only.

## Phase 2 — Archive poller + backup

- Poller loop, command queue skeleton, SQLite store + migrations
- Sync/dedupe per `docs/03`; `sync_state`; mark-read/cleanup remain off
- Read-only web UI v0: dashboard (status/signal) + archive message
  browser/search (served by the app; API client only — see `docs/04`)
- Nightly `VACUUM INTO` snapshot + checksum + off-host copy (target set by
  operator at deploy time); restore drill passes against a temp DB
- Exit: 7 days unattended archiving on the live modem, restore test green

### Phase 2 findings (live cycles + drill)

- First live full cycle archived the whole modem inbox/sent boxes;
  a handful of exact duplicates (same phone/date/content) collapsed by
  the content-hash dedupe, as designed. A second cycle created zero
  new rows (idempotent against the live modem).
- Deduped captures stay small (one row per distinct page body +
  signal/status/health/traffic exchanges).
- Traffic: month counters live in `month_statistics`
  (`CurrentMonthUpload/Download`); adapter prefers them, falls back
  to `traffic-statistics` totals.
- Snapshot + restore drill green live: `VACUUM INTO` snapshot,
  sha256 manifest match, integrity ok, restored counts identical.
- Outstanding exit item: the 7-day unattended soak (operator-paced;
  poller loop + nightly snapshot job are the pieces it exercises).
  Read-only UI v0 ships with the Phase 3 app (same static UI; the
  dashboard/message pages are functional from that first deploy).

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

### Phase 4 findings (implemented; operator wiring pending)

- `/metrics` renders from store+poller state only (scrapes never touch
  the modem) and is covered by tests, including "no phones/content in
  labels". Dashboard JSON + alert rules parse-validated in tests.
- Docker image builds and smokes green (health/metrics/UI served;
  compose-style env_file without an in-image `.env` works).
- Remaining operator steps, not code: add the Prometheus scrape job +
  rules, import/provision the dashboard, and run the controlled
  `ModemDown` drill on the live stack.
- Later update: operator wiring completed on the live stack (Prometheus
  scrape job + rules loaded, dashboard provisioned). The controlled
  `ModemDown` drill was not separately run; freshness-based `modem_up=0`
  was observed live during a real poller outage.

## Phase 5 — More brands / optional extras

- ZTE adapter spike first (largest reference base), then others per
  operator hardware availability — each gated by its own live read-only
  probe and capability-matrix update
- Multipart reassembly in poller if a brand requires it (Q5)
- UI polish driven by actual use (core communications UI ships in Phases 2–3)

### Phase 5 findings so far (ZTE skeleton)

- UI: Design A (Ops Light) adopted from the revamp mock and implemented in
  the real UI — sidebar layout, conversations grouped by modem + number
  with paging/search and capped previews, thread-locked replies, paged
  thread history (latest first), and a USSD modem picker.

- ZTE is registered in the brand factory as a skeleton: all capabilities
  `False`, every operation raises `NotSupportedError` cleanly (tested).
  Blocker: no ZTE LTE/SMS hardware exists in the lab to spike — the LAN
  ZTE unit is an ONT without SMS — so no protocol behavior is guessed.
  Spike checklist lives in `adapters/zte.py`; capability flags get set
  only from a live read-only probe when hardware lands.
- UI polish shipped without usage data is limited to durability basics:
  paged message browsing (load-more) included; deeper polish waits for
  actual use, per the phase exit above.

## Explicitly not in the roadmap

- Public/internet exposure, multi-user accounts, public SMS gateway features
- Modem firmware flashing, band locking, AT console
- Deleting archive rows (no archive-delete API in v1)
