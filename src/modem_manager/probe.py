"""Phase 1 live probe (read-only).

Usage (from repo root, venv active):
    python -m modem_manager.probe [--env .env] [--config config.yaml]
        [--exercise-relogin] [--stk] [--save-captures data/spike]

Output is sanitized JSON: counts, signal values, message metadata
(index/read/date/content-length), capture hashes — never phone numbers,
message content, credentials, or raw bodies (unless --save-captures
writes bodies to a local gitignored directory).

Exit codes: 0 ok, 2 config/env missing-or-invalid, 3 auth failed,
4 modem/other error, 5 session expired unrecoverably.
"""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
from typing import Any

from .adapters import get_adapter
from .adapters.base import (
    BOXES,
    ModemAdapter,
    ModemAuthError,
    ModemError,
    RawCapture,
    SessionExpiredError,
)
from .config import first_enabled, load_config


def _sha16(text: str | None) -> str | None:
    if text is None:
        return None
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()[:16]


def _capture_info(cap: RawCapture | None) -> dict[str, Any] | None:
    if cap is None:
        return None
    return {
        "endpoint": cap.endpoint,
        "method": cap.method,
        "http_status": cap.http_status,
        "response_sha256_16": _sha16(cap.response_body),
        "response_bytes": len(cap.response_body.encode("utf-8", "replace")),
    }


def _flatten(obj: Any, prefix: str = "") -> dict[str, Any]:
    out: dict[str, Any] = {}
    if isinstance(obj, dict):
        for key, value in obj.items():
            out.update(_flatten(value, f"{prefix}{key}."))
    elif isinstance(obj, list):
        for idx, value in enumerate(obj):
            out.update(_flatten(value, f"{prefix}{idx}."))
    elif isinstance(obj, (str, int, float, bool)) and len(str(obj)) <= 80:
        out[prefix.rstrip(".")] = obj
    return out


def _save_captures(caps: list[RawCapture], directory: Path) -> int:
    directory.mkdir(parents=True, exist_ok=True)
    seen: set[str] = set()
    written = 0
    for cap in caps:
        digest = _sha16(cap.response_body)
        if digest is None or digest in seen:
            continue
        seen.add(digest)
        safe_endpoint = cap.endpoint.replace("/", "_")
        target = directory / f"{digest}-{safe_endpoint}.txt"
        target.write_text(cap.response_body, encoding="utf-8")
        written += 1
        if cap.request_body:
            (directory / f"{digest}-{safe_endpoint}.req.txt").write_text(
                cap.request_body, encoding="utf-8"
            )
    return written


