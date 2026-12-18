# 01 — Domain

## Objects

### ModemInstance (config, not a DB entity)

One row in config: `id`, adapter slug (`brand`), base URL, credentials
reference (env var names), enabled flag, per-instance poll overrides.
Instances are the tenant boundary: every archived row and every metric
carries `instance_id`.

### Message (canonical, archived)

| Field | Notes |
|---|---|
| `instance_id` | Owning modem instance |
| `modem_index` | Modem-local message id/index as reported by the adapter (string; formats differ by brand) |
| `box` | `inbox` \| `sent` \| `draft` |
| `phone` | Peer number as reported (sender for inbox, recipient for sent) |
| `content` | Decoded text. Adapters must decode UCS2/PDU-ish payloads to text before returning; the modem's verbatim bytes are preserved in captures (below) so any decode can be redone offline |
| `modem_date` | Timestamp as reported by the modem (may be device-local; naive is OK, store as-is + `raw_date`) |
| `read` | Read flag as last seen on the modem |
| `content_hash` | SHA-256 over `instance_id\|box\|phone\|modem_date\|content` — dedupe key (see `03-database.md`) |
| `raw_capture_id` + `raw_element` | Verbatim capture containing this message + this message's byte-exact element slice from it (see `03-database.md`). Always populated; unknown brand fields survive in the slice even when canonical mapping ignores them |
| `first_seen_at` / `last_seen_at` | Archive bookkeeping (UTC epoch seconds) |
| `present_on_modem` | True last time a sync saw it; flips false when the modem copy disappears. **Row is never deleted from the archive.** |

Multipart (long) SMS: adapters that return concatenated parts already
reassembled are preferred. If a brand only exposes parts, the adapter returns
assembly fields (`concat_ref`, `part_index`, `part_count`) and the poller
stores parts as separate rows flagged `is_part=true` until assembled — v1
default is to store parts separately; reassembly is a poller enhancement,
never a reason to drop content. (Locked default, D-questions Q5.)

### UssdRun

| Field | Notes |
|---|---|
| `instance_id`, `code` | Code exactly as sent (e.g. balance-check codes; no presets shipped) |
| `status` | `pending` \| `success` \| `timeout` \| `error` \| `released` |
| `steps` | JSON list of dialog step texts in order |
| `final_text` | Last response text (may be `null` on timeout/error) |
| `started_at` / `finished_at` | UTC epoch seconds |
| `source` | `api` \| `alertmanager` \| `manual` (audit trail) |
| `capture_ids` | Ordered `raw_captures` ids for the send/get/release exchanges (verbatim request + response bodies) |

Some carriers/networks expose USSD only as an SMS-mediated dialog. Adapters
surface whatever their firmware supports; if USSD is unsupported the run is
recorded as `error` with the adapter's message — the audit trail still
records the attempt. Interactive multi-step continuation (reply to a menu,
Phase 3) runs as a session on the owning poller — send → step → reply… →
release within the carrier timeout; single-shot codes are the one-step
case (see `docs/05-api.md`, decision D9).

### StkRun / StkStep (scripted STK sessions; `supports_stk` adapters only)

One operator-scripted traversal of a SIM Toolkit menu tree.

- **StkRun**: `instance_id`, `script_json` (ordered operator steps:
  `select` by item index/text, `input` value, `back`), `status`
  (`pending` \| `success` \| `timeout` \| `error` \| `blocked_cmdtype`),
  `source` (`api` in v1), `error_detail`, `started_at`/`finished_at`.
  The transcript lives in steps + their captures; the run itself stores
  no modem payload.
- **StkStep** (one per proactive command): `run_id`, `seq`, `cmd_type`
  (int + name), `cmd_index`, `text`, `items_json` (menus), `response_sent`
  (selection/input/ack actually sent back), `raw_capture_id`, `ts`.

