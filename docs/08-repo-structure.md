# 08 — Repo structure

## Current layout

```text
modem-manager/
  README.md
  AGENTS.md
  LICENSE                  # MIT
  .env.example             # placeholders only
  config.example.yaml      # placeholders only
  .gitignore
  pyproject.toml
  Dockerfile
  docker-compose.example.yml   # placeholders; real wiring lives in operator IaC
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
  src/modem_manager/
    __main__.py        # entrypoint: config -> pollers + API + UI
    config.py          # YAML + env-ref resolution, secret masking
    probe.py           # read-only live modem probe CLI (sanitized)
    adapters/
      __init__.py      # brand registry (ADAPTERS) + get_adapter()
      base.py          # ModemAdapter ABC, canonical types, errors, helpers
      huawei.py        # Huawei HiLink via huawei-lte-api
      zte.py           # registered skeleton, spike-gated (no hardware yet)
      # netgear.py / glinet.py / tplink.py: planned, spike-gated, not created
    store.py           # SQLite: migrations, upserts, queries, VACUUM INTO
    poller.py          # per-instance loop, session ownership, command queue
    api.py             # FastAPI: REST + Alertmanager webhook + health + UI hosting/auth
    metrics.py         # Prometheus exposition from poller cache/store
    backup.py          # snapshot, checksum, copy, restore-test drill
    ui/                # static single-page UI (HTML/JS/CSS, no build step;
                       # vendored Lucide icons, ISC)
  tests/
    fake_adapter.py    # in-memory contract-faithful fake modem
    test_adapter_contract.py  # every adapter must pass (capability-aware)
    test_store.py / test_poller_sync.py / test_poller_commands.py
    test_huawei_adapter.py / test_huawei_write.py / test_zte_skeleton.py
    test_api.py / test_metrics.py / test_backup.py / test_config_probe.py
  dashboards/grafana/  # Grafana JSON (operator provisions)
  rules/               # Prometheus rule examples (operator provisions)
```

Rules:

- Brand code only under `adapters/`; core imports canonical types only.
- `tests/fake_adapter.py` is the contract fake: poller/store tests run
  against it, so live-hardware surprises stay small.
- Examples (`*.example.*`, `dashboards/`, `rules/`) use placeholders; the
  operator's real config, hostnames, and stack files never enter this repo.
