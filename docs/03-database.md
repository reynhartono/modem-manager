# 03 — Database (schema intent)

SQLite, WAL mode, **local disk only**. This doc is the schema contract;
migrations-as-code arrive with the implementation phase that owns them.

## Tables

### `raw_captures`

The verbatim record of modem traffic — the archive's ground truth. One row
per captured HTTP exchange (deduped, see § Raw capture).

| Column | Type | Notes |
|---|---|---|
| `id` | INTEGER PK | |
| `instance_id` | TEXT | Owning modem instance |
| `endpoint` | TEXT | Path only, e.g. `sms/sms-list` (no host, no query secrets) |
| `method` | TEXT | `GET` \| `POST` |
| `request_body` | TEXT NULL | Verbatim body we sent (XML for HiLink POSTs); NULL for GETs |
| `response_body` | TEXT | Verbatim body the modem sent (XML or JSON as-is) |
| `http_status` | INTEGER | |
| `body_sha256` | TEXT | `sha256(endpoint\|request_body\|response_body)` — dedupe key |
| `captured_at` | INTEGER | UTC epoch seconds (first capture; dedupe keeps first) |

Unique: `(instance_id, body_sha256)`. Index: `(instance_id, captured_at)`.
Headers/cookies are **never** stored. Auth endpoints are never captured
(§ Raw capture).

### `messages`

| Column | Type | Notes |
|---|---|---|
| `id` | INTEGER PK | Archive-local surrogate |
| `instance_id` | TEXT | Configured modem instance |
| `modem_index` | TEXT | Brand-local index as last reported |
| `box` | TEXT | `inbox` \| `sent` \| `draft` |
| `phone` | TEXT | As reported (sender or recipient) |
| `content` | TEXT | Decoded text — the payload we exist to preserve |
| `content_hash` | TEXT | `sha256(instance_id\|box\|phone\|modem_date_raw\|content)` |
| `raw_capture_id` | INTEGER FK | Page capture containing this message |
| `raw_element` | TEXT | This message's byte-exact element slice from that capture (e.g. the `<Message>…</Message>` substring, unmodified) |
| `modem_date_raw` | TEXT | Verbatim modem timestamp |
| `modem_date_epoch` | INTEGER NULL | Parsed when possible |
| `read` | INTEGER 0/1 | Last seen on modem |
| `is_part`, `concat_ref`, `part_index`, `part_count` | multipart columns | Multipart bookkeeping, nullable |
| `present_on_modem` | INTEGER 0/1 | Flips off when a sync no longer lists it |
| `user_read_at` | INTEGER NULL | Our-UI read overlay; effective read = `user_read_at IS NOT NULL OR read=1`. Sync never clears it; survives modem deletion |
| `first_seen_at`, `last_seen_at` | INTEGER | UTC epoch seconds (archive authority) |
| `batch_id` | INTEGER FK NULL → `message_batches.id` | Message batch that **first archived** this row; re-seen upserts never restamp (see below) |

Modem copies are deleted only when cleanup is opted in
(`archive.modem_cleanup_after_archive` in config, applied to messages a
sync has just archived) or via the retroactive sweep endpoint; archive
rows themselves are never deleted by sync or cleanup.

`message_batches` (`id`, `instance_id`, `started_at`, `source`): one batch per
poller cycle *that found at least one new message*, spanning all boxes synced
in that cycle. Rows first archived in such a cycle carry its batch forever;
re-seen upserts never restamp, so a survivor/redelivered old message can
never jump into a newer batch. Cycles with
nothing new register no batch and leave stamps unchanged — no empty batch
rows. Pre-existing rows are backfilled
once to a per-instance `legacy-backfill` batch. Batch ids are *not* derived
from `raw_captures`: capture rows dedupe by body hash, so a refetched
identical page reuses its first capture id and cannot sequence batches.