Lifecycle: queued to the owning poller (serialized — one STK session per
instance, like USSD) → enter main menu → per step: `SetupMenu`/`SelItem`
consume the next script `select`; `GetInkey`/`GetInput` consume the next
script `input`; `DisplayText` is acked; `EndSession` finalizes `success`.
Any other CmdType (`SetupCall`, `SendSs`, `SendSms`, `SendUssd`,
`LaunchBrowser`, `PlayTone`, `Refresh`, …) records the step raw and aborts
the run as `blocked_cmdtype` — the runner never confirms SIM-initiated
calls/SMS/USSD/browser actions on the operator's behalf. Script exhausted
while a menu continues → abort `error` (`script_incomplete`), never guess.
Modem-side idle timeout (`stk-query` reports timeout) → `timeout`, partial
transcript kept. Unsolicited proactive commands outside a run are out of
scope in v1.

### SignalSample (time series, feeds metrics)

`instance_id`, `ts`, plus nullable gauges: `rsrp_dbm`, `rsrq_db`, `sinr_db`,
`rssi_dbm`, `signal_bars`, `network_type` (e.g. `LTE`), `band`, `cell_id`,
`plmn`, `operator`. Nulls are normal — brands expose different subsets.
Samples are written by the poller at status-poll cadence and retained per
`03-database.md`; Prometheus remains the long-term TSDB, samples in SQLite
are a short-window buffer + backup. Each sample links the verbatim signal
capture (`raw_capture_id`, plus `status_capture_id` when `monitoring/status`
was fetched in the same cycle).

### TrafficStat

Monthly/device counters as reported: `instance_id`, `period_start`,
`bytes_up`, `bytes_down`, `bytes_total` where available. Huawei monthly
statistics reset on a modem-side start date — store raw cumulative counters
with their period keys, never invent deltas.

### AuditEvent

Append-only: `ts`, `instance_id`, `actor` (`api`, `alertmanager`, `poller`,
`operator`), `action` (`sms.send`, `sms.delete_modem_copy`, `ussd.run`,
`config.reload`, …), `target` (phone/message id/code — phone numbers are
operational data the operator already stores in the archive; still never
log bodies), `result` (`ok` \| `error: <class>`), `detail` (short, no bodies).

## Lifecycles

### Message lifecycle

1. **Discovered** — poller sees it in a sync (new `content_hash` or new
   `modem_index` for the instance).
2. **Archived** — inserted/updated in SQLite. This is the durability point.
3. **Modem copy removed (optional)** — if `modem_cleanup_after_archive` is
   enabled, poller deletes the modem copy. Default off. Archive row stays,
   `present_on_modem=false`. (There is no mark-read step: adapters do not
   support marking modem copies read; read state is our `user_read_at`
   overlay merged with the modem flag.)
4. **Swept** — a later sync no longer lists it: `present_on_modem=false`.
   Nothing else changes.

### Send lifecycle

API request → audit `sms.send` started → adapter `send_sms` (rate-spaced per
instance) → modem accepts → sent-box sync picks it up on next poll and it
enters the archive like any sent message. If the modem never lists it, the
audit row with `result=error` is the record (no delivery reports exist on
HiLink-class APIs; "OK" means modem accepted).

### USSD lifecycle

API/alertmanager request → run row `pending` → adapter sends code → poller
polls status/result within the session timeout → run row finalized
(`success`/`timeout`/`error`) → adapter releases the dialog. Concurrent
USSD runs on one instance are serialized (one dialog at a time per modem).

## Rules

- Archive first, everything else second. If archiving fails, the poller
  retries next cycle; it must not mark-read or delete modem copies.
- Dedupe by `content_hash`; `modem_index` alone is not stable across brands
  or firmware resets. On hash collision with different `modem_index`, update
  the index, keep one row.
- Phone numbers are stored as reported; normalization (leading `+`, country
  prefix) is a query-time concern, never destructive on ingest.
- All timestamps from modems are stored verbatim (`modem_date_raw`) alongside a
  parsed epoch when parseable. Device clocks drift; archive ingest time is
  the ordering authority for `first_seen_at`.
- Raw-first: canonical fields are derived from verbatim modem captures at
  ingest. If a mapping/decode bug is found later, fix the mapping and
  backfill by re-parsing captures — the modem copy may already be gone, so
  captures are the only guaranteed source. Unknown brand fields survive in
  captures even when v1 canonical mapping ignores them.
