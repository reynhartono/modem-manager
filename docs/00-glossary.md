# 00 — Glossary

| Term | Meaning |
|---|---|
| Modem instance | One configured LTE modem/router identified by a stable local id (`modem-1`). Core code never hard-codes a brand. |
| Adapter | Brand-specific code implementing the canonical contract (`docs/02-adapters.md`). One adapter class per brand slug (`huawei`, `zte`, …). |
| HiLink | Huawei's HTTP/XML management API (`/api/...` endpoints returning XML), used by B310-class routers and USB sticks. |
| Poller | The single process/thread that owns an instance's adapter session, polls SMS + status, writes the archive, and feeds API/metrics caches. |
| Archive | Our SQLite DB. System of record for messages and USSD runs. The modem/SIM copy is disposable. |
| Box | SMS folder on the modem: `inbox` (1), `sent` (2), `draft` (3) in Huawei terms; canonical names are used everywhere else. |
| Conversation | Archive messages grouped by normalized peer number + instance. A query view, not a stored table (v1). |
| USSD run | One interactive USSD exchange: code sent, zero or more dialog steps, final response text, outcome. |
| SIM Toolkit (STK) | SIM-resident menu application driven by proactive commands (SET UP MENU, GET INPUT, DISPLAY TEXT, …). On Huawei HiLink it is a stateful menu session (`stk-get-main`/`stk-get-sub`), distinct from the network USSD dialog. |
| Capability | A boolean an adapter declares (`supports_ussd`, `supports_outbox`, …). Core checks capabilities instead of brand names. |
| Session expiry | Modem-side login/session/token invalidation. Adapters raise `SessionExpiredError`; only the poller relogins, with backoff. |
| Snapshot backup | Consistent DB copy made with SQLite `VACUUM INTO`, then copied off-host. Never copy the live WAL files. |
