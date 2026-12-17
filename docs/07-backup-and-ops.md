# 07 — Backup & operations

The archive is the product; backups make the promise real.

## Backup job

- **Snapshot:** SQLite online backup via `VACUUM INTO
  '<backup-dir>/modem_manager-YYYYMMDDTHHMMZ.db'` — consistent without
  stopping the poller, never a raw copy of live `-wal`/`-shm` files.
- **Checksum:** sidecar `<file>.sha256`; on copy, verify size + sha256 and
  run a read-only open + `PRAGMA integrity_check` on the snapshot.
- **Off-host copy:** snapshot is copied to the operator's backup target
  (placeholder `<backup-target>` — NAS share, second host, or object
  storage; chosen at deploy time, **never** committed here). Copy failure
  keeps the local snapshot (retention-bounded), logs the error class, and
  leaves `modem_backup_last_success_timestamp_seconds` stale so the
  `ModemBackupStale` alert fires.
- **Cadence/retention defaults (open question Q1):** nightly snapshot;
  keep last 14 daily + last 8 weekly off-host; local keep last 7.
- **Schedule:** in-process nightly timer after a successful poll (simple,
  one moving part), or operator cron calling an admin endpoint/CLI — decide
  at Phase 2; the snapshot function is the same either way.

## Restore

1. Stop the service. Keep the broken DB aside (do not delete evidence).
2. Verify chosen snapshot: sha256 + `integrity_check` + message count.
3. Place snapshot at `ARCHIVE_DB_PATH`.
4. Start service. Poller does a full sync: modem copies reconcile by
   `content_hash`; archived rows the modem no longer has stay safe with
   `present_on_modem=0`.
5. Smoke-check: `/health` modems up, `/messages` counts match snapshot,
   one signal sample lands.

**Restore test:** monthly automated drill — copy latest snapshot to a temp
file, `integrity_check`, count `messages`/`ussd_runs`, log result, delete
temp. A backup that has never been opened is a hope, not a backup.

## Logging

- Structured logs to stdout (container convention). Levels: INFO lifecycle
  (start, relogin, sync summary with counts only), WARN degraded instance,
  ERROR failed operations.
- **Never logged:** message bodies, USSD response text, phone numbers at
  INFO (DEBUG may include instance + counts, still no bodies), passwords,
  tokens, session cookies. Audit events (DB) are the record for actions;
  logs are for operators.
- Masked credentials everywhere: any config echo prints `pass=***` style
  redactions.
- **Library loggers:** the Huawei client library DEBUG-logs request/response
  bodies, and its `Connection` init logs username/password at DEBUG
  (verified in library sources). The adapter MUST pin all `huawei_lte_api*`
  loggers to WARNING or above at startup, independent of the app log level
  — otherwise SMS bodies and credentials reach the log stream the moment
  anyone enables DEBUG.

## Common failures

| Symptom | Likely cause | Action |
|---|---|---|
| `modem_up=0`, unreachable errors | Modem powered off, network path/firewall changed, modem IP changed | Check reachability from host; verify instance URL in env file |
| Relogin loop, error metric climbing | Wrong credentials, SIM PIN lock, firmware session policy | Verify credentials out-of-band; check SIM PIN disabled; backoff already caps login rate — do not add manual retry loops |
| Unread count stuck high, no new archived | `sms-count` OK but paging failing (brand quirk) | Check adapter spike notes; full sync next cadence should reconcile |
| Inbox stops receiving on modem | Modem SMS storage full | `modem_storage_used_ratio` alert; archive-then-cleanup decision (opt-in flag) or manual modem cleanup |
| Backup stale alert | Copy target down/full | Snapshot still local; fix target, next nightly copies latest |

## Upgrades

- Image pins by tag/digest in operator IaC; DB migrations forward-only.
- Before an upgrade that includes migrations: automatic pre-upgrade
  snapshot (same `VACUUM INTO` path) kept until the new version passes a
  smoke check.
- Rollback: previous image + pre-upgrade snapshot restore (above).

## Deployment (implemented shape)

- Run host-local for development:
  `python -m modem_manager.poller --once` (one full cycle) or
  `python -m modem_manager` (pollers + API/UI on `api.port`, default 8090).
- Container: `Dockerfile` + `docker-compose.example.yml`. Point
  `env_file` at the host's real `.env` (absolute path); inside it set
  `ARCHIVE_DB_PATH=/data/modem_manager.db` and `BACKUP_DIR=/backups`.
  Compose-style env vars alone (no `.env` file in the image) work.
- Nightly snapshot thread in `__main__` creates `BACKUP_DIR` snapshots
  with manifests; copy that directory off-host per the backup target.
- Restore drill: `python -m modem_manager.backup drill --db <path>
  --backup-dir <dir> --scratch <dir>` (creates snapshot, restores to
  scratch, compares integrity + row counts).
- Prometheus: scrape `http://<lan-host>:8090/metrics` (extend
  `config.example.yaml` scrape-note in `docs/06`), load
  `rules/modem-alerts.yml`, import
  `dashboards/grafana/modem-manager.json`. Keep the port LAN-only; the
  token protects the API/UI, `/metrics` carries no content but should
  still not be public.
- Alertmanager → SMS: set `ALERT_SMS_TO` (comma-separated numbers) in
  `.env`; firing alerts enqueue SMS via the first send-capable instance,
  resolved alerts send nothing (fingerprint-deduped).
