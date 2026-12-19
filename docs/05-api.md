# 05 — API contract

Base: `http://<host>:<port>` (operator-chosen, LAN-only). JSON everywhere
except `/metrics`. All endpoints except `/health` and `/metrics` require
`Authorization: Bearer <API_TOKEN>`.

## Endpoints

### System

- `GET /health` — `{status, modems: [{id, up, last_poll_at, last_error}]}`.
  No auth (no content), or token-gated if the operator prefers; default open
  on LAN only.
- `GET /metrics` — Prometheus exposition (`docs/06-metrics-grafana.md`).
- `GET /modems` — configured instances: `{id, brand, model, firmware,
  capabilities {...}, up, last_poll_at}`. No credentials, ever.
- Web UI (same origin, `GET /`) — the replacement modem UI: dashboard,
  messages, USSD console, STK browser (see `docs/04-architecture.md`
  § Web UI). Browser login exchanges the API token for an httpOnly
  session cookie; API clients keep using `Authorization: Bearer`. The UI
  talks only to this API — never to a modem directly.

### Messages (archive-backed)

- `GET /messages?instance=&phone=&box=&q=&since=&until=&limit=&offset=`
  — search the **archive** (not the modem). `q` substring-matches content.
  Response: `{total, messages: [...]}` with canonical fields (`id`,
  `instance_id`, `box`, `phone`, `content`, `modem_date`, `read`,
  `present_on_modem`, `first_seen_at`, `batch_id`). Ordered by message batch
  (latest batch first), then modem date.
- `GET /messages/{id}` — one archived message. `?raw=true` additionally
  returns the verbatim capture body and this message's element slice
  (excluded from list responses by default — size).
- `GET /conversations?instance=&phone=&q=&limit=&offset=` — archive grouped by
  (instance, peer number), latest batch first then modem date:
  `{instance_id, phone, count, unread, last_at, last_modem_at, last_preview}` (preview truncated server-side).
  The response also carries a top-level `unread_total` (effective unread
  across all matching conversations) for badges.
  `unread` is the *effective* count: modem-unread minus rows carrying the
  our-UI overlay (`user_read_at`). `POST /conversations/read`
  `{instance, phone, up_to_message_id?}` sets that overlay (bounded to
  `id <= up_to_message_id` when given, so arrivals after a thread was
  opened stay unread until the conversation is re-opened); message
  objects expose `read` (effective), `modem_read` (modem flag), and
  `read_at` (overlay timestamp).

### Send / modem actions (queued to the owning poller)

- `POST /sms/send` `{instance, to: [numbers] | number, message,
  idempotency_key?}` → `202 {command_id, instance}`; result lands in audit
  + sent-box archive on next sync. Repeat `idempotency_key` returns the
  original `command_id` without re-sending. Rate-spacing enforced per
  instance (config). Capability-gated.
- `POST /ussd` `{instance, code}` → `202 {run_id}`; poll
  `GET /ussd/{run_id}` for `{status, steps, final_text}`. One active dialog
  per instance; concurrent requests queue or 409 (config default: queue).
  Capability-gated (`501` when the adapter has no USSD).
- `POST /messages/{id}/delete-modem-copy` — deletes the **modem** copy only;
  archive row remains (`present_on_modem=false`). Explicit by design; there
  is no archive-delete endpoint in v1.
- `POST /modems/poll-now` — enqueues an immediate status + sms-check +
  full sync on every enabled poller (`{commands: [{instance_id,
  command_id}]}`); the Messages refresh button uses this.
- `GET /modems` includes `device_state`: the latest adapter snapshot
  (device identity with IMEI/IMSI/ICCID masked, SIM/PIN-lock state,
  SMS-storage-full flag, serving carrier/PLMN/RAT, antenna, SMSC,
  dataswitch/connection state, WiFi state + client count, firmware-update
  and last-send status, monthly-cap settings, modem-clock TZ offset +
  source), refreshed on every status poll.
- `GET /contacts?instance=` — phonebook snapshot
  `[{instance_id, number, name}]`, refreshed hourly and on poll-now;
  exact-number matches label conversations in the UI.
- `POST /modems/{instance}/cleanup` — retroactive sweep: deletes the modem
  copy of every archived message still present on that modem (`202
  {command_id}`; result carries `deleted`/`attempted`). Archive rows are
  never deleted. Going forward, `archive.modem_cleanup_after_archive: true`
  deletes each modem copy right after a sync archives it.
- `POST /stk/run` `{instance, script: [{action: "select", value: <index-or-text>},
  {action: "input", value: "<text>"}, {action: "back"}]}` → `202 {run_id}`.
  Executes one scripted SIM Toolkit traversal on the owning poller
  (serialized per instance). The runner answers only menu-select /
  input / display-ack; any other proactive command (SetupCall, SendSms,
  SendUssd, SendSs, LaunchBrowser, …) aborts the run as `blocked_cmdtype`
  with the transcript preserved. Operator-scripted only — v1 deliberately
  has no free-form interactive pass-through. Capability-gated (`501`).
- `GET /stk/{run_id}` — run + transcript steps `{seq, cmd_type, text, items,
  response_sent}` (`?raw=true` adds per-step verbatim capture bodies, like messages).
- `GET /stk?instance=&limit=` — recent runs (id/status/times; detail above).

### Webhooks (inbound)

- `POST /webhooks/alertmanager` — Prometheus Alertmanager payload
  (`{alerts: [{labels, annotations, status}]}`) → sends each firing alert as
  SMS via the configured instance(s) using a template
  (`{{ labels.alertname }}: {{ annotations.summary }}`). Bearer token =
  the API token (or a dedicated webhook token env, if configured).
  **Loop guard:** alerts about this service's own `modem_up` still send —
  that is the point of out-of-band alerting — but template dedupe uses
  Alertmanager's own firing/resolved transitions; resolved alerts send
  nothing by default.

### Outbound push (not implemented)

No outbound webhook on new SMS exists (see Q6 in `docs/10`): the
placeholder env vars were removed from `.env.example`. The inbound
Alertmanager webhook above is the only webhook path in v1.

## Errors

```json
{ "error": {"code": "not_supported", "message": "Adapter 'zte' does not support USSD", "instance": "modem-2"} }
```

| HTTP | `code` | Meaning |
|---|---|---|
| 401 | `unauthorized` | Missing/bad Bearer token |
| 404 | `not_found` | Unknown instance/message/run id |
| 409 | `conflict` | e.g. USSD dialog busy (when not queueing) |
| 501 | `not_supported` | Adapter capability absent |
| 502 | `modem_unreachable` | Instance down; send/USSD cannot be queued |
| 503 | `starting` | Poller not yet done first sync after boot |

Error messages never contain credentials, tokens, or message bodies.
Request validation errors list the offending field names only.

## Examples (placeholders)

```bash
# send
curl -s -X POST http://<host>:8090/sms/send \
  -H "Authorization: Bearer $API_TOKEN" -H 'Content-Type: application/json' \
  -d '{"instance":"modem-1","to":"+<number>","message":"hello","idempotency_key":"deploy-42"}'

# search archive
curl -s "http://<host>:8090/messages?instance=modem-1&q=code&limit=20" \
  -H "Authorization: Bearer $API_TOKEN"

# USSD balance-style check (code is operator-supplied; no presets shipped)
curl -s -X POST http://<host>:8090/ussd \
  -H "Authorization: Bearer $API_TOKEN" -H 'Content-Type: application/json' \
  -d '{"instance":"modem-1","code":"*<code>#"}'
```
