"""Entrypoint: config -> pollers + API + UI (docs/04, docs/08).

Single process: one poller thread per enabled modem instance owns its
session; FastAPI (REST + UI) serves in the main thread; a background
thread takes the nightly VACUUM INTO snapshot.
"""

from __future__ import annotations

import argparse
import json
import os
import threading
import time
from pathlib import Path

import uvicorn
import yaml

from .api import create_app
from .backup import create_snapshot
from .config import load_env_file, parse_api_settings
from .poller import build_pollers_from_config
from .store import Store


def _snapshot_loop(db_path: str, backup_dir: str) -> None:
    delay = 3600  # first snapshot an hour in, then nightly
    while True:
        time.sleep(delay)
        try:
            create_snapshot(db_path, backup_dir)
        except Exception as exc:  # keep the loop alive; names only, no detail
            print(f"snapshot failed: {type(exc).__name__}", flush=True)
        delay = 86400


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="modem-manager service")
    parser.add_argument("--env", default=".env")
    parser.add_argument("--config", default="config.yaml")
    parser.add_argument("--db", default=None)
    parser.add_argument("--backup-dir", default=None)
    parser.add_argument("--host", default=None)
    parser.add_argument("--port", type=int, default=None)
    args = parser.parse_args(argv)

    env_path = Path(args.env)
    file_env = load_env_file(env_path, include_environ=True) if env_path.is_file() else dict(os.environ)
    try:
        config_data = yaml.safe_load(Path(args.config).read_text(encoding="utf-8")) or {}
    except FileNotFoundError:
        print(json.dumps({"status": "config_missing", "missing": [args.config]}))
        return 2
    api_settings = parse_api_settings(config_data)

    db_path = (
        args.db
        or file_env.get("ARCHIVE_DB_PATH")
        or "./data/modem_manager.db"
    )
    backup_dir = args.backup_dir or file_env.get("BACKUP_DIR") or "./backups"
    host = args.host or str(api_settings.get("host", "0.0.0.0"))
    port = args.port or int(api_settings.get("port", 8090))
    token_env = str(api_settings.get("token_env", "API_TOKEN"))
    api_token = file_env.get(token_env, "")
    if not api_token:
        print(f"API token env var {token_env} is not set; refusing to start")
        return 2
    alert_recipients = [
        part.strip()
        for part in file_env.get("ALERT_SMS_TO", "").split(",")
        if part.strip()
    ]

    store = Store(db_path)
    pollers_list = build_pollers_from_config(store, args.config, args.env)
    pollers = {poller.instance_id: poller for poller in pollers_list}
    if not pollers:
        print(json.dumps({"status": "no_enabled_instances"}))
        return 2

    for poller in pollers_list:
        threading.Thread(
            target=poller.run_loop, name=f"poller-{poller.instance_id}", daemon=True
        ).start()
    threading.Thread(
        target=_snapshot_loop, args=(db_path, backup_dir),
        name="nightly-snapshot", daemon=True,
    ).start()

    app = create_app(store, pollers, api_token, alert_recipients=alert_recipients, backup_dir=backup_dir)
    uvicorn.run(app, host=host, port=port)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
