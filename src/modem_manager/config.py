"""Config loading: config.yaml structure + .env values (docs/02, docs/04).

Values are resolved here; adapters receive plain values and never read
files/env themselves. Secrets are never repr'd, logged, or included in
error messages (errors name instances and env var names only).
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml


@dataclass
class InstanceConfig:
    id: str
    brand: str
    url: str
    username: str | None
    password: str | None
    enabled: bool = True

    def __repr__(self) -> str:
        password_repr = "***" if self.password else None
        return (
            f"InstanceConfig(id={self.id!r}, brand={self.brand!r}, "
            f"url={self.url!r}, username={self.username!r}, "
            f"password={password_repr!r}, enabled={self.enabled!r})"
        )


def load_env_file(
    path: str | Path, include_environ: bool = False
) -> dict[str, str]:
    """Parse a simple KEY=VALUE env file (no interpolation, last wins).

    With include_environ, process env vars seed the result (file wins) —
    used by the container entrypoint where compose env_file injects
    vars into the process environment instead of a file path.
    """
    import os

    env: dict[str, str] = dict(os.environ) if include_environ else {}
    env_path = Path(path)
    if not env_path.is_file():
        # File absent (e.g. container started with compose env_file):
        # process env is the source; missing-required errors surface later.
        return env
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        env[key.strip()] = value
    return env


def resolve_instances(
    data: dict[str, Any], env: dict[str, str]
) -> list[InstanceConfig]:
    raw = data.get("modems") or {}
    if not isinstance(raw, dict):
        raise ValueError(
            "modems: expected a map keyed by instance id, e.g. "
            "`modems: {modem-1: {...}}` (list form removed; move each "
            "entry's `id:` value to be its key)"
        )
    instances: list[InstanceConfig] = []
    for instance_id_raw, entry_raw in raw.items():
        instance_id = str(instance_id_raw)
        entry = entry_raw or {}
        if not isinstance(entry, dict):
            raise ValueError(f"instance {instance_id}: expected a map")

        def need(env_key: str) -> str:
            name = entry.get(env_key)
            if not name:
                raise ValueError(
                    f"instance {instance_id}: missing config key {env_key}"
                )
            if name not in env:
                raise ValueError(
                    f"instance {instance_id}: missing env var {name}"
                )
            return env[name]

        instances.append(
            InstanceConfig(
                id=instance_id,
                brand=str(entry.get("brand", "")),
                url=need("url_env"),
                username=need("username_env") if "username_env" in entry else None,
                password=need("password_env") if "password_env" in entry else None,
                enabled=bool(entry.get("enabled", True)),
            )
        )
    return instances


def load_config(
    config_path: str | Path, env_path: str | Path
) -> tuple[list[InstanceConfig], dict[str, str]]:
    env = load_env_file(env_path, include_environ=True)
    data = yaml.safe_load(Path(config_path).read_text(encoding="utf-8")) or {}
    return resolve_instances(data, env), env


def first_enabled(instances: list[InstanceConfig]) -> InstanceConfig | None:
    return next((inst for inst in instances if inst.enabled), None)


def parse_poll_settings(data: dict[str, Any]) -> dict[str, Any]:
    """Extract the `poll:` section unknowns-tolerantly (defaults in poller)."""
    poll = data.get("poll") or {}
    keys = (
        "sms_seconds",
        "status_seconds",
        "full_sync_seconds",
        "page_size",
        "signal_retention_days",
        "send_spacing_seconds",
        "ussd_timeout_seconds",
        "stk_session_timeout_seconds",
        "phonebook_seconds",
    )
    return {k: poll[k] for k in keys if k in poll}


def parse_api_settings(data: dict[str, Any]) -> dict[str, Any]:
    """Extract the `api:` section unknowns-tolerantly."""
    api = data.get("api") or {}
    keys = ("host", "port", "token_env")
    return {k: api[k] for k in keys if k in api}
