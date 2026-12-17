# 08 — Repo structure

## Current (Phase 0)

```text
modem-sms-archive/
  README.md
  AGENTS.md
  .env.example            # placeholders only
  config.example.yaml     # placeholders only
  .gitignore
  docs/
    00-glossary.md
    01-domain.md
    02-adapters.md
    03-database.md
    04-architecture.md
    05-api.md
    06-metrics-grafana.md
    07-backup-and-ops.md
    08-repo-structure.md  (this file)
    09-roadmap.md
    10-decisions-and-questions.md
```

No code, no `src/`, no migrations-as-code in Phase 0.

## Planned (implementation phases — do not create until that phase starts)

Packaged layout with a per-brand `adapters/` package:

```text
  pyproject.toml
  Dockerfile
  docker-compose.example.yml   # placeholders; real wiring lives in operator IaC
  src/modem_sms_archive/
    __main__.py        # entrypoint: config → pollers + API + UI
    config.py          # YAML + env-ref resolution, secret masking
    adapters/
      base.py          # ModemAdapter ABC, canonical types, errors, helpers
      factory.py       # ADAPTERS registry + ADAPTER_META + get_adapter()
      huawei.py        # Huawei HiLink via huawei-lte-api
      zte.py           # planned, spike-gated
      netgear.py       # planned, spike-gated
      glinet.py        # planned, spike-gated
      tplink.py        # planned, spike-gated
    store.py           # SQLite: migrations, upserts, queries, VACUUM INTO
    poller.py          # per-instance loop, session ownership, command queue
    api.py             # FastAPI: REST + Alertmanager webhook + health + UI hosting/auth
    ui/                  # static single-page UI (HTML/JS/CSS, no build step)
    metrics.py         # Prometheus exposition from poller cache/store
    backup.py          # snapshot, checksum, copy, restore-test drill
  tests/
    fake_adapter.py    # in-memory contract-faithful fake modem
    test_adapter_contract.py  # every adapter must pass (capability-aware)
    test_store.py
    test_poller_sync.py
  dashboards/          # Grafana JSON examples (operator provisions)
  rules/               # Prometheus rule examples (operator provisions)
```

Rules for later phases:

- Brand code only under `adapters/`; core imports canonical types only.
- `tests/fake_adapter.py` ships **before** the first live adapter spike —
  contract tests run the poller/store against the fake, so live-hardware
  surprises stay small.
- Examples (`*.example.*`, `dashboards/`, `rules/`) use placeholders; the
  operator's real config, hostnames, and stack files never enter this repo.
