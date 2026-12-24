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
import logging
import threading
import time
import traceback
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

logger = logging.getLogger(__name__)

# Exception types whose messages are code-level (shape/programming errors):
# safe to persist as last_error_detail. Modem/library transport errors may
# embed request URLs, so those stay class-only (see _note_poll_error).
_DETAIL_EXC_TYPES = (AttributeError, TypeError, KeyError, ValueError, IndexError)


def _oldest_first_key(msg) -> tuple[str, int, str, str]:
    """Deterministic chronological key for fetched messages (oldest first).

    Mirrors the store's modem-date derivation (epoch, ISO-like raw, Huawei
    ``YY/MM/DD,HH:MM:SS`` raw) so upsert order never depends on the order
    the modem happens to return pages in.
    """
    raw = msg.modem_date_raw or ""
    epoch = getattr(msg, "modem_date_epoch", None)
    if epoch is not None:
        date_key = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(epoch))
    elif len(raw) >= 19 and raw[4] == "-" and raw[7] == "-":
        date_key = raw[:19]
    elif len(raw) >= 17 and raw[2] == "/" and raw[5] == "/" and raw[8] == ",":
        date_key = f"20{raw[0:2]}-{raw[3:5]}-{raw[6:8]} {raw[9:17]}"
    else:
        date_key = raw
    try:
        index_key = int(msg.modem_index)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        index_key = 0
    return (date_key, index_key, msg.phone or "", msg.content or "")


