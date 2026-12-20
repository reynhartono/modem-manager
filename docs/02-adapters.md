# 02 — Adapters (vendor-agnostic contract)

The core (poller, archive, API, metrics) never mentions a brand. All brand
knowledge lives behind one adapter contract: a `ModemAdapter` ABC + brand
registry + `get_adapter(config)` factory, extended with USSD, signal
detail, and traffic capabilities that the archive/API/exporter goals require.

## Registry & factory

- `ADAPTERS: brand_slug -> adapter_class` (`huawei`, `zte`, `netgear`,
  `glinet`, `tplink`).
- `ADAPTER_META: brand_slug -> {label, needs_username, capabilities...}`
  shown to operators and used for capability gating.
- `get_adapter(instance_config) -> ModemAdapter` resolves the slug, passes
  `{url, username, password}` (secrets already resolved from env refs by
  core), and raises a clear error listing accepted slugs on typos.
- One adapter **instance per modem instance**, created and owned by that
  instance's poller. Adapters are not shared, not stateless utilities.

## Canonical types (adapters return these, never brand dicts)

**Message**: `index` (str), `box`, `phone`, `content` (decoded text),
`date_raw`, `date_epoch|None`, `read` (bool), optional `concat_ref`,
`part_index`, `part_count`, plus `raw` (see below).

**SmsCount**: `inbox`, `unread`, `sent`, `draft`, `local_max|None`
(storage capacity where the brand exposes it).

**SignalInfo**: `rsrp_dbm`, `rsrq_db`, `sinr_db`, `rssi_dbm`, `signal_bars`,
`network_type`, `band`, `cell_id`, `plmn`, `operator` — every field nullable;
adapters fill what their firmware exposes. Adapters canonicalize firmware
RAT/network codes to names (`LTE`, …) in `network_type` and
`device_state.rat`; unknown codes pass through raw — core, UI, and metrics
never map firmware codes themselves.

**TrafficInfo**: `up_bytes`, `down_bytes`, `total_bytes`, `period_start`,
plus raw extras preserved under `extra` (brand counters must not be dropped
silently, but core only depends on the named fields).

**DeviceInfo**: `model`, `serial|None`, `firmware`, `hardware` — cached at
startup and on config reload; shown in API/metrics labels. Serials are
labels, not secrets, but keep them out of public docs/examples.

**UssdResult**: `status` (`success|timeout|error`), `content|None`,
`steps` (list of dialog texts).

Every canonical object carries **`raw_capture`** references instead of a
payload copy: the verbatim HTTP exchange(s) behind it. Adapters MUST
construct the client with a caller-supplied `requests.Session` bearing a
capture hook (library constructors accept one) that records method,
endpoint, request body, response body, and status for data endpoints.
Auth/login/token/CSRF endpoints and non-API paths are excluded; headers
and cookies are never stored. The poller hands captures to the store
(deduped by body hash, `docs/03-database.md` § Raw capture); for paged
message lists the adapter also slices each message's byte-exact element
from the captured body (document order pairs with the parsed list).
Canonical mapping works from the library's parsed dicts — those dicts are
mapping input only and are **never** what we store. Stored raw is always
the modem's own bytes: unknown brand fields survive in captures even when
v1 mapping ignores them.

Wire capture is the **default**, verified feasible without forking:
huawei-lte-api's `Session`/`Connection` accept a caller-supplied
`requests.Session`, so the hook above sees the exact bytes the library
itself parses (xmltodict dicts, `<response>` wrapper stripped — used for
canonical mapping only). Poller-thread confinement keeps request/response
correlation FIFO-safe. Two library traps to avoid when mapping from those
dicts: archive messages from `get_sms_list` dicts, not
`get_messages()`/`Message.from_dict()` (the dataclass drops unmapped
fields and skips young multipart parts); and implement `ussd/release` +
the STK endpoints directly on the session (library wraps USSD
send/get/status only, and has only `config/stk/config.xml`).

## Adapter interface

