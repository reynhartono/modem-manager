"""Per-instance poller (docs/04-architecture.md, docs/09 Phase 2).

One poller owns one modem session. It is the only writer to the store
for its instance and the only executor of modem commands: the API
enqueues commands, the poller runs them between polls.

Phase 2 scope: status/signal sampling, traffic counters, message sync
(count-triggered + full reconciliation), command queue skeleton
(handlers land in Phase 3). Read-only against the modem.
"""

from __future__ import annotations

import argparse
import json
import threading
import time
from dataclasses import dataclass, field
from typing import Any

from .adapters import get_adapter
from .adapters.base import BOXES, ModemAdapter, ModemError, NotSupportedError
from .config import (
    InstanceConfig,
    first_enabled,
    load_config,
    parse_poll_settings,
)
from .store import Store, content_hash


@dataclass
class PollSettings:
    sms_seconds: int = 60
    status_seconds: int = 60
    full_sync_seconds: int = 300
    page_size: int = 50
    signal_retention_days: int = 30


class ModemPoller:
    def __init__(
        self,
        store: Store,
        adapter: ModemAdapter,
        settings: PollSettings | None = None,
    ):
        self.store = store
        self.adapter = adapter
        self.instance_id = adapter.instance_id
        self.settings = settings or PollSettings()
        self._stop = threading.Event()
        self._last_status_at = 0.0
        self._last_sms_check_at = 0.0
        self._last_full_sync_at = 0.0
        self._last_counts: dict[str, int] = {}
        self._last_send_at = 0.0
        state = store.get_sync_state(self.instance_id)
        if state:
            if state.get("last_full_sync_at"):
                self._last_full_sync_at = float(state["last_full_sync_at"])
            if state.get("last_count_json"):
                try:
                    self._last_counts = json.loads(state["last_count_json"])
                except (TypeError, ValueError):
                    self._last_counts = {}

    # -- supported boxes ------------------------------------------------------
    def supported_boxes(self) -> list[str]:
        caps = self.adapter.capabilities
        boxes = []
        if caps.supports_inbox:
            boxes.append("inbox")
        if caps.supports_outbox:
            boxes.append("sent")
        if caps.supports_draft:
            boxes.append("draft")
        return boxes

    # -- sections ---------------------------------------------------------------
    def poll_health_once(self) -> dict[str, Any]:
        info = self.adapter.check_health()
        self.store.upsert_device_info(self.instance_id, info.model, info.firmware)
        if info.raw_capture is not None:
            self.store.store_capture(self.instance_id, info.raw_capture)
        return {"model": info.model, "firmware": info.firmware}

    def poll_status_once(self) -> None:
        signal = self.adapter.get_status()
        self.store.add_signal_sample(
            self.instance_id,
            signal,
            retention_days=self.settings.signal_retention_days,
        )
        self._last_status_at = time.monotonic()
        try:
            traffic = self.adapter.get_traffic()
        except NotSupportedError:
            return
        self.store.upsert_traffic(self.instance_id, traffic)

    def sync_box_once(self, box: str, full: bool = False) -> dict[str, int]:
        stats = {"pages": 0, "seen": 0, "created": 0}
        seen_hashes: set[str] = set()
        page = 1
        while page <= 1000:
            messages = self.adapter.get_messages(
                box, page=page, page_size=self.settings.page_size
            )
            if not messages:
                break
            stats["pages"] += 1
            for msg in messages:
                _msg_id, created = self.store.upsert_message(
                    self.instance_id, msg
                )
                stats["seen"] += 1
                stats["created"] += 1 if created else 0
                if full:
                    seen_hashes.add(
                        content_hash(
                            self.instance_id, box, msg.phone,
                            msg.modem_date_raw, msg.content,
                        )
                    )
            if len(messages) < self.settings.page_size:
                break
            page += 1
        if full:
            stats["absent"] = self.store.mark_absent(
                self.instance_id, box, seen_hashes
            )
        return stats

    def sms_check_once(self, force_full: bool = False) -> dict[str, Any]:
        counts: dict[str, int] = {}
        for box in self.supported_boxes():
            counts[box] = self.adapter.get_sms_count(box)
        changed = [
            box for box, count in counts.items()
            if self._last_counts.get(box) != count
        ]
        sync_results: dict[str, Any] = {}
        for box in changed:
            sync_results[box] = self.sync_box_once(box, full=False)
        self._last_counts = dict(counts)
        self._last_sms_check_at = time.monotonic()
        return {"counts": counts, "changed": changed, "sync": sync_results}

    def full_sync_once(self) -> dict[str, Any]:
        results: dict[str, Any] = {}
        for box in self.supported_boxes():
            results[box] = self.sync_box_once(box, full=True)
        self._last_full_sync_at = time.monotonic()
        return results

    # -- commands (Phase 3 fills the handlers) ----------------------------------
    def process_commands_once(self) -> int:
        processed = 0
        for cmd in self.store.next_queued_commands(self.instance_id, limit=5):
            processed += 1
            try:
                result = self._execute_command(cmd)
            except NotSupportedError as exc:
                self.store.update_command(
                    cmd["id"], "unsupported", error_detail=type(exc).__name__
                )
            except ModemError as exc:
                self.store.update_command(
                    cmd["id"], "error", error_detail=type(exc).__name__
                )
            except Exception as exc:  # never store str(exc) (may embed paths)
                self.store.update_command(
                    cmd["id"], "error", error_detail=type(exc).__name__
                )
            else:
                self.store.update_command(cmd["id"], "success", result=result)
        return processed

    def _execute_command(self, cmd: dict[str, Any]) -> dict[str, Any]:
        raise NotSupportedError(
            f"command type {cmd['type']!r} not implemented in this phase"
        )

    # -- cycle / loop -------------------------------------------------------------
    def cycle_once(self, force_full: bool = False) -> dict[str, Any]:
        summary: dict[str, Any] = {}
        errors: list[str] = []
        now_mono = time.monotonic()
        now_epoch = int(time.time())
        try:
            if force_full or now_mono - self._last_status_at >= self.settings.status_seconds:
                self.poll_status_once()
                summary["status"] = "ok"
        except Exception as exc:
            errors.append(type(exc).__name__)
            summary["status"] = {"error": type(exc).__name__}
        try:
            if force_full or now_mono - self._last_sms_check_at >= self.settings.sms_seconds:
                summary["sms_check"] = self.sms_check_once()
        except Exception as exc:
            errors.append(type(exc).__name__)
            summary["sms_check"] = {"error": type(exc).__name__}
        full_due = (
            force_full
            or now_epoch - self._last_full_sync_at >= self.settings.full_sync_seconds
        )
        if full_due:
            try:
                summary["health"] = self.poll_health_once()
                summary["full_sync"] = self.full_sync_once()
            except Exception as exc:
                errors.append(type(exc).__name__)
                summary["full_sync"] = {"error": type(exc).__name__}
        try:
            summary["commands_processed"] = self.process_commands_once()
        except Exception as exc:
            errors.append(type(exc).__name__)
        self.store.record_poll(
            self.instance_id,
            counts=self._last_counts or None,
            error_class=errors[0] if errors else None,
            full_sync=bool(full_due and "full_sync" in summary and "error" not in summary.get("full_sync", {})),
        )
        summary["errors"] = errors
        return summary

    def stop(self) -> None:
        self._stop.set()

    def run_loop(self, cycles: int | None = None) -> None:
        done = 0
        while not self._stop.is_set():
            self.cycle_once()
            done += 1
            if cycles is not None and done >= cycles:
                return
            self._stop.wait(2.0)


