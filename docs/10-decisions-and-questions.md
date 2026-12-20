# 10 — Decisions & open questions

Locked defaults (D-rows). Changing one means patching this file + affected
docs in the same commit, before implementation relies on the new default.

| ID | Decision | Default |
|---|---|---|
| D1 | Repo visibility/license | Private personal repo; no license grant yet; placeholders only in git (no real IPs/hostnames/credentials/phone numbers) |
| D2 | Archive store | SQLite WAL on local disk; snapshots via `VACUUM INTO` copied off-host; live DB never on network FS |
| D3 | Session ownership | One poller owns each modem instance's adapter+session; API sends/USSD are commands queued to that poller; adapters never called from request handlers |
| D4 | Modem-copy hygiene | `modem_cleanup_after_archive=false` by default (no mark-read setting exists; adapters lack mark-read support); archive rows never deleted by sync |
| D5 | Exposure/auth | LAN-only; Bearer token required on API; service refuses to start without a token; `/health`+`/metrics` open on LAN by default (no content) |
| D6 | First adapter | Huawei HiLink via [`huawei-lte-api`](https://github.com/Salamek/huawei-lte-api), verified read-only against live hardware in Phase 1 before any write path; other brands spike-gated per `docs/02` |
| D7 | Runtime shape | Python + FastAPI, single process/container; poller threads + API + metrics; stdlib SQLite |
| D8 | Metrics identity | `modem_` prefix, `instance` label; no phone-number labels; missing signal fields omitted, never zero-filled |
| D9 | USSD scope | Interactive sessions (send → step → reply… → release) serialized per instance, replies within the carrier timeout; single-shot codes are the one-step case. No carrier-code presets shipped |
| D10 | Alertmanager path | Inbound webhook sends firing alerts as SMS through the first enabled send-capable instance (configurable later); resolved alerts send nothing |
| D11 | Raw capture (verbatim) | Stored raw is the modem's own bytes, never a library format: every data-endpoint HTTP exchange is captured verbatim (request + response bodies) into `raw_captures`, deduped by body sha256, via a custom `requests.Session` response hook — no library fork. Entity rows link capture(s); messages also keep their byte-exact element slice. Library-parsed dicts are mapping input only and are never stored. Auth endpoints/headers excluded; captures are append-only and retained with the archive (sample pruning never prunes captures) |
| D12 | SIM Toolkit | `supports_stk` capability, Huawei HiLink only in v1 (endpoints verified in B310-class firmware UI; live-verified in the Phase 1 spike, incl. the `stk_enabled` module flag). Scripted runs only (`POST /stk/run`), serialized per instance via the poller; runner auto-responds only to menu-select / input / display-ack — SetupCall/SendSs/SendSms/SendUssd/LaunchBrowser/PlayTone/unknown abort the run as `blocked_cmdtype` with transcript preserved. No free-form interactive pass-through, no background/unsolicited STK handling in v1 |
| D13 | Client strategy: extend, don't recreate | Use [`huawei-lte-api`](https://github.com/Salamek/huawei-lte-api) as-is for transport/session/login; adapter-side extensions only (direct session calls for `ussd/release` + STK endpoints, custom `requests.Session` hook for verbatim capture, library-logger pinning). Small upstream PRs opportunistically (e.g. a `ussd/release` wrapper). Fork only if upstream stalls (>12 mo without a release) or a firmware variant breaks beyond adapter-side workarounds. Recreate a transport only if both fail — auth/token handling across firmware generations is exactly the solved, tested part not worth re-owning |
| D14 | App as replacement modem UI | The app serves a LAN web UI (single-page, vanilla JS, no build step) replacing the modem's stock interface for communications: dashboard, archive messages (search/thread/send), USSD console, STK browser, instance status. UI is a pure API client — the browser never contacts a modem or sees modem credentials; all modem work queues through the owning poller. Auth: API token exchanged for an httpOnly cookie at browser login; API clients keep Bearer tokens. Router-admin functions (Wi-Fi/PIN/firmware/reboot) stay in the stock UI — explicit non-goal |
| D15 | Modems config shape | `modems:` is a map keyed by instance id (`modems: {modem-1: {...}}`), not a list with per-entry `id:` — id uniqueness is structural and the shape matches the other config sections. Hard cutover: list form is rejected with a migration hint; file order = poller start order. `InstanceConfig` and downstream APIs unchanged (loader still returns a list) |

## Open questions (defaults apply until operator decides)

| ID | Question | Default until decided |
|---|---|---|
| Q1 | Backup target + retention counts | Nightly; keep 14 daily + 8 weekly off-host, 7 local; target chosen at deploy time |
| Q2 | Poll cadence tuning | SMS-count 60s, status 60s, full sync 300s; retune after Phase 1 spike based on modem load/session behavior |
| Q3 | Multi-instance in v1 | Config supports N instances from day one; v1 hardware-verified with exactly 1 |
| Q4 | USSD presets (balance/quota codes per carrier) | None shipped; freeform `code` only, operator supplies |
| Q5 | Multipart SMS reassembly | Store parts separately in v1 (`is_part` rows); reassemble later only if a target brand needs it |
| Q6 | Outbound new-SMS webhook (ntfy/HA-style push) | Not implemented; placeholder env vars removed — revisit only if operator wants push notifications |
| Q7 | Which instance sends Alertmanager SMS when several exist | First enabled send-capable instance (D10) |
| Q8 | RAT code mapping scope across Huawei models/firmware | Known limitation: mappings verified live on B310 only — PLMN `Rat` 7→LTE, status `CurrentNetworkType` 19→LTE (both corroborated on newer HiLink generations; older firmware uses a different enum where status `7` meant HSDPA). Unknown codes pass through raw (fail-soft: numeric display, never a wrong name); revisit when a second model/firmware is verified |

## Resolved during design research (evidence, not preference)

- Huawei HiLink data endpoints return "not logged in" without an
  authenticated session on B310-class firmware (token-only clients that skip
  login — e.g. some OSS gateways — cannot work against this class; the
  Huawei adapter must use a login-capable HiLink client library).