Ordering everywhere (message list, thread history, conversation groups and
previews): `batch_id DESC`, then modem date (`modem_date_epoch`, else derived
from `modem_date_raw`) `DESC`, then `first_seen_at DESC`.

Unique: `(instance_id, content_hash)`. Indexes: `(instance_id, phone,
first_seen_at)`, `(instance_id, present_on_modem)`, `(first_seen_at)`.

Sync algorithm per poll: fetch count → if changed (or full-sync cadence),
page through inbox (+outbox per capability) → upsert by `content_hash`
(update `modem_index`, `read`, `last_seen_at`, `present_on_modem=1`,
`raw_capture_id`/`raw_element` to the latest capture) → rows for the
instance not seen this sync get `present_on_modem=0` (full syncs only).
Rows are never deleted by sync.

### `ussd_runs`

`id`, `instance_id`, `code`, `status`, `steps_json`, `final_text`,
`source`, `error_detail`, `started_at`, `finished_at`,
`capture_ids` (JSON list of `raw_captures` ids in exchange order:
send, get…, release). Index: `(instance_id, started_at)`.
Retention: same as messages (audit value).

### `stk_runs` / `stk_steps`

`stk_runs`: `id`, `instance_id`, `script_json`, `status`
(`pending|success|timeout|error|blocked_cmdtype`), `source`,
`error_detail`, `started_at`, `finished_at`.
`stk_steps`: `id`, `run_id` (FK), `seq`, `cmd_type` (int), `cmd_type_name`,
`cmd_index`, `text`, `items_json`, `response_sent_json`, `raw_capture_id`,
`ts`. Unique `(run_id, seq)`; index `(run_id, seq)`.
Retention: same as messages/USSD (audit value).

### `signal_samples`

`id`, `instance_id`, `ts`, `rsrp_dbm`, `rsrq_db`, `sinr_db`, `rssi_dbm`,
`signal_bars`, `network_type`, `band`, `cell_id`, `pci`, `plmn`, `operator`,
`raw_capture_id`, `status_capture_id` (nullable; set when
`monitoring/status` was fetched in the same cycle)
(all nullable except ids/ts). Short-window buffer for API `/status`
history and backup continuity; Prometheus is the long-term store.
Retention default: prune samples older than 30 days (configurable; messages
and USSD runs are **not** pruned by this rule). Captures are **not** pruned
with samples — they are append-only ground truth (§ Raw capture).

### `traffic_stats`

`instance_id`, `period_start`, `up_bytes`, `down_bytes`, `total_bytes`,
`session_up_bytes`, `session_down_bytes`, `rate_up_bps`, `rate_down_bps`
(live counters/rates from `traffic_statistics`),
`session_connect_seconds`, `total_connect_seconds` (live connect uptimes),
`captured_at`, `raw_capture_id` (latest capture; earlier captures remain in
`raw_captures`). One row per (instance, period) updated in place
with the latest cumulative counters — deltas are computed at query time.

### `device_state`

One row per instance: `instance_id`, `state_json`, `updated_at`. Latest
adapter snapshot (SIM lock, notifications, serving network, antenna,
SMSC, modem-clock TZ derivation) replaced on every status poll.

### `contacts`

`instance_id`, `number`, `name`, `updated_at`; PK `(instance_id, number)`.
Phonebook snapshot replaced wholesale on each refresh (hourly / poll-now).

### `audit_events`

`id`, `ts`, `instance_id`, `actor`, `action`, `target`, `result`,
`detail`. Append-only. No message bodies, no secrets, ever.

### `sync_state`

One row per instance: `instance_id`, `last_poll_at`, `last_full_sync_at`,
`last_count_json`, `consecutive_errors`, `last_error_class`,
`last_error_detail` (shape/programming error text only, e.g.
`AttributeError: ...`; transport/modem errors stay class-only). Drives poller
scheduling and the `modem_up` metric.

## Rules