Required (raise `NotSupportedError` if the firmware truly cannot):

- `send_sms(numbers: list[str], message: str) -> None`
- `get_inbox(page=1, per_page=50) -> Page` (`{messages, page, has_more}`)
- `get_outbox(page=1, per_page=50) -> Page`
- `get_sms_count() -> SmsCount`
- `delete_sms(index) -> None`
- `get_status() -> SignalInfo`
- `check_health() -> dict` (`{status: "ok", ...}`, raises when unreachable)

Optional capability groups (default implementation raises
`NotSupportedError`; adapters override when supported):

- `mark_read(index, read=True)`
- `get_traffic() -> TrafficInfo`
- `get_device_info() -> DeviceInfo`
- `list_contacts() -> list[{name, phone}]`
- USSD group: `ussd_send(code)`, `ussd_get() -> UssdResult`,
  `ussd_status() -> str`, `ussd_release()`
- STK group (Huawei HiLink): `run_stk(script) -> list[StkStep]` walking the
  `stk-get-main`/`stk-get-sub` state machine (§ SIM Toolkit below). Script
  steps are operator-supplied `select`/`input`/`back` actions only.

Optional helpers with working defaults in the base class: `close()` (no-op), `delete_sms_batch(indices)` (loop +
small sleep), `delete_outbox_all(on_progress)` built on the two above.

## Capabilities (declared by the class, checked by core)

`supports_inbox`, `supports_outbox`, `supports_draft`, `supports_mark_read`,
`supports_delete`, `supports_ussd`, `supports_stk`, `supports_contacts`,
`signal_fields: set[str]`, `traffic_fields: set[str]`, `needs_username`.

Core behavior is driven by capabilities, never by `brand == "huawei"` checks.
The poller logs unsupported operations once per instance and skips them;
the API maps them to HTTP 501 (see `05-api.md`).

## Errors

| Exception | Meaning | Poller reaction |
|---|---|---|
| `NotSupportedError` | Firmware/brand cannot do this | Disable that operation for the instance; log once |
| `SessionExpiredError` | Login/session/token invalidated | Relogin with exponential backoff (cap 5 min); never spin-loop logins |
| `ModemUnreachableError` | TCP/HTTP failure, timeout | Instance marked down; metrics `modem_up=0`; retry next cycle |
| `ModemError` | Other modem-side failure | Log (no bodies/secrets), count error metric, retry next cycle |

## Session ownership & concurrency (hard rule)

The adapter object is confined to its poller's thread. API-originated
operations (send SMS, USSD, delete modem copy) are **commands queued to the
poller**, executed serially on the adapter thread — adapters are never
called from request handlers. This guarantees: one login session, no
interleaved XML/token state, USSD dialogs never overlap polls on the same
modem. Send rate-spacing (`poll.send_spacing_seconds`) is enforced in the
poller queue.

## Brand matrix (target adapters)

