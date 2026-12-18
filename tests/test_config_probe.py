"""Config loader + probe-entrypoint tests (no network, no real secrets)."""

from __future__ import annotations

import json

from modem_manager import probe
from modem_manager.config import load_config, load_env_file, resolve_instances


def test_resolve_instances_number_literal_optional() -> None:
    entry = {"id": "modem-1", "brand": "huawei", "url_env": "U", "number": "+155****9999"}
    with_number = resolve_instances({"modems": [entry]}, {"U": "http://x"})[0]
    assert with_number.number == "+155****9999"
    without = resolve_instances(
        {"modems": [{"id": "modem-1", "brand": "huawei", "url_env": "U"}]}, {"U": "http://x"}
    )[0]
    assert without.number is None


def test_load_env_file_parsing(tmp_path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(
        "# comment\n"
        "API_TOKEN=tok123\n"
        'MODEM_1_PASSWORD="p@ss word"\n'
        "\n"
        "MODEM_1_USERNAME=admin\n",
        encoding="utf-8",
    )
    env = load_env_file(env_file)
    assert env == {
        "API_TOKEN": "tok123",
        "MODEM_1_PASSWORD": "p@ss word",
        "MODEM_1_USERNAME": "admin",
    }


def test_resolve_instances_and_repr_redaction() -> None:
    data = {
        "modems": [
            {
                "id": "modem-1",
                "brand": "huawei",
                "url_env": "MODEM_1_URL",
                "username_env": "MODEM_1_USERNAME",
                "password_env": "MODEM_1_PASSWORD",
                "enabled": True,
            }
        ]
    }
    env = {
        "MODEM_1_URL": "http://modem.example",
        "MODEM_1_USERNAME": "admin",
        "MODEM_1_PASSWORD": "fake-secret-value",
    }
    instances = resolve_instances(data, env)
    assert instances[0].url == "http://modem.example"
    assert "fake-secret-value" not in repr(instances[0])
    assert "***" in repr(instances[0])


def test_missing_env_var_names_key_not_value() -> None:
    data = {
        "modems": [
            {
                "id": "modem-1",
                "brand": "huawei",
                "url_env": "MODEM_1_URL",
                "password_env": "MODEM_1_PASSWORD",
            }
        ]
    }
    env = {"MODEM_1_URL": "http://modem.example"}
    try:
        resolve_instances(data, env)
    except ValueError as exc:
        message = str(exc)
    else:  # pragma: no cover
        raise AssertionError("expected ValueError")
    assert "MODEM_1_PASSWORD" in message
    assert "modem-1" in message
    assert "modem.example" not in message


def test_load_config_roundtrip(tmp_path) -> None:
    (tmp_path / ".env").write_text(
        "MODEM_1_URL=http://modem.example\nMODEM_1_PASSWORD=fake\n",
        encoding="utf-8",
    )
    (tmp_path / "config.yaml").write_text(
        "modems:\n"
        "  - id: modem-1\n"
        "    brand: huawei\n"
        "    url_env: MODEM_1_URL\n"
        "    password_env: MODEM_1_PASSWORD\n",
        encoding="utf-8",
    )
    instances, _env = load_config(tmp_path / "config.yaml", tmp_path / ".env")
    assert instances[0].id == "modem-1"
    assert instances[0].username is None
    assert instances[0].enabled is True


def test_probe_missing_files_exit2(tmp_path, monkeypatch, capsys) -> None:
    monkeypatch.chdir(tmp_path)
    code = probe.main([])
    out = json.loads(capsys.readouterr().out)
    assert code == 2
    assert out["status"] == "config_missing"


def test_probe_unreachable_sanitized(tmp_path, capsys) -> None:
    (tmp_path / ".env").write_text(
        "MODEM_1_URL=http://127.0.0.1:9\n"
        "MODEM_1_USERNAME=admin\n"
        "MODEM_1_PASSWORD=fake-secret-value\n",
        encoding="utf-8",
    )
    (tmp_path / "config.yaml").write_text(
        "modems:\n"
        "  - id: modem-1\n"
        "    brand: huawei\n"
        "    url_env: MODEM_1_URL\n"
        "    username_env: MODEM_1_USERNAME\n"
        "    password_env: MODEM_1_PASSWORD\n"
        "    enabled: true\n",
        encoding="utf-8",
    )
    code = probe.main(
        ["--env", str(tmp_path / ".env"), "--config", str(tmp_path / "config.yaml")]
    )
    out_text = capsys.readouterr().out
    assert code in (3, 4, 5)
    assert "fake-secret-value" not in out_text
    assert json.loads(out_text)["status"] in (
        "auth_failed", "error", "session_expired",
    )


def test_parse_poll_settings_includes_spacing_and_timeouts() -> None:
    from modem_manager.config import parse_poll_settings

    data = {
        "poll": {
            "send_spacing_seconds": 9,
            "ussd_timeout_seconds": 30,
            "stk_session_timeout_seconds": 45,
            "unknown_key": 1,
        }
    }
    assert parse_poll_settings(data) == {
        "send_spacing_seconds": 9,
        "ussd_timeout_seconds": 30,
        "stk_session_timeout_seconds": 45,
    }


def test_parse_api_settings_ignores_spacing() -> None:
    from modem_manager.config import parse_api_settings

    data = {"api": {"host": "127.0.0.1", "send_rate_spacing_seconds": 9}}
    assert parse_api_settings(data) == {"host": "127.0.0.1"}


def test_example_config_keys_are_all_handled() -> None:
    from pathlib import Path

    import yaml

    from modem_manager.config import parse_api_settings, parse_poll_settings

    data = yaml.safe_load((Path(__file__).parent.parent / "config.example.yaml").read_text())
    assert set(data["poll"]) == set(parse_poll_settings(data))
    assert set(data["api"]) == set(parse_api_settings(data))
    assert set(data["archive"]) == {"modem_cleanup_after_archive"}