- WAL mode; `synchronous=NORMAL` is acceptable for this workload, backups
  use `VACUUM INTO` for a consistent snapshot (never file-copy a live DB).
- All writes go through the owning poller/store; API handlers read via the
  store read path. SQLite handles the rest (single-writer is fine at this
  volume: SMS + 60 s status samples).
- Schema changes are forward-only migrations appended to a list, mirroring
  the append-only migration style used by comparable stdlib projects.
- Message/USSD retention default: **keep forever** in the archive; storage
  growth is KB–MB/year. Pruning, if ever enabled, is an explicit config
  with a dry-run count first — never tied to modem cleanup. `raw_captures`
  are append-only and deduped; they are included in every backup.

## Raw capture (verbatim modem bytes)

Stored raw is **the modem's own bytes**, not any client library's format.
Library-parsed dicts are mapping input only and are never stored.

Mechanism (adapter-side, no library fork — see `docs/02-adapters.md`): the
adapter constructs the client with a caller-supplied `requests.Session`
bearing a response hook. The hook records method, endpoint path, request
body, response body, and HTTP status for data endpoints, and hands the
capture to the poller, which stores it (deduped by `body_sha256` — an
identical page re-fetched by a later poll reuses the existing capture row).
Single-threaded poller confinement makes capture↔parsed-result correlation
FIFO-safe.

Exclusions (never captured, never stored): login/session/token/CSRF
discovery endpoints, the index HTML, and all headers/cookies. Capture is
allowlisted by subsystem (`sms/`, `ussd/`, `stk/`, `device/`, `monitoring/`,
`net/`, `pb/`) rather than denylisted, so new auth-ish endpoints fail
closed.

Canonical columns are derived by parsing captures at ingest and can be
recomputed/backfilled offline by re-parsing them — decode or mapping fixes
never require re-reading the modem (whose copy may be gone).

### What the captures contain (Huawei HiLink examples)

Values are synthetic; bytes are shown as the modem sends them.

`sms/sms-list` POST → one capture whose `response_body` is the whole page:

```xml
<?xml version="1.0" encoding="UTF-8"?>
<response><Count>1</Count><Messages><Message><Index>40001</Index><Smstat>0</Smstat><Phone>+<number></Phone><Content><text></Content><Date>26/01/03,10:30:00+08</Date><Sca>+<service-centre></Sca><SaveType>1</SaveType><Priority>0</Priority><SmsType>1</SmsType></Message></Messages></response>
```

Each message row links that capture and stores its byte-exact slice in
`raw_element` — the `<Message>…</Message>` substring above, unmodified
(`Smstat` 0=new/1=read, `SmsType` 1=single/2=multipart, `SaveType` 0=local/
1=SIM — canonical columns may ignore some; the slice never does). Slicing
is by document order against the parsed list; if a brand returns JSON, the
slice is that message's verbatim JSON object text (per-adapter extraction,
documented at spike time).

`device/signal` GET → capture body is the whole signal response, e.g.
`<response><rsrp>-92</rsrp><rsrq>-12</rsrq><rssi>-65</rssi><sinr>14</sinr><signalbar>4</signalbar>…</response>`
(field casing as firmware sends it; recorded at spike).

`monitoring/traffic-statistics` GET → capture body verbatim (current/total
counters under firmware names); `traffic_stats.raw_capture_id` points at
the latest, earlier captures remain as history.

`ussd/send`, `ussd/get`, `ussd/release` → one capture per exchange:
`request_body` is the XML we sent, `response_body` the modem's verbatim
reply. The run's `capture_ids` lists them in order.

`stk-get-main`/`stk-get-sub` → one capture per step (request = our terminal
response package, response = the proactive command verbatim);
`stk_steps.raw_capture_id` links it.

Size: deduped pages + small bodies — still negligible (KB–MB/year).
Classification: same as `content` (may contain phone numbers and message
text). Backups include captures by design; logs never print bodies at INFO.