def _emit(payload: dict[str, Any]) -> None:
    print(json.dumps(payload, indent=2, default=str))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="modem-manager Phase 1 probe (read-only)")
    parser.add_argument("--env", default=".env")
    parser.add_argument("--config", default="config.yaml")
    parser.add_argument("--save-captures", default=None,
                        help="directory for verbatim capture bodies (gitignored)")
    parser.add_argument("--exercise-relogin", action="store_true",
                        help="log out, then prove the next call re-authenticates")
    parser.add_argument("--stk", action="store_true",
                        help="fetch STK config flags; enter main menu only if enabled")
    args = parser.parse_args(argv)

    env_path, config_path = Path(args.env), Path(args.config)
    missing = [str(p) for p in (env_path, config_path) if not p.is_file()]
    if missing:
        _emit({"status": "config_missing", "missing": missing})
        return 2
    try:
        instances, _env = load_config(config_path, env_path)
    except Exception as exc:  # config errors name instances/keys, never values
        _emit({"status": "config_invalid", "error": type(exc).__name__,
               "detail": str(exc)[:300]})
        return 2
    inst = first_enabled(instances)
    if inst is None:
        _emit({"status": "config_invalid", "error": "no enabled instance"})
        return 2

    out: dict[str, Any] = {"instance": inst.id, "brand": inst.brand}
    collected: list[RawCapture] = []
    adapter: ModemAdapter | None = None
    try:
        adapter = get_adapter(
            inst.brand, inst.id,
            url=inst.url, username=inst.username, password=inst.password,
        )
        try:
            health = adapter.check_health()
        except ModemAuthError as exc:
            _emit({**out, "status": "auth_failed", "error": type(exc).__name__})
            return 3
        except SessionExpiredError as exc:
            _emit({**out, "status": "session_expired", "error": type(exc).__name__})
            return 5
        out["health"] = {
            "model": health.model,
            "firmware": health.firmware,
            "capture": _capture_info(health.raw_capture),
        }
        if health.raw_capture:
            collected.append(health.raw_capture)

        try:
            status = adapter.get_status()
            out["status"] = {
                "rsrp_dbm": status.rsrp_dbm,
                "rsrq_db": status.rsrq_db,
                "sinr_db": status.sinr_db,
                "rssi_dbm": status.rssi_dbm,
                "signal_bars": status.signal_bars,
                "network_type": status.network_type,
                "band": status.band,
                "cell_id": status.cell_id,
                "plmn": status.plmn,
                "operator": status.operator,
                "capture": _capture_info(status.raw_capture),
                "status_capture": _capture_info(status.status_capture),
            }
            collected += [c for c in (status.raw_capture, status.status_capture) if c]
        except ModemError as exc:
            out["status"] = {"error": type(exc).__name__}

        out["counts"] = {}
        for box in BOXES:
            try:
                out["counts"][box] = adapter.get_sms_count(box)
            except ModemError as exc:
                out["counts"][box] = {"error": type(exc).__name__}

        out["messages"] = {}
        for box in ("inbox", "sent"):
            try:
                msgs = adapter.get_messages(box, page=1, page_size=20)
            except ModemError as exc:
                out["messages"][box] = {"error": type(exc).__name__}
                continue
            for msg in msgs:
                if msg.raw_capture and msg.raw_capture not in collected:
                    collected.append(msg.raw_capture)
            out["messages"][box] = {
                "returned": len(msgs),
                "unread": sum(1 for m in msgs if not m.read),
                "with_slice": sum(1 for m in msgs if m.raw_element),
                "samples": [
                    {
                        "modem_index": m.modem_index,
                        "read": m.read,
                        "is_part": m.is_part,
                        "date_raw": m.modem_date_raw,
                        "epoch": m.modem_date_epoch,
                        "content_len": len(m.content),
                        "slice_sha256_16": _sha16(m.raw_element),
                    }
                    for m in msgs[:5]
                ],
            }

        if args.exercise_relogin and hasattr(adapter, "probe_force_relogin"):
            try:
                info = adapter.probe_force_relogin()  # type: ignore[attr-defined]
                out["relogin_exercise"] = {
                    "attempted": True, "outcome": "ok", "model": info.model,
                }
            except ModemError as exc:
                out["relogin_exercise"] = {
                    "attempted": True, "outcome": type(exc).__name__,
                }

        if args.stk and hasattr(adapter, "stk_config"):
            try:
                cfg, cap = adapter.stk_config()  # type: ignore[attr-defined]
                flat = _flatten(cfg)
                out["stk_config"] = flat
                if cap:
                    collected.append(cap)
                enabled = any(
                    (
                        "enabled" in key.lower()
                        or key.lower().endswith(".enable")
                        or key.lower().endswith("enable")
                    )
                    and str(value).lower() in ("1", "true", "yes")
                    for key, value in flat.items()
                )
                out["stk_enabled_detected"] = enabled
                if enabled and hasattr(adapter, "stk_enter_main_menu"):
                    page_size = 10
                    for key, value in flat.items():
                        if key.lower().endswith("page_size"):
                            try:
                                page_size = int(str(value))
                            except ValueError:
                                pass
                    menu, menu_cap = adapter.stk_enter_main_menu(  # type: ignore[attr-defined]
                        page_size=page_size
                    )
                    out["stk_main_menu"] = {
                        "cmd_type": menu.get("CmdType"),
                        "cmd_index": menu.get("CmdIndex"),
                        "keys": sorted(str(k) for k in menu.keys()),
                        "capture": _capture_info(menu_cap),
                    }
                    if menu_cap:
                        collected.append(menu_cap)
            except ModemError as exc:
                out["stk"] = {"error": type(exc).__name__}

        if args.save_captures:
            written = _save_captures(collected, Path(args.save_captures))
            out["captures_saved"] = {"dir": args.save_captures, "files": written}

        _emit(out)
        return 0
    except ModemAuthError as exc:
        _emit({**out, "status": "auth_failed", "error": type(exc).__name__})
        return 3
    except SessionExpiredError as exc:
        _emit({**out, "status": "session_expired", "error": type(exc).__name__})
        return 5
    except Exception as exc:  # never leak str(exc): may embed URL/userinfo
        _emit({**out, "status": "error", "error": type(exc).__name__})
        return 4
    finally:
        if adapter is not None:
            adapter.close()


if __name__ == "__main__":
    raise SystemExit(main())