def build_pollers_from_config(
    store: Store, config_path: str, env_path: str
) -> list[ModemPoller]:
    instances, _env = load_config(config_path, env_path)
    settings = PollSettings()
    try:
        import yaml

        data = yaml.safe_load(open(config_path, encoding="utf-8")) or {}
        for key, value in parse_poll_settings(data).items():
            setattr(settings, key, value)
    except Exception:
        pass
    pollers: list[ModemPoller] = []
    for inst in instances:
        if not inst.enabled:
            continue
        adapter = get_adapter(
            inst.brand, inst.id,
            url=inst.url, username=inst.username, password=inst.password,
        )
        pollers.append(ModemPoller(store, adapter, settings))
    return pollers


def _db_path_from_env() -> str:
    import os

    return os.environ.get("ARCHIVE_DB_PATH", "./data/modem_manager.db")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="modem-manager poller (Phase 2)")
    parser.add_argument("--env", default=".env", help="env file (also reads ARCHIVE_DB_PATH env var)")
    parser.add_argument("--config", default="config.yaml")
    parser.add_argument("--db", default=None, help="archive DB path (default ARCHIVE_DB_PATH or ./data/modem_manager.db)")
    parser.add_argument("--once", action="store_true", help="single full cycle per instance, then exit")
    parser.add_argument("--cycles", type=int, default=None, help="loop cycles per instance (default: forever)")
    parser.add_argument("--snapshot-after", action="store_true", help="create a backup snapshot after --once cycles")
    parser.add_argument("--backup-dir", default=None, help="snapshot dir (default BACKUP_DIR env/.env or ./backups)")
    args = parser.parse_args(argv)

    # .env may hold ARCHIVE_DB_PATH/BACKUP_DIR even when process env does not.
    db_path = args.db or _db_path_from_env()
    backup_dir = args.backup_dir or "./backups"
    if args.db is None or args.backup_dir is None:
        from pathlib import Path

        from .config import load_env_file

        env_file = Path(args.env)
        if env_file.is_file():
            file_env = load_env_file(env_file)
            if args.db is None:
                db_path = file_env.get("ARCHIVE_DB_PATH", db_path)
            if args.backup_dir is None:
                backup_dir = file_env.get("BACKUP_DIR", backup_dir)

    store = Store(db_path)
    pollers = build_pollers_from_config(store, args.config, args.env)
    if not pollers:
        print(json.dumps({"status": "no_enabled_instances"}))
        return 2
    try:
        if args.once:
            summaries = {}
            for poller in pollers:
                summaries[poller.instance_id] = poller.cycle_once(force_full=True)
                poller.adapter.close()
            print(json.dumps({"status": "ok", "db": db_path, "summaries": summaries}, default=str))
            if args.snapshot_after:
                from .backup import create_snapshot

                manifest = create_snapshot(db_path, backup_dir)
                print(json.dumps({
                    "snapshot": manifest["file"],
                    "sha256_16": manifest["sha256"][:16],
                    "integrity": manifest["integrity"],
                    "counts": manifest["counts"],
                }))
            return 0
        threads = []
        for poller in pollers:
            thread = threading.Thread(
                target=poller.run_loop, kwargs={"cycles": args.cycles},
                name=f"poller-{poller.instance_id}", daemon=True,
            )
            thread.start()
            threads.append(thread)
        for thread in threads:
            thread.join()
        for poller in pollers:
            poller.adapter.close()
        return 0
    finally:
        store.close()


if __name__ == "__main__":
    raise SystemExit(main())