@dataclass
class PollSettings:
    sms_seconds: int = 60
    status_seconds: int = 60
    full_sync_seconds: int = 300
    page_size: int = 50
    signal_retention_days: int = 30
    send_spacing_seconds: int = 5
    ussd_timeout_seconds: int = 120
    stk_session_timeout_seconds: int = 120
    phonebook_seconds: int = 3600
    modem_cleanup_after_archive: bool = False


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
        self._last_phonebook_at = 0.0
        self._last_clock_at = 0.0
        _ds = store.get_device_state(self.instance_id) or {}
        _tz = _ds.get("clock_tz_offset_seconds")
        self._tz_offset_seconds: int | None = _tz if isinstance(_tz, int) else None
        self._last_sms_check_at = 0.0
        self._last_full_sync_at = 0.0
        self._last_counts: dict[str, int] = {}
        self._error_sigs: dict[str, tuple[str, str]] = {}
        self._last_send_at = 0.0
        self.error_counts: dict[str, int] = {}
        self._batch_id: int | None = None  # message batch of the current cycle (lazy)
        self._stk_sessions: dict[int, dict[str, Any]] = {}  # live STK session states by id
        state = store.get_sync_state(self.instance_id)
        if state:
            if state.get("last_full_sync_at"):
                # sync_state stores epoch; the cadence below runs on monotonic.
                age = max(0.0, time.time() - float(state["last_full_sync_at"]))
                self._last_full_sync_at = time.monotonic() - age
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

    def _derive_tz_offset(self) -> int | None:
        """Estimate modem wall-clock TZ offset from recent arrivals.

        For genuine arrivals, first_seen_at - naive-as-UTC(raw) equals
        -tz_offset plus a small poll lag (>= 0). Bulk-sync rows archived
        long after their modem date scatter widely, so instead of a
        median/spread over everything, pick the 15-minute-grid TZ that
        explains the most deltas with lag in [0, 1800]s.
        """
        deltas = [
            d
            for d in self.store.naive_epoch_deltas(self.instance_id, limit=200)
            if abs(d) <= 15 * 3600
        ]
        if len(deltas) < 3:
            return None
        best_count, best_tz = 0, None
        for tz in range(-14 * 3600, 14 * 3600 + 1, 900):
            count = sum(1 for d in deltas if 0 <= d + tz <= 1800)
            if count > best_count:
                best_count, best_tz = count, tz
        return best_tz if best_count >= 3 else None

    def poll_status_once(self, phonebook_force: bool = False) -> None:
        signal = self.adapter.get_status()
        self.store.add_signal_sample(
            self.instance_id,
            signal,
            retention_days=self.settings.signal_retention_days,
        )
        self._last_status_at = time.monotonic()
        try:
            traffic = self.adapter.get_traffic()
        except Exception:
            # Best-effort tail: a traffic failure must not wedge device_state,
            # phonebook, or clock refreshes (the cycle logs the transition).
            return
        self.store.upsert_traffic(self.instance_id, traffic)
        try:
            device_state = self.adapter.get_device_state()
        except Exception:
            device_state = {}
        if device_state:
            self.store.set_device_state(self.instance_id, device_state)
        now_mono = time.monotonic()
        if phonebook_force or now_mono - self._last_phonebook_at >= self.settings.phonebook_seconds:
            self._last_phonebook_at = now_mono
            try:
                entries = self.adapter.get_phonebook()
                phonebook_ok = True
            except Exception:
                entries, phonebook_ok = [], False
            if phonebook_ok:
                self.store.replace_phonebook(self.instance_id, entries)
        if phonebook_force or now_mono - self._last_clock_at >= self.settings.phonebook_seconds:
            self._last_clock_at = now_mono
            try:
                clock = self.adapter.get_modem_clock()
            except Exception:
                clock = {}
            tz = clock.get("tz_offset_seconds")
            tz_source = "sntp"
            if not isinstance(tz, int):
                tz = self._derive_tz_offset()
                tz_source = "derived" if tz is not None else tz_source
            if isinstance(tz, int):
                self._tz_offset_seconds = tz
                merged = dict(self.store.get_device_state(self.instance_id) or device_state)
                merged["clock_tz_offset_seconds"] = tz
                merged["clock_epoch"] = clock.get("epoch")
                merged["clock_tz_source"] = tz_source
                merged["clock_checked_at"] = int(time.time())
                self.store.set_device_state(self.instance_id, merged)
                self.store.backfill_message_epochs(self.instance_id, tz)

    def _ensure_batch(self, source: str) -> int:
        """One message batch per poller cycle, spanning all boxes (docs/03)."""
        if self._batch_id is None:
            self._batch_id = self.store.start_batch(self.instance_id, source)
        return self._batch_id

    def sync_box_once(
        self, box: str, full: bool = False, batch_id: int | None = None
    ) -> dict[str, int]:
        stats = {"pages": 0, "seen": 0, "created": 0}
        fetched = []
        page = 1
        while page <= 1000:
            messages = self.adapter.get_messages(
                box, page=page, page_size=self.settings.page_size
            )
            if not messages:
                break
            stats["pages"] += 1
            fetched.extend(messages)
            if len(messages) < self.settings.page_size:
                break
            page += 1
        # Deterministic oldest-first upsert: sort the fetched sweep before
        # stamping/upserting so the result never depends on modem page
        # order. If a sync is cut short mid-upsert, the stamped prefix is
        # always the oldest segment, never a random subset.
        fetched.sort(key=_oldest_first_key)
        # Register a batch only when this sync found a message the archive has
        # never seen; otherwise create no batch row and leave stamps alone.
        has_new = any(
            not self.store.message_exists(
                self.instance_id,
                content_hash(
                    self.instance_id, box, m.phone, m.modem_date_raw, m.content
                ),
            )
            for m in fetched
        )
        if batch_id is None:
            if self._batch_id is not None:
                batch_id = self._batch_id
            elif has_new:
                batch_id = self._ensure_batch("full-sync" if full else "count-sync")
        seen_hashes: set[str] = set()
        newly_created: list[str] = []
        for msg in fetched:
            _msg_id, created = self.store.upsert_message(
                self.instance_id, msg, batch_id=batch_id
            )
            stats["seen"] += 1
            stats["created"] += 1 if created else 0
            if created:
                newly_created.append(str(msg.modem_index))
            if full:
                seen_hashes.add(
                    content_hash(
                        self.instance_id, box, msg.phone,
                        msg.modem_date_raw, msg.content,
                    )
                )
        if self.settings.modem_cleanup_after_archive and newly_created:
            # Opt-in cleanup: the archive is already complete for these, so
            # deleting the modem copies can never lose data.
            stats["cleaned"] = self._cleanup_modem_indexes(newly_created)
        if full:
            stats["absent"] = self.store.mark_absent(
                self.instance_id, box, seen_hashes
            )
        if self._tz_offset_seconds is not None:
            stats["epoch_backfilled"] = self.store.backfill_message_epochs(
                self.instance_id, self._tz_offset_seconds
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
            if cmd["type"] == "sms_send" and not self._send_spacing_ok():
                break  # head-of-line: spacing enforced, retry next cycle
            # ussd_start releases any previous open session inside
            # _cmd_ussd_start, so no head-of-line serialization needed here.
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

    def _send_spacing_ok(self) -> bool:
        return (
            time.monotonic() - self._last_send_at
            >= self.settings.send_spacing_seconds
        )

    def _store_captures(self, captures: list | None) -> list[int]:
        return [
            self.store.store_capture(self.instance_id, cap)
            for cap in (captures or [])
        ]

    def _execute_command(self, cmd: dict[str, Any]) -> dict[str, Any]:
        ctype = cmd["type"]
        payload = json.loads(cmd["payload_json"] or "{}")
        caps = self.adapter.capabilities
        if ctype == "sms_send":
            if not caps.supports_send:
                raise NotSupportedError("adapter cannot send SMS")
            return self._cmd_sms_send(cmd, payload)
        if ctype == "ussd_start":
            if not caps.supports_ussd:
                raise NotSupportedError("adapter has no USSD")
            return self._cmd_ussd_start(cmd, payload)
        if ctype == "ussd_reply":
            if not caps.supports_ussd:
                raise NotSupportedError("adapter has no USSD")
            return self._cmd_ussd_reply(cmd, payload)
        if ctype == "ussd_release":
            if not caps.supports_ussd:
                raise NotSupportedError("adapter has no USSD")
            return self._cmd_ussd_release(cmd, payload)
        if ctype == "stk_run":
            if not caps.supports_stk:
                raise NotSupportedError("adapter has no SIM Toolkit")
            return self._cmd_stk_run(cmd, payload)
        if ctype in ("stk_session_start", "stk_session_action", "stk_session_end"):
            if not caps.supports_stk:
                raise NotSupportedError("adapter has no SIM Toolkit")
            if ctype == "stk_session_start":
                return self._cmd_stk_session_start(cmd, payload)
            if ctype == "stk_session_action":
                return self._cmd_stk_session_action(cmd, payload)
            return self._cmd_stk_session_end(cmd, payload)
        if ctype == "poll_now":
            return self._cmd_poll_now(cmd)
        if ctype == "cleanup_modem_copies":
            if not caps.supports_delete:
                raise NotSupportedError("adapter cannot delete messages")
            return self._cmd_cleanup_modem_copies(cmd, payload)
        if ctype == "delete_modem_copy":
            if not caps.supports_delete:
                raise NotSupportedError("adapter cannot delete messages")
            return self._cmd_delete_modem_copy(cmd, payload)
        raise NotSupportedError(f"command type {ctype!r} not implemented")

    # -- command handlers -------------------------------------------------------
    def _cmd_sms_send(self, cmd: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
        to = payload.get("to")
        recipients = [to] if isinstance(to, str) else list(to or [])
        message = str(payload.get("message") or "")
        if not recipients or not message:
            raise ModemError("sms_send missing recipients or message")
        capture_ids = self._store_captures(
            self.adapter.send_sms(recipients, message)
        )
        self._last_send_at = time.monotonic()
        self.store.audit(
            "api", "sms_send", "success",
            instance_id=self.instance_id,
            target=f"command:{cmd['id']}",
            detail=json.dumps(
                {"recipients": len(recipients), "capture_ids": capture_ids}
            ),
        )
        try:
            self.sync_box_once("sent", full=False)
        except Exception:
            pass  # sent-box archive catches up on the next sync regardless
        return {"recipients": len(recipients), "capture_ids": capture_ids}

    def _cmd_ussd_start(self, cmd: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
        code = str(payload.get("code") or "")
        if not code:
            raise ModemError("ussd_start missing code")
        run_id = payload.get("run_id")
        if run_id is None:
            run_id = self.store.create_ussd_run(self.instance_id, code)
            steps: list[dict[str, Any]] = []
            capture_ids: list[int] = []
        else:
            run = self.store.get_ussd_run(int(run_id))
            if run is None:
                raise ModemError("ussd run not found")
            steps = json.loads(run["steps_json"] or "[]")
            capture_ids = json.loads(run["capture_ids"] or "[]")
        prev = self.store.latest_open_ussd_run(self.instance_id)
        if prev is not None and int(prev["id"]) != int(run_id):
            try:
                self._store_captures(self.adapter.ussd_release())
            except Exception:
                pass  # best effort: release prior session before the new send
            if prev["status"] == "running":
                self.store.update_ussd_run(
                    int(prev["id"]), status="released", finished=True
                )
        try:
            capture_ids = [*capture_ids, *self._store_captures(self.adapter.ussd_send(code))]
        except Exception as exc:
            detail = f"{type(exc).__name__}: {exc}"[:300]
            steps.append({"type": "error", "text": detail, "ts": int(time.time())})
            self.store.update_ussd_run(
                int(run_id), status="error", steps=steps,
                error_detail=detail, finished=True,
            )
            raise
        steps.append({"type": "send", "text": code, "ts": int(time.time())})
        self.store.update_ussd_run(
            int(run_id), status="running", steps=steps, capture_ids=capture_ids
        )
        self.store.update_command(cmd["id"], "running", run_id=int(run_id))
        self._poll_ussd_until_update(int(run_id))
        return {"run_id": int(run_id)}

    def _cmd_ussd_reply(self, cmd: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
        run_id = int(payload.get("run_id") or 0)
        text = str(payload.get("text") or "")
        run = self.store.get_ussd_run(run_id)
        if run is None or run["status"] not in ("running", "success"):
            raise ModemError("ussd run not active")
        capture_ids = json.loads(run["capture_ids"] or "[]")
        try:
            capture_ids += self._store_captures(self.adapter.ussd_reply(text))
        except Exception as exc:
            detail = f"{type(exc).__name__}: {exc}"[:300]
            failed_steps = json.loads(run["steps_json"] or "[]")
            failed_steps.append(
                {"type": "error", "text": detail, "ts": int(time.time())}
            )
            self.store.update_ussd_run(
                run_id, status="error", steps=failed_steps,
                error_detail=detail, finished=True,
            )
            raise
        steps = json.loads(run["steps_json"] or "[]")
        steps.append({"type": "reply", "text": text, "ts": int(time.time())})
        self.store.update_ussd_run(
            run_id, status="running", steps=steps, capture_ids=capture_ids
        )
        self._poll_ussd_until_update(run_id)
        return {"run_id": run_id}

    def _cmd_ussd_release(self, cmd: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
        run_id = int(payload.get("run_id") or 0)
        run = self.store.get_ussd_run(run_id)
        if run is None:
            raise ModemError("ussd run not found")
        capture_ids = json.loads(run["capture_ids"] or "[]")
        try:
            capture_ids += self._store_captures(self.adapter.ussd_release())
        except Exception:
            pass
        self.store.update_ussd_run(
            run_id, status="released", capture_ids=capture_ids, finished=True
        )
        return {"run_id": run_id}

    def _poll_ussd_until_update(
        self, run_id: int, attempts: int = 10, delay: float = 1.0
    ) -> None:
        """Poll a just-sent/replied dialog tightly until it produces a step.

        The modem's ussd/get errors until the carrier dialog is ready, and
        normal cycle cadence adds seconds on top of carrier response time.
        Polling ~1s here captures the result as soon as it lands; cycle
        polls continue afterwards until the dialog ends or times out.
        """
        before = self.store.get_ussd_run(run_id)
        n_steps = len(json.loads(before["steps_json"] or "[]")) if before else 0
        for attempt in range(attempts):
            self.poll_ussd_once()
            run = self.store.get_ussd_run(run_id)
            if run is None or run["status"] != "running":
                return
            steps = json.loads(run["steps_json"] or "[]")
            if len(steps) > n_steps:
                return
            if attempt + 1 < attempts:
                time.sleep(delay)

    def poll_ussd_once(self) -> int | None:
        """Advance the active USSD dialog (if any) by one poll."""
        run = self.store.running_ussd_run(self.instance_id)
        if run is None:
            return None
        run_id = int(run["id"])
        steps = json.loads(run["steps_json"] or "[]")
        capture_ids = json.loads(run["capture_ids"] or "[]")
        if int(time.time()) - int(run["started_at"]) > self.settings.ussd_timeout_seconds:
            try:
                capture_ids += self._store_captures(self.adapter.ussd_release())
            except Exception:
                pass
            steps.append({
                "type": "error",
                "text": f"timed out waiting for carrier response ({self.settings.ussd_timeout_seconds}s)",
                "ts": int(time.time()),
            })
            self.store.update_ussd_run(
                run_id, status="timeout", steps=steps,
                error_detail=f"timed out after {self.settings.ussd_timeout_seconds}s waiting for carrier response",
                capture_ids=capture_ids, finished=True,
            )
            self.store.audit(
                "poller", "ussd_timeout", "timeout",
                instance_id=self.instance_id, target=f"ussd_run:{run_id}",
            )
            return run_id
        try:
            result = self.adapter.ussd_poll()
        except Exception as exc:  # transient modem/library errors: retry next cycle
            self.store.update_ussd_run(
                run_id, error_detail=f"{type(exc).__name__}: {exc}"[:300]
            )
            return run_id
        capture_ids += self._store_captures(result.captures)
        if result.content:
            steps.append(
                {"type": "result", "text": result.content, "ts": int(time.time())}
            )
        if not result.has_dialog:
            if not result.content:
                # Empty result (e.g. reply sent after the carrier ended the
                # session): keep the previous final text and say so plainly
                # instead of silently blanking the transcript end.
                steps.append({
                    "type": "error",
                    "text": "No response — session ended (empty result)",
                    "ts": int(time.time()),
                })
                self.store.update_ussd_run(
                    run_id, status="success", steps=steps,
                    final_text=run["final_text"],
                    error_detail="no response — session ended (empty result)",
                    capture_ids=capture_ids, finished=True,
                )
            else:
                self.store.update_ussd_run(
                    run_id, status="success", steps=steps,
                    final_text=result.content, error_detail="",
                    capture_ids=capture_ids, finished=True,
                )
            self.store.audit(
                "poller", "ussd_finish", "success",
                instance_id=self.instance_id, target=f"ussd_run:{run_id}",
            )
        else:
            self.store.update_ussd_run(
                run_id, steps=steps, capture_ids=capture_ids
            )
        return run_id

    def _cmd_stk_run(self, cmd: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
        script = payload.get("script") or []
        run_id = payload.get("run_id")
        if run_id is None:
            run_id = self.store.create_stk_run(self.instance_id, script)
        run_id = int(run_id)
        result = self.adapter.run_stk(script)
        for step in result.steps:
            self.store.add_stk_step(
                run_id, step.seq, step.cmd_type, step.cmd_type_name,
                step.cmd_index, step.text or None, step.items or None,
                step.response_sent, step.raw_capture, self.instance_id,
            )
        self.store.finish_stk_run(run_id, result.status, result.error_detail)
        self.store.audit(
            "api", "stk_run", result.status,
            instance_id=self.instance_id, target=f"command:{cmd['id']}",
            detail=json.dumps({"run_id": run_id, "steps": len(result.steps)}),
        )
        return {
            "run_id": run_id,
            "status": result.status,
            "steps": len(result.steps),
        }

    # -- stateful STK sessions (poller-owned, snapshotted to the store) -------

    def _stk_session_load(self, session_id: int) -> dict[str, Any]:
        if session_id in self._stk_sessions:
            return self._stk_sessions[session_id]
        row = self.store.get_stk_session(session_id)
        if row is None:
            raise ModemError(f"unknown stk session {session_id}")
        state = json.loads(row["state_json"] or "{}")
        self._stk_sessions[session_id] = state
        return state

    def _stk_session_save(
        self,
        session_id: int,
        state: dict[str, Any],
        *,
        status: str = "active",
        error_detail: str | None = None,
        finished: bool = False,
    ) -> None:
        self._stk_sessions[session_id] = state
        self.store.update_stk_session(
            session_id, status=status, state=state,
            error_detail=error_detail, finished=finished,
        )

    @staticmethod
    def _stk_session_finish(state: dict[str, Any]) -> tuple[str, str | None, bool]:
        kind = state.get("kind")
        if kind == "blocked":
            return "error", "blocked_cmdtype", True
        if kind == "ended":
            return "ended", None, True
        return "active", None, False

    def _cmd_stk_session_start(
        self, cmd: dict[str, Any], payload: dict[str, Any]
    ) -> dict[str, Any]:
        session_id = int(payload["session_id"])
        # One live session per modem: a new start releases the previous one.
        for row in self.store.active_stk_sessions(self.instance_id):
            prev_id = int(row["id"])
            if prev_id == session_id:
                continue
            prev: dict[str, Any] = {}
            try:
                prev = self._stk_session_load(prev_id)
                if prev.get("kind") in ("menu", "display", "input"):
                    prev, caps = self.adapter.stk_session_end(prev)
                    self._store_captures(caps)
            except Exception:
                pass
            self._stk_session_save(prev_id, prev, status="ended", finished=True)
        state: dict[str, Any] = {}
        try:
            state, caps = self.adapter.stk_session_start()
            self._store_captures(caps)
        except Exception as exc:
            self._stk_session_save(
                session_id, state, status="error",
                error_detail=f"{type(exc).__name__}: {exc}"[:300], finished=True,
            )
            raise
        status, detail, finished = self._stk_session_finish(state)
        self._stk_session_save(
            session_id, state, status=status, error_detail=detail, finished=finished
        )
        return {"session_id": session_id, "status": status, "kind": state.get("kind")}

    def _cmd_stk_session_action(
        self, cmd: dict[str, Any], payload: dict[str, Any]
    ) -> dict[str, Any]:
        session_id = int(payload["session_id"])
        action = str(payload.get("action") or "")
        state = self._stk_session_load(session_id)
        try:
            if action == "select":
                state, caps = self.adapter.stk_session_select(
                    state, int(payload.get("index") or 0)
                )
            elif action == "input":
                state, caps = self.adapter.stk_session_input(
                    state, str(payload.get("text") or "")
                )
            elif action == "ok":
                state, caps = self.adapter.stk_session_ok(state)
            elif action == "cancel":
                state, caps = self.adapter.stk_session_cancel(state)
            elif action == "back":
                state, caps = self.adapter.stk_session_back(state)
            else:
                raise ModemError(f"unknown stk session action {action!r}")
            self._store_captures(caps)
        except Exception as exc:
            self._stk_session_save(
                session_id, state, status="error",
                error_detail=f"{type(exc).__name__}: {exc}"[:300], finished=True,
            )
            raise
        status, detail, finished = self._stk_session_finish(state)
        self._stk_session_save(
            session_id, state, status=status, error_detail=detail, finished=finished
        )
        return {"session_id": session_id, "status": status, "kind": state.get("kind")}

    def _cmd_stk_session_end(
        self, cmd: dict[str, Any], payload: dict[str, Any]
    ) -> dict[str, Any]:
        session_id = int(payload["session_id"])
        state = self._stk_session_load(session_id)
        try:
            state, caps = self.adapter.stk_session_end(state)
            self._store_captures(caps)
        except Exception:
            pass
        self._stk_session_save(session_id, state, status="ended", finished=True)
        return {"session_id": session_id, "status": "ended"}

    def _expire_stk_sessions(self, now_epoch: int) -> None:
        try:
            rows = self.store.active_stk_sessions(self.instance_id)
        except Exception:
            return
        for row in rows:
            if now_epoch - int(row["updated_at"] or 0) <= self.settings.stk_session_timeout_seconds:
                continue
            session_id = int(row["id"])
            state: dict[str, Any] = {}
            try:
                state = self._stk_session_load(session_id)
                if state.get("kind") in ("menu", "display", "input"):
                    state, caps = self.adapter.stk_session_end(state)
                    self._store_captures(caps)
            except Exception:
                pass
            self._stk_session_save(
                session_id, state, status="expired", finished=True
            )

    def _cmd_poll_now(self, cmd: dict[str, Any]) -> dict[str, Any]:
        """Force an immediate status + sms-check + full sync (UI refresh)."""
        summary: dict[str, Any] = {}
        self.poll_status_once(phonebook_force=True)
        summary["status"] = "ok"
        summary["sms_check"] = self.sms_check_once()
        summary["health"] = self.poll_health_once()
        summary["full_sync"] = self.full_sync_once()
        return summary

    def _cleanup_modem_indexes(self, indexes: list[str]) -> int:
        """Delete modem copies of already-archived messages (opt-in).

        Archive-first: only called with indexes already upserted, so a
        failure leaves the modem copy in place (retroactive sweep retries);
        the archive row is unaffected either way.
        """
        deleted = 0
        for idx in indexes:
            try:
                caps = self.adapter.delete_message(idx)
            except Exception:
                continue
            self._store_captures(caps)
            self.store.set_present_by_modem_index(
                self.instance_id, idx, False
            )
            deleted += 1
        return deleted

    def _cmd_cleanup_modem_copies(
        self, cmd: dict[str, Any], payload: dict[str, Any]
    ) -> dict[str, Any]:
        """Retroactive sweep: delete modem copies for every archived
        message still present on the modem."""
        indexes = self.store.present_modem_indexes(self.instance_id)
        deleted = self._cleanup_modem_indexes(indexes)
        self.store.audit(
            "api", "cleanup_modem_copies", "success",
            instance_id=self.instance_id,
            target=f"deleted:{deleted}/{len(indexes)}",
        )
        return {"deleted": deleted, "attempted": len(indexes)}

    def _cmd_delete_modem_copy(
        self, cmd: dict[str, Any], payload: dict[str, Any]
    ) -> dict[str, Any]:
        message_id = payload.get("message_id")
        row = (
            self.store.get_message(int(message_id))
            if message_id is not None
            else None
        )
        if row is None:
            raise ModemError("message not found")
        capture_ids = self._store_captures(
            self.adapter.delete_message(str(row["modem_index"]))
        )
        self.store.set_present_by_modem_index(
            self.instance_id, str(row["modem_index"]), False
        )
        self.store.audit(
            "api", "delete_modem_copy", "success",
            instance_id=self.instance_id, target=f"message:{message_id}",
        )
        return {
            "message_id": int(message_id),
            "modem_index": str(row["modem_index"]),
            "capture_ids": capture_ids,
        }

    # -- cycle / loop -------------------------------------------------------------
    def _note_poll_error(self, section: str, exc: Exception) -> str | None:
        """Log a section failure once per distinct signature; return storable detail.

        The 2026-12-24 incident ran for ~3 days with only the exception
        class recorded — no message, no traceback — so the failing line
        was unrecoverable after the restart that cleared it. Distinct
        (class, message) signatures log once (with traceback) per section
        until the section succeeds again. Detail text is persisted only
        for shape/programming errors (code-level messages, no URLs or
        bodies); modem/transport errors stay class-only in the DB.
        """
        sig = (type(exc).__name__, str(exc)[:200])
        if self._error_sigs.get(section) != sig:
            self._error_sigs[section] = sig
            logger.error(
                "poll section %s failed: %s: %s",
                section,
                sig[0],
                sig[1],
                exc_info=(type(exc), exc, exc.__traceback__),
            )
        if isinstance(exc, _DETAIL_EXC_TYPES):
            return f"{sig[0]}: {sig[1]}"[:300]
        return None

    def _clear_poll_error(self, section: str) -> None:
        self._error_sigs.pop(section, None)

    def cycle_once(self, force_full: bool = False) -> dict[str, Any]:
        summary: dict[str, Any] = {}
        errors: list[str] = []
        first_detail: str | None = None
        self._batch_id = None
        now_mono = time.monotonic()
        now_epoch = int(time.time())
        self._expire_stk_sessions(now_epoch)
        try:
            if force_full or now_mono - self._last_status_at >= self.settings.status_seconds:
                self.poll_status_once()
                summary["status"] = "ok"
                self._clear_poll_error("status")
        except Exception as exc:
            detail = self._note_poll_error("status", exc)
            if first_detail is None:
                first_detail = detail
            errors.append(type(exc).__name__)
            summary["status"] = {"error": type(exc).__name__}
        try:
            if force_full or now_mono - self._last_sms_check_at >= self.settings.sms_seconds:
                summary["sms_check"] = self.sms_check_once()
                self._clear_poll_error("sms_check")
        except Exception as exc:
            detail = self._note_poll_error("sms_check", exc)
            if first_detail is None:
                first_detail = detail
            errors.append(type(exc).__name__)
            summary["sms_check"] = {"error": type(exc).__name__}
        full_due = (
            force_full
            or now_mono - self._last_full_sync_at >= self.settings.full_sync_seconds
        )
        if full_due:
            try:
                summary["health"] = self.poll_health_once()
                summary["full_sync"] = self.full_sync_once()
                self._clear_poll_error("full_sync")
            except Exception as exc:
                detail = self._note_poll_error("full_sync", exc)
                if first_detail is None:
                    first_detail = detail
                errors.append(type(exc).__name__)
                summary["full_sync"] = {"error": type(exc).__name__}
        try:
            summary["commands_processed"] = self.process_commands_once()
            self._clear_poll_error("commands")
        except Exception as exc:
            detail = self._note_poll_error("commands", exc)
            if first_detail is None:
                first_detail = detail
            errors.append(type(exc).__name__)
        try:
            self.poll_ussd_once()
            self._clear_poll_error("ussd")
        except Exception as exc:
            detail = self._note_poll_error("ussd", exc)
            if first_detail is None:
                first_detail = detail
            errors.append(type(exc).__name__)
        for error_class in errors:
            self.error_counts[error_class] = self.error_counts.get(error_class, 0) + 1
        self.store.record_poll(
            self.instance_id,
            counts=self._last_counts or None,
            error_class=errors[0] if errors else None,
            error_detail=first_detail if errors else None,
            full_sync=bool(full_due and "full_sync" in summary and "error" not in summary.get("full_sync", {})),
        )
        summary["errors"] = errors
        return summary

    def stop(self) -> None:
        self._stop.set()

    def run_loop(self, cycles: int | None = None) -> None:
        done = 0
        while not self._stop.is_set():
            try:
                self.cycle_once()
            except Exception:
                # A poller thread must never die: an escaping exception
                # (e.g. disk-full at record_poll) would leave the API
                # serving stale state forever. Log and retry next loop.
                traceback.print_exc()
                self._stop.wait(5.0)
            done += 1
            if cycles is not None and done >= cycles:
                return
            self._stop.wait(2.0)


def build_pollers_from_config(
    store: Store, config_path: str, env_path: str
) -> list[ModemPoller]:
    instances, env = load_config(config_path, env_path)
    settings = PollSettings()
    try:
        import yaml

        data = yaml.safe_load(open(config_path, encoding="utf-8")) or {}
        for key, value in parse_poll_settings(data).items():
            setattr(settings, key, value)
        archive_cfg = data.get("archive") or {}
        if "modem_cleanup_after_archive" in archive_cfg:
            settings.modem_cleanup_after_archive = bool(
                archive_cfg["modem_cleanup_after_archive"]
            )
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
        poller = ModemPoller(store, adapter, settings)
        pollers.append(poller)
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