| Slug | Brands/models (examples) | Transport | Client library plan | Notes |
|---|---|---|---|---|
| `huawei` | HiLink routers incl. B310s-22, B525, B535, E5186… | HTTP XML `/api/...` | [`huawei-lte-api`](https://github.com/Salamek/huawei-lte-api) | **Phase 1 target.** Login (RSA/SesTok variants) handled by library; endpoints verified against live B310 UI JS in design research. STK endpoints exist in this firmware UI (`stk-get-main`/`stk-get-sub`/`stk-query`, gated by module flag `stk_enabled`) — set `supports_stk` only after the Phase 1 spike verifies them live. Note: the library has no STK group yet, so the adapter implements these three endpoints directly |
| `zte` | MC801A, MF286/MF289 class | goform HTTP API | [`python-zte-mc801a`](https://github.com/nicjac/python-zte-mc801a) | Outbox/USSD support unverified — capability flags set at spike time |
| `netgear` | LB1120/LB2120, MR1100/MR2100 | HTTP API | [`eternalegypt`](https://github.com/amelchio/eternalegypt) | Outbox support unverified — capability set at spike time |
| `glinet` | X3000/X750/E750 class | HTTP API | [`python-glinet`](https://github.com/tomtana/python-glinet) | Outbox support unverified — capability set at spike time |
| `tplink` | MR6400/MR600/MR200 class | HTTP (C6U) API | [`tplinkrouterc6u`](https://github.com/AlexandrErohin/TP-Link-Archer-C6U) | Outbox support unverified — capability set at spike time |

Capability flags are set from verified firmware behavior at spike time, not
assumed from model numbers. No third-party code is copied in
Phase 0 (clean-room docs); implementation phases may depend on the public
client libraries listed above.

## SIM Toolkit (STK)

STK is **not** USSD: the application lives on the SIM card and drives the
terminal with proactive commands; the terminal answers with terminal
responses. Most modems expose this only over a serial AT path
(`AT^STSF` on Huawei modules, `+QSTK`/`+STKPCI` URCs on Quectel) — but
Huawei **HiLink routers expose it over HTTP**, verified in B310-class
firmware UI code (`stk.js`):

- `POST api/stk/stk-get-main` — enter/return to main menu; request carries
  the terminal-response package `{CmdType, CmdIndex, Result, DataType,
  Data, MenuLevel, PageIndex, ReadCount, IsJumpPage}` (initial entry:
  CmdType 0, CmdIndex 0, Result 15, Data 0)
- `POST api/stk/stk-get-sub` — same package shape for submenu steps
- `GET api/stk/stk-query` — poll `{IsTimeout}`; on timeout the UI re-enters
  the main menu (idle auto-back is 5 s UI-side; modem timeout is its own)
- Menu page is gated by module flag `g_module.stk_enabled`
  (`api/global/module-switch`); the page exists in firmware whether or not
  this unit has it enabled — Phase 1 spike confirms live

Proactive CmdTypes (firmware UI enum): 0=SetupMenu, 1=DisplayText,
2=GetInkey, 3=GetInput, 4=SetupCall, 5=PlayTone, 6=SelItem, 7=Refresh,
8=SendSs, 9=SendSms, 10=SendUssd, 11=LaunchBrowser, 12=IdleModeText,
99=EndSession.

`run_stk(script)` implements the terminal side as a state machine
(poller thread, serialized per instance): enter main → dispatch on
CmdType → record step (text/items/raw) → send next terminal response →
until EndSession/timeout/abort. Safety rules are normative:

- Auto-respond **only** to: SetupMenu/SelItem (script `select`),
  GetInkey/GetInput (script `input` value), DisplayText (ack).
- SetupCall, SendSs, SendSms, SendUssd, LaunchBrowser, PlayTone, and any
  unknown CmdType → record raw step, abort run as `blocked_cmdtype`, never
  confirm. STK menus can spend money and originate carrier actions; a
  script must never-by-accident authorize them.
- Script exhausted mid-menu → abort `error` (`script_incomplete`).
- One STK session per modem at a time: a scripted run owns the session, so
  the browser STK page will not work concurrently (expected, documented).
- Input values may be sensitive: audit records action + value *class*, the
  DB transcript keeps values in steps (same classification as messages),
  logs never print them.
- Unsolicited proactive commands outside a run (e.g. IdleModeText /
  roaming display texts pushed by the SIM) are out of scope in v1 — no
  background STK polling that could hijack/abandon sessions.

Other brands: declare `supports_stk=false` unless firmware exposes STK
endpoints like Huawei's. AT-serial STK (modules/sticks) is a different
transport and out of scope unless such hardware is ever adopted.

## Adding a brand (checklist)

1. New `adapters/<brand>.py` implementing the contract; register slug + meta.
2. Capability flags reflect **verified** firmware behavior, not hopes.
3. Pass the shared contract test suite (fake-transport tests, `08-repo-structure.md`).
4. Live read-only spike on real hardware before enabling poll/write paths.
5. Update this matrix + `01-domain.md` field availability.
