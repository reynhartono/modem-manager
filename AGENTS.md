# AGENTS.md — modem-manager

Docs-first project. This file locks the phase and the invariants that later
implementation phases must not silently change. Numbered docs under `docs/`
are the contract; if code and docs disagree, docs win until docs are patched
in the same change.

## Phase lock

- **Current phase: Phase 0 (docs only).** No `src/`, no migrations as code,
  no dependencies, no Dockerfiles until an explicit "start Phase N".
- Roadmap: `docs/09-roadmap.md`. Phase 1 is a read-only Huawei adapter spike
  against a fake modem + live read-only probe (operator-supplied credential,
  never committed).

## Hard invariants

1. **Archive-first.** SMS/USSD results are copied into our SQLite archive
   before anything else depends on them. The modem/SIM copy is a cache, not
   the system of record. Archive rows are append/update-in-place by dedupe
   key; never delete archive rows because the modem deleted its copy.
2. **One session owner per modem instance.** Exactly one poller process owns
   the adapter/session for a given modem. API handlers, exporter scrapes, and
   webhooks read the poller's cache/DB — they never log into the modem
   themselves. (Modems effectively allow one well-behaved session; competing
   pollers cause login storms and kicked sessions.)
3. **Vendor-agnostic core.** Brand specifics live only in
   `adapters/<brand>.py`. Core (archive, API, metrics, poller) talks only to
   the canonical adapter contract in `docs/02-adapters.md`. Unsupported
   operations raise `NotSupportedError` (mapped to HTTP 501), never fake data.
4. **SQLite on local disk only** (WAL mode). Never run the live DB on a
   network filesystem. Backups are consistent snapshots (`VACUUM INTO`)
   copied off-host — see `docs/07-backup-and-ops.md`.
5. **LAN-only, token-authenticated.** No public exposure. API requires a
   Bearer token; `/health` and `/metrics` may be unauthenticated only because
   they carry no message content (decide per deployment, default documented
   in `docs/05-api.md`).
6. **Secrets and real topology stay out of git.** This is a private repo and
   still: placeholders only (`modem-1.example.lan`, `<redacted>`). No real
   IPs, hostnames, credentials, phone numbers, or message samples in git.
   Real config + credentials live in gitignored files / host env files.
7. **Logging hygiene.** Never log message bodies, USSD responses, passwords,
   or session tokens at INFO. Bodies live in the DB only. Mask credentials
   in every log line.
8. **No auto-delete on the modem by default.** There is no mark-read
   setting: adapters do not support marking modem copies read, and read
   state is our `user_read_at` overlay merged with the modem flag.
   Modem-side cleanup (delete-after-archive) is opt-in and off by default.
9. **Raw-first capture (verbatim).** Every modem HTTP exchange behind an
   archived row is captured byte-for-byte in `raw_captures` (request +
   response bodies, auth endpoints excluded); entity rows link their
   capture(s), messages also keep their byte-exact element slice.
   Canonical fields are a disposable view over captures — decode/mapping
   fixes backfill by re-parsing captures, never require re-reading the
   modem. Library-parsed dicts are mapping input only, never stored raw.
   See `docs/03-database.md` § Raw capture and decision D11.
10. **References: used components only.** Name and link libraries this
    project actually depends on (dependencies are credit + provenance).
    Do not mention projects that were merely inspiration, prior art, or
    evaluated-and-rejected — design docs stand on their own reasoning.
11. **UI is an API client only.** The web UI never talks to a modem,
    never holds modem credentials, and never bypasses the poller queue.
    If it needs a modem operation, the API gets an endpoint first.

## Naming

| Thing | Name |
|---|---|
| Repo | `modem-manager` (capability name, no owner prefix) |
| Python package (future) | `modem_manager` |
| Adapter slugs | `huawei`, `zte`, `netgear`, `glinet`, `tplink` |
| Configured device | "modem instance" (`modem-1`, `modem-2`, …) — never brand-named in core APIs |
| Metrics prefix | `modem_` (vendor-neutral; brand/model are labels) |
| Archive DB file | `modem_manager.db` (gitignored) |

## Commits

- Conventional messages (`docs:`, `feat:`, …), imperative.
- Body ends with: `(AI-assisted change via Hermes Agent)`
- Author: Reyn Hartono <me@reyn.id>

## Load map (what to read for a task)

- Adapter work → `docs/02-adapters.md` + `docs/01-domain.md`
- Schema/backup work → `docs/03-database.md` + `docs/07-backup-and-ops.md`
- API work → `docs/05-api.md` + `docs/04-architecture.md`
- Metrics/dashboard/rules → `docs/06-metrics-grafana.md`
- Anything undecided → `docs/10-decisions-and-questions.md` (defaults are
  locked there; change the doc first, then the code)
