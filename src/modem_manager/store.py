"""SQLite archive store (docs/03-database.md).

Single-writer design: one connection guarded by a lock; the owning
poller writes, the API reads through the same Store object. WAL mode,
forward-only schema list (v1 = full Phase 2/3 schema).

Retention defaults: messages/USSD/STK/captures kept forever; signal
samples pruned by age (default 30 days, captures untouched).
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

from .adapters.base import Message, RawCapture, SignalInfo, TrafficStat

# Sortable modem-date key (ISO string), used as the SECOND ORDER BY criterion
# after first_seen_at: bulk syncs stamp whole batches with one first_seen_at,
# so ties must break by the modem's own date. modem_date_epoch is often NULL
# (naive device-local dates), hence the derived key from modem_date_raw for
# the formats seen in the wild: "YYYY-MM-DD HH:MM:SS" (live B310) and Huawei
# "YY/MM/DD,HH:MM:SS..." .
_MODEM_DATE_KEY = """
(CASE
   WHEN modem_date_epoch IS NOT NULL THEN datetime(modem_date_epoch, 'unixepoch')
   WHEN modem_date_raw GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9] [0-9][0-9]:[0-9][0-9]:[0-9][0-9]*'
     THEN substr(modem_date_raw, 1, 19)
   WHEN modem_date_raw GLOB '[0-9][0-9]/[0-9][0-9]/[0-9][0-9],[0-9][0-9]:[0-9][0-9]:[0-9][0-9]*'
     THEN '20' || substr(modem_date_raw, 1, 2) || '-' || substr(modem_date_raw, 4, 2)
          || '-' || substr(modem_date_raw, 7, 2) || ' ' || substr(modem_date_raw, 10, 8)
   ELSE ''
 END)
"""

_MODEM_WALL_KEY = """
(CASE
   WHEN modem_date_raw GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9] [0-9][0-9]:[0-9][0-9]:[0-9][0-9]*'
     THEN substr(modem_date_raw, 1, 19)
   WHEN modem_date_raw GLOB '[0-9][0-9]/[0-9][0-9]/[0-9][0-9],[0-9][0-9]:[0-9][0-9]:[0-9][0-9]*'
     THEN '20' || substr(modem_date_raw, 1, 2) || '-' || substr(modem_date_raw, 4, 2)
          || '-' || substr(modem_date_raw, 7, 2) || ' ' || substr(modem_date_raw, 10, 8)
   ELSE ''
 END)
"""

MIGRATIONS: list[str] = [
    """
    CREATE TABLE IF NOT EXISTS raw_captures (
        id INTEGER PRIMARY KEY,
        instance_id TEXT NOT NULL,
        endpoint TEXT NOT NULL,
        method TEXT NOT NULL,
        request_body TEXT,
        response_body TEXT NOT NULL,
        http_status INTEGER NOT NULL,
        body_sha256 TEXT NOT NULL,
        captured_at INTEGER NOT NULL,
        UNIQUE(instance_id, body_sha256)
    );
    CREATE INDEX IF NOT EXISTS idx_captures_instance_time
        ON raw_captures(instance_id, captured_at);

    CREATE TABLE IF NOT EXISTS message_batches (
        id INTEGER PRIMARY KEY,
        instance_id TEXT NOT NULL,
        started_at INTEGER NOT NULL,
        source TEXT NOT NULL DEFAULT 'sync'
    );
    CREATE INDEX IF NOT EXISTS idx_batches_instance_time
        ON message_batches(instance_id, started_at);

    CREATE TABLE IF NOT EXISTS messages (
        id INTEGER PRIMARY KEY,
        instance_id TEXT NOT NULL,
        modem_index TEXT NOT NULL,
        box TEXT NOT NULL,
        phone TEXT NOT NULL,
        content TEXT NOT NULL,
        content_hash TEXT NOT NULL,
        raw_capture_id INTEGER REFERENCES raw_captures(id),
        raw_element TEXT,
        modem_date_raw TEXT NOT NULL,
        modem_date_epoch INTEGER,
        read INTEGER NOT NULL DEFAULT 0,
        is_part INTEGER NOT NULL DEFAULT 0,
        concat_ref TEXT,
        part_index INTEGER,
        part_count INTEGER,
        present_on_modem INTEGER NOT NULL DEFAULT 1,
        first_seen_at INTEGER NOT NULL,
        last_seen_at INTEGER NOT NULL,
        batch_id INTEGER REFERENCES message_batches(id),
        user_read_at INTEGER,
        UNIQUE(instance_id, content_hash)
    );
    CREATE INDEX IF NOT EXISTS idx_messages_phone
        ON messages(instance_id, phone, first_seen_at);
    CREATE INDEX IF NOT EXISTS idx_messages_present
        ON messages(instance_id, present_on_modem);
    CREATE INDEX IF NOT EXISTS idx_messages_first_seen
        ON messages(first_seen_at);

    CREATE TABLE IF NOT EXISTS ussd_runs (
        id INTEGER PRIMARY KEY,
        instance_id TEXT NOT NULL,
        code TEXT NOT NULL,
        status TEXT NOT NULL,
        steps_json TEXT NOT NULL DEFAULT '[]',
        final_text TEXT,
        source TEXT NOT NULL DEFAULT 'api',
        error_detail TEXT,
        started_at INTEGER NOT NULL,
        finished_at INTEGER,
        capture_ids TEXT NOT NULL DEFAULT '[]'
    );
    CREATE INDEX IF NOT EXISTS idx_ussd_instance
        ON ussd_runs(instance_id, started_at);

    CREATE TABLE IF NOT EXISTS stk_runs (
        id INTEGER PRIMARY KEY,
        instance_id TEXT NOT NULL,
        script_json TEXT NOT NULL,
        status TEXT NOT NULL,
        source TEXT NOT NULL DEFAULT 'api',
        error_detail TEXT,
        started_at INTEGER NOT NULL,
        finished_at INTEGER
    );
    CREATE TABLE IF NOT EXISTS stk_steps (
        id INTEGER PRIMARY KEY,
        run_id INTEGER NOT NULL REFERENCES stk_runs(id),
        seq INTEGER NOT NULL,
        cmd_type INTEGER,
        cmd_type_name TEXT,
        cmd_index INTEGER,
        text TEXT,
        items_json TEXT,
        response_sent_json TEXT,
        raw_capture_id INTEGER REFERENCES raw_captures(id),
        ts INTEGER NOT NULL,
        UNIQUE(run_id, seq)
    );
    CREATE INDEX IF NOT EXISTS idx_stk_steps_run ON stk_steps(run_id, seq);

    CREATE TABLE IF NOT EXISTS stk_sessions (
        id INTEGER PRIMARY KEY,
        instance_id TEXT NOT NULL,
        status TEXT NOT NULL,
        state_json TEXT NOT NULL DEFAULT '{}',
        error_detail TEXT,
        started_at INTEGER NOT NULL,
        updated_at INTEGER NOT NULL,
        finished_at INTEGER
    );
    CREATE INDEX IF NOT EXISTS idx_stk_sessions_instance
        ON stk_sessions(instance_id, id DESC);

    CREATE TABLE IF NOT EXISTS signal_samples (
        id INTEGER PRIMARY KEY,
        instance_id TEXT NOT NULL,
        ts INTEGER NOT NULL,
        rsrp_dbm INTEGER,
        rsrq_db REAL,
        sinr_db REAL,
        rssi_dbm INTEGER,
        signal_bars INTEGER,
        network_type TEXT,
        band TEXT,
        cell_id TEXT,
        pci TEXT,
        plmn TEXT,
        operator TEXT,
        raw_capture_id INTEGER REFERENCES raw_captures(id),
        status_capture_id INTEGER REFERENCES raw_captures(id)
    );
    CREATE INDEX IF NOT EXISTS idx_signal_instance_ts
        ON signal_samples(instance_id, ts);

    CREATE TABLE IF NOT EXISTS traffic_stats (
        instance_id TEXT NOT NULL,
        period_start TEXT NOT NULL,
        up_bytes INTEGER,
        down_bytes INTEGER,
        total_bytes INTEGER,
        session_up_bytes INTEGER,
        session_down_bytes INTEGER,
        rate_up_bps INTEGER,
        rate_down_bps INTEGER,
        session_connect_seconds INTEGER,
        total_connect_seconds INTEGER,
        captured_at INTEGER NOT NULL,
        raw_capture_id INTEGER REFERENCES raw_captures(id),
        PRIMARY KEY(instance_id, period_start)
    );

    CREATE TABLE IF NOT EXISTS device_info (
        instance_id TEXT PRIMARY KEY,
        model TEXT,
        firmware TEXT,
        updated_at INTEGER NOT NULL
    );

    CREATE TABLE IF NOT EXISTS device_state (
        instance_id TEXT PRIMARY KEY,
        state_json TEXT NOT NULL,
        updated_at INTEGER NOT NULL
    );

    CREATE TABLE IF NOT EXISTS contacts (
        instance_id TEXT NOT NULL,
        number TEXT NOT NULL,
        name TEXT NOT NULL DEFAULT '',
        updated_at INTEGER NOT NULL,
        PRIMARY KEY(instance_id, number)
    );

    CREATE TABLE IF NOT EXISTS audit_events (
        id INTEGER PRIMARY KEY,
        ts INTEGER NOT NULL,
        instance_id TEXT,
        actor TEXT NOT NULL,
        action TEXT NOT NULL,
        target TEXT,
        result TEXT NOT NULL,
        detail TEXT
    );

    CREATE TABLE IF NOT EXISTS sync_state (
        instance_id TEXT PRIMARY KEY,
        last_poll_at INTEGER,
        last_full_sync_at INTEGER,
        last_count_json TEXT,
        consecutive_errors INTEGER NOT NULL DEFAULT 0,
        last_error_class TEXT,
        last_error_detail TEXT
    );

    CREATE TABLE IF NOT EXISTS commands (
        id INTEGER PRIMARY KEY,
        instance_id TEXT NOT NULL,
        type TEXT NOT NULL,
        payload_json TEXT NOT NULL DEFAULT '{}',
        status TEXT NOT NULL DEFAULT 'queued',
        result_json TEXT,
        error_detail TEXT,
        idempotency_key TEXT,
        run_id INTEGER,
        created_at INTEGER NOT NULL,
        updated_at INTEGER NOT NULL,
        UNIQUE(instance_id, idempotency_key)
    );
    CREATE INDEX IF NOT EXISTS idx_commands_queue
        ON commands(instance_id, status, created_at);
    """
]


def _now() -> int:
    return int(time.time())


def capture_sha(endpoint: str, request_body: str | None, response_body: str) -> str:
    material = f"{endpoint}|{request_body or ''}|{response_body}"
    return hashlib.sha256(material.encode("utf-8", "replace")).hexdigest()


def content_hash(
    instance_id: str, box: str, phone: str, modem_date_raw: str, content: str
) -> str:
    material = f"{instance_id}|{box}|{phone}|{modem_date_raw}|{content}"
    return hashlib.sha256(material.encode("utf-8", "replace")).hexdigest()


class Store:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(
            str(self.path), check_same_thread=False
        )
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.execute("PRAGMA foreign_keys=ON")
            # Rename pull-era schema before migrations create message_batches:
            # renaming the referenced table/column carries rows + FKs over.
            existing_tables = {
                r[0] for r in self._conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
            for old_name in ("pull_batches", "sync_batches"):
                if old_name in existing_tables and "message_batches" not in existing_tables:
                    self._conn.execute(
                        f"ALTER TABLE {old_name} RENAME TO message_batches"
                    )
                    break
            existing_cols = {
                r[1] for r in self._conn.execute("PRAGMA table_info(messages)")
            }
            if "pull_id" in existing_cols and "batch_id" not in existing_cols:
                self._conn.execute(
                    "ALTER TABLE messages RENAME COLUMN pull_id TO batch_id"
                )
            self._conn.commit()
            for migration in MIGRATIONS:
                self._conn.executescript(migration)
            self._conn.commit()
            cols = {r[1] for r in self._conn.execute("PRAGMA table_info(messages)")}
            if "batch_id" not in cols:  # pre-batch databases
                self._conn.execute(
                    "ALTER TABLE messages ADD COLUMN batch_id INTEGER "
                    "REFERENCES message_batches(id)"
                )
            if "user_read_at" not in cols:
                # Our-UI read overlay (see mark_conversation_read); sync never clears it.
                self._conn.execute(
                    "ALTER TABLE messages ADD COLUMN user_read_at INTEGER"
                )
            tcols = {
                r[1]
                for r in self._conn.execute("PRAGMA table_info(traffic_stats)")
            }
            for col in (
                "session_up_bytes", "session_down_bytes",
                "rate_up_bps", "rate_down_bps",
                "session_connect_seconds", "total_connect_seconds",
            ):
                if col not in tcols:
                    self._conn.execute(
                        f"ALTER TABLE traffic_stats ADD COLUMN {col} INTEGER"
                    )
            scols = {
                r[1]
                for r in self._conn.execute("PRAGMA table_info(signal_samples)")
            }
            if "pci" not in scols:
                self._conn.execute(
                    "ALTER TABLE signal_samples ADD COLUMN pci TEXT"
                )
            sycols = {
                r[1]
                for r in self._conn.execute("PRAGMA table_info(sync_state)")
            }
            if "last_error_detail" not in sycols:
                self._conn.execute(
                    "ALTER TABLE sync_state ADD COLUMN last_error_detail TEXT"
                )
            self._conn.execute("DROP INDEX IF EXISTS idx_messages_pull")
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_messages_batch "
                "ON messages(instance_id, batch_id)"
            )
            self._conn.commit()
            self._backfill_legacy_batches()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # -- captures -----------------------------------------------------------
    def store_capture(
        self, instance_id: str, cap: RawCapture, ts: int | None = None
    ) -> int:
        """Insert (deduped by body sha) and return capture id."""
        sha = capture_sha(cap.endpoint, cap.request_body, cap.response_body)
        with self._lock:
            self._conn.execute(
                """
                INSERT OR IGNORE INTO raw_captures
                    (instance_id, endpoint, method, request_body,
                     response_body, http_status, body_sha256, captured_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    instance_id, cap.endpoint, cap.method, cap.request_body,
                    cap.response_body, cap.http_status, sha, ts or _now(),
                ),
            )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT id FROM raw_captures WHERE instance_id=? AND body_sha256=?",
                (instance_id, sha),
            ).fetchone()
            return int(row["id"])

    def get_capture(self, capture_id: int) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM raw_captures WHERE id=?", (capture_id,)
            ).fetchone()
        return dict(row) if row else None

    def capture_count(self, instance_id: str | None = None) -> int:
        with self._lock:
            if instance_id:
                row = self._conn.execute(
                    "SELECT COUNT(*) AS n FROM raw_captures WHERE instance_id=?",
                    (instance_id,),
                ).fetchone()
            else:
                row = self._conn.execute(
                    "SELECT COUNT(*) AS n FROM raw_captures"
                ).fetchone()
        return int(row["n"])

    # -- messages -------------------------------------------------------------
    def start_batch(
        self, instance_id: str, source: str = "sync", ts: int | None = None
    ) -> int:
        """Open a message batch; returns its id (monotonic per store).

        One batch spans a whole poller cycle's message sync (all boxes), so
        batch order never interleaves inbox/sent by box-fetch sequence.
        """
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO message_batches (instance_id, started_at, source) "
                "VALUES (?, ?, ?)",
                (instance_id, ts or _now(), source),
            )
            self._conn.commit()
            return int(cur.lastrowid)

    def _backfill_legacy_batches(self) -> None:
        """Stamp pre-batch rows with one legacy-backfill batch per instance."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT instance_id, MIN(first_seen_at) AS first_ts "
                "FROM messages WHERE batch_id IS NULL GROUP BY instance_id"
            ).fetchall()
            for row in rows:
                cur = self._conn.execute(
                    "INSERT INTO message_batches (instance_id, started_at, source) "
                    "VALUES (?, ?, 'legacy-backfill')",
                    (row["instance_id"], int(row["first_ts"] or _now())),
                )
                self._conn.execute(
                    "UPDATE messages SET batch_id=? "
                    "WHERE instance_id=? AND batch_id IS NULL",
                    (int(cur.lastrowid), row["instance_id"]),
                )
            if rows:
                self._conn.commit()

    def message_exists(self, instance_id: str, content_hash_value: str) -> bool:
        with self._lock:
            return self._conn.execute(
                "SELECT 1 FROM messages WHERE instance_id=? AND content_hash=?",
                (instance_id, content_hash_value),
            ).fetchone() is not None

    def upsert_message(
        self, instance_id: str, msg: Message, ts: int | None = None,
        batch_id: int | None = None,
    ) -> tuple[int, bool]:
        """Returns (archive id, created). Created drives received counters."""
        ts = ts or _now()
        chash = content_hash(
            instance_id, msg.box, msg.phone, msg.modem_date_raw, msg.content
        )
        capture_id = (
            self.store_capture(instance_id, msg.raw_capture, ts)
            if msg.raw_capture is not None
            else None
        )
        with self._lock:
            exists = self._conn.execute(
                "SELECT id FROM messages WHERE instance_id=? AND content_hash=?",
                (instance_id, chash),
            ).fetchone()
            self._conn.execute(
                """
                INSERT INTO messages
                    (instance_id, modem_index, box, phone, content, content_hash,
                     raw_capture_id, raw_element, modem_date_raw, modem_date_epoch,
                     read, is_part, concat_ref, part_index, part_count,
                     batch_id, present_on_modem, first_seen_at, last_seen_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
                ON CONFLICT(instance_id, content_hash) DO UPDATE SET
                    modem_index=excluded.modem_index,
                    read=excluded.read,
                    last_seen_at=excluded.last_seen_at,
                    present_on_modem=1,
                    raw_capture_id=COALESCE(excluded.raw_capture_id, messages.raw_capture_id),
                    raw_element=COALESCE(excluded.raw_element, messages.raw_element)
                """,
                (
                    instance_id, msg.modem_index, msg.box, msg.phone, msg.content,
                    chash, capture_id, msg.raw_element, msg.modem_date_raw,
                    msg.modem_date_epoch, 1 if msg.read else 0,
                    1 if msg.is_part else 0, msg.concat_ref, msg.part_index,
                    msg.part_count, batch_id, ts, ts,
                ),
            )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT id FROM messages WHERE instance_id=? AND content_hash=?",
                (instance_id, chash),
            ).fetchone()
            return int(row["id"]), exists is None

    def present_modem_indexes(self, instance_id: str) -> list[str]:
        """Modem indexes of archived messages still present on the modem,
        oldest first (retroactive cleanup sweep input)."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT modem_index FROM messages WHERE instance_id=? "
                "AND present_on_modem=1 AND modem_index IS NOT NULL "
                "ORDER BY batch_id, modem_date_raw, id",
                (instance_id,),
            ).fetchall()
        return [str(r[0]) for r in rows]

    def mark_absent(
        self, instance_id: str, box: str, seen_hashes: set[str]
    ) -> int:
        """Full-sync reconciliation: rows not seen flip present_on_modem=0."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, content_hash FROM messages "
                "WHERE instance_id=? AND box=? AND present_on_modem=1",
                (instance_id, box),
            ).fetchall()
            absent = [r["id"] for r in rows if r["content_hash"] not in seen_hashes]
            for row_id in absent:
                self._conn.execute(
                    "UPDATE messages SET present_on_modem=0 WHERE id=?", (row_id,)
                )
            self._conn.commit()
            return len(absent)

    def message_hashes(self, instance_id: str, box: str) -> set[str]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT content_hash FROM messages WHERE instance_id=? AND box=?",
                (instance_id, box),
            ).fetchall()
        return {r["content_hash"] for r in rows}

    def get_message(self, message_id: int) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM messages WHERE id=?", (message_id,)
            ).fetchone()
        return dict(row) if row else None

    def list_messages(
        self,
        instance: str | None = None,
        phone: str | None = None,
        box: str | None = None,
        q: str | None = None,
        since: int | None = None,
        until: int | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[int, list[dict[str, Any]]]:
        clauses, params = [], []
        if instance:
            clauses.append("instance_id=?")
            params.append(instance)
        if phone:
            clauses.append("phone=?")
            params.append(phone)
        if box:
            clauses.append("box=?")
            params.append(box)
        if q:
            clauses.append("content LIKE ?")
            params.append(f"%{q}%")
        if since is not None:
            clauses.append("COALESCE(modem_date_epoch, first_seen_at) >= ?")
            params.append(since)
        if until is not None:
            clauses.append("COALESCE(modem_date_epoch, first_seen_at) <= ?")
            params.append(until)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._lock:
            total = int(
                self._conn.execute(
                    f"SELECT COUNT(*) AS n FROM messages {where}", params
                ).fetchone()["n"]
            )
            rows = self._conn.execute(
                f"SELECT * FROM messages {where} "
                f"ORDER BY batch_id DESC, {_MODEM_DATE_KEY} DESC, first_seen_at DESC, id DESC LIMIT ? OFFSET ?",
                [*params, limit, offset],
            ).fetchall()
        return total, [dict(r) for r in rows]

    def _conversation_where(
        self, instance: str | None, q: str | None, phone: str | None = None
    ) -> tuple[str, list[Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if instance:
            clauses.append("instance_id=?")
            params.append(instance)
        if phone:
            clauses.append("phone=?")
            params.append(phone)
        if q:
            clauses.append(
                "(phone LIKE ? OR EXISTS (SELECT 1 FROM messages m2 "
                "WHERE m2.instance_id = messages.instance_id "
                "AND m2.phone = messages.phone AND m2.content LIKE ?))"
            )
            params += [f"%{q}%", f"%{q}%"]
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        return where, params

    def conversations(
        self,
        instance: str | None = None,
        q: str | None = None,
        phone: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        """Conversation groups keyed by (instance, counterpart number).

        Latest activity first; preview and unread are per group, never
        mixed across modems that happen to share a correspondent.
        """
        where, params = self._conversation_where(instance, q, phone)
        with self._lock:
            rows = self._conn.execute(
                f"""
                SELECT instance_id, phone, COUNT(*) AS count,
                       MAX(first_seen_at) AS last_at,
                       MAX(batch_id) AS last_batch,
                       MAX({_MODEM_WALL_KEY}) AS last_modem_at,
                       SUM(CASE WHEN read=0 AND user_read_at IS NULL
                                THEN 1 ELSE 0 END) AS unread
                FROM messages {where}
                GROUP BY instance_id, phone
                ORDER BY last_batch DESC, last_modem_at DESC, last_at DESC, phone ASC LIMIT ? OFFSET ?
                """,
                [*params, limit, offset],
            ).fetchall()
            out = []
            for row in rows:
                preview_row = self._conn.execute(
                    "SELECT content FROM messages "
                    "WHERE instance_id=? AND phone=? "
                    f"ORDER BY batch_id DESC, {_MODEM_DATE_KEY} DESC, first_seen_at DESC, id DESC LIMIT 1",
                    (row["instance_id"], row["phone"]),
                ).fetchone()
                preview = preview_row["content"][:80] if preview_row else ""
                out.append(
                    {
                        "instance_id": row["instance_id"],
                        "phone": row["phone"],
                        "count": int(row["count"]),
                        "unread": int(row["unread"] or 0),
                        "last_at": int(row["last_at"]),
                        "last_modem_at": row["last_modem_at"],
                        "last_preview": preview,
                    }
                )
        return out

    def conversations_total(
        self, instance: str | None = None, q: str | None = None, phone: str | None = None
    ) -> int:
        where, params = self._conversation_where(instance, q, phone)
        with self._lock:
            row = self._conn.execute(
                f"SELECT COUNT(*) AS n FROM (SELECT 1 FROM messages {where} "
                "GROUP BY instance_id, phone)",
                params,
            ).fetchone()
        return int(row["n"])

    def distinct_phones(self, instance: str | None = None) -> list[str]:
        """Counterpart numbers present in the archive (for filter dropdowns)."""
        where = "WHERE instance_id=?" if instance else ""
        params = [instance] if instance else []
        with self._lock:
            rows = self._conn.execute(
                f"SELECT DISTINCT phone FROM messages {where} ORDER BY phone",
                params,
            ).fetchall()
        return [r["phone"] for r in rows]

    def archived_counts(self, instance_id: str) -> dict[str, int]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT box, COUNT(*) AS n FROM messages "
                "WHERE instance_id=? GROUP BY box",
                (instance_id,),
            ).fetchall()
        return {r["box"]: int(r["n"]) for r in rows}

    def set_present_by_modem_index(
        self, instance_id: str, modem_index: str, present: bool
    ) -> int:
        with self._lock:
            cur = self._conn.execute(
                "UPDATE messages SET present_on_modem=? "
                "WHERE instance_id=? AND modem_index=?",
                (1 if present else 0, instance_id, modem_index),
            )
            self._conn.commit()
            return cur.rowcount

    # -- signal / traffic / device ---------------------------------------------
    def add_signal_sample(
        self,
        instance_id: str,
        signal: SignalInfo,
        ts: int | None = None,
        retention_days: int = 30,
    ) -> int:
        ts = ts or _now()
        cap_id = (
            self.store_capture(instance_id, signal.raw_capture, ts)
            if signal.raw_capture is not None
            else None
        )
        status_cap_id = (
            self.store_capture(instance_id, signal.status_capture, ts)
            if signal.status_capture is not None
            else None
        )
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT INTO signal_samples
                    (instance_id, ts, rsrp_dbm, rsrq_db, sinr_db, rssi_dbm,
                     signal_bars, network_type, band, cell_id, pci, plmn, operator,
                     raw_capture_id, status_capture_id)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    instance_id, ts, signal.rsrp_dbm, signal.rsrq_db,
                    signal.sinr_db, signal.rssi_dbm, signal.signal_bars,
                    signal.network_type, signal.band, signal.cell_id, signal.pci,
                    signal.plmn, signal.operator, cap_id, status_cap_id,
                ),
            )
            cutoff = ts - retention_days * 86400
            self._conn.execute(
                "DELETE FROM signal_samples WHERE instance_id=? AND ts<?",
                (instance_id, cutoff),
            )
            self._conn.commit()
            return int(cur.lastrowid)

    def latest_signal(self, instance_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM signal_samples WHERE instance_id=? "
                "ORDER BY ts DESC, id DESC LIMIT 1",
                (instance_id,),
            ).fetchone()
        return dict(row) if row else None

    def signal_history(
        self, instance_id: str, since: int, limit: int = 500
    ) -> list[dict[str, Any]]:
        with self._lock:
            # Newest `limit` rows in the window, returned oldest→newest: the
            # UI's "latest sample" is the last element, and a plain
            # ASC+LIMIT would silently freeze it at the window's oldest rows
            # once the window holds more than `limit` samples.
            rows = self._conn.execute(
                "SELECT * FROM (SELECT * FROM signal_samples "
                "WHERE instance_id=? AND ts>=? "
                "ORDER BY ts DESC, id DESC LIMIT ?) "
                "ORDER BY ts ASC, id ASC",
                (instance_id, since, limit),
            ).fetchall()
        return [dict(r) for r in rows]

    def upsert_traffic(
        self, instance_id: str, traffic: TrafficStat, ts: int | None = None
    ) -> None:
        if traffic.period_start is None:
            return
        ts = ts or _now()
        cap_id = (
            self.store_capture(instance_id, traffic.raw_capture, ts)
            if traffic.raw_capture is not None
            else None
        )
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO traffic_stats
                    (instance_id, period_start, up_bytes, down_bytes,
                     total_bytes, session_up_bytes, session_down_bytes,
                     rate_up_bps, rate_down_bps,
                     session_connect_seconds, total_connect_seconds,
                     captured_at, raw_capture_id)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(instance_id, period_start) DO UPDATE SET
                    up_bytes=excluded.up_bytes,
                    down_bytes=excluded.down_bytes,
                    total_bytes=excluded.total_bytes,
                    session_up_bytes=excluded.session_up_bytes,
                    session_down_bytes=excluded.session_down_bytes,
                    rate_up_bps=excluded.rate_up_bps,
                    rate_down_bps=excluded.rate_down_bps,
                    session_connect_seconds=excluded.session_connect_seconds,
                    total_connect_seconds=excluded.total_connect_seconds,
                    captured_at=excluded.captured_at,
                    raw_capture_id=excluded.raw_capture_id
                """,
                (
                    instance_id, traffic.period_start, traffic.up_bytes,
                    traffic.down_bytes, traffic.total_bytes,
                    traffic.session_up_bytes, traffic.session_down_bytes,
                    traffic.rate_up_bps, traffic.rate_down_bps,
                    traffic.session_connect_seconds,
                    traffic.total_connect_seconds, ts, cap_id,
                ),
            )
            self._conn.commit()

    def latest_traffic(self, instance_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM traffic_stats WHERE instance_id=? "
                "ORDER BY period_start DESC LIMIT 1",
                (instance_id,),
            ).fetchone()
        return dict(row) if row else None

    def upsert_device_info(
        self, instance_id: str, model: str | None, firmware: str | None
    ) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO device_info (instance_id, model, firmware, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(instance_id) DO UPDATE SET
                    model=excluded.model, firmware=excluded.firmware,
                    updated_at=excluded.updated_at
                """,
                (instance_id, model, firmware, _now()),
            )
            self._conn.commit()

    def get_device_info(self, instance_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM device_info WHERE instance_id=?", (instance_id,)
            ).fetchone()
        return dict(row) if row else None

    # -- sync state / audit -------------------------------------------------------
    def record_poll(
        self,
        instance_id: str,
        counts: dict[str, Any] | None = None,
        error_class: str | None = None,
        error_detail: str | None = None,
        full_sync: bool = False,
    ) -> None:
        ts = _now()
        with self._lock:
            row = self._conn.execute(
                "SELECT consecutive_errors FROM sync_state WHERE instance_id=?",
                (instance_id,),
            ).fetchone()
            errors = 0 if error_class is None else (row["consecutive_errors"] + 1 if row else 1)
            self._conn.execute(
                """
                INSERT INTO sync_state
                    (instance_id, last_poll_at, last_full_sync_at,
                     last_count_json, consecutive_errors, last_error_class,
                     last_error_detail)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(instance_id) DO UPDATE SET
                    last_poll_at=excluded.last_poll_at,
                    last_full_sync_at=CASE WHEN ? THEN excluded.last_poll_at
                                           ELSE sync_state.last_full_sync_at END,
                    last_count_json=COALESCE(excluded.last_count_json,
                                             sync_state.last_count_json),
                    consecutive_errors=excluded.consecutive_errors,
                    last_error_class=excluded.last_error_class,
                    last_error_detail=excluded.last_error_detail
                """,
                (
                    instance_id, ts, ts if full_sync else None,
                    json.dumps(counts) if counts is not None else None,
                    errors, error_class, error_detail, 1 if full_sync else 0,
                ),
            )
            self._conn.commit()

    def get_sync_state(self, instance_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM sync_state WHERE instance_id=?", (instance_id,)
            ).fetchone()
        return dict(row) if row else None

    def set_device_state(
        self, instance_id: str, state: dict[str, Any], ts: int | None = None
    ) -> None:
        """Latest adapter-reported device state snapshot (JSON), replaced per poll."""
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO device_state (instance_id, state_json, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(instance_id) DO UPDATE SET
                    state_json=excluded.state_json,
                    updated_at=excluded.updated_at
                """,
                (instance_id, json.dumps(state, sort_keys=True), ts or _now()),
            )
            self._conn.commit()

    def get_device_state(self, instance_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT state_json FROM device_state WHERE instance_id=?",
                (instance_id,),
            ).fetchone()
        if row is None:
            return None
        try:
            loaded = json.loads(row["state_json"])
        except (TypeError, ValueError):
            return None
        return loaded if isinstance(loaded, dict) else None

    def replace_phonebook(
        self, instance_id: str, entries: list[dict[str, Any]], ts: int | None = None
    ) -> int:
        """Replace an instance's phonebook snapshot (modem is source of truth)."""
        ts = ts or _now()
        with self._lock:
            self._conn.execute(
                "DELETE FROM contacts WHERE instance_id=?", (instance_id,)
            )
            self._conn.executemany(
                "INSERT OR IGNORE INTO contacts (instance_id, number, name, updated_at)"
                " VALUES (?, ?, ?, ?)",
                [
                    (instance_id, str(e["number"]), str(e.get("name") or ""), ts)
                    for e in entries
                    if e.get("number")
                ],
            )
            self._conn.commit()
        return len(entries)

    def naive_epoch_deltas(self, instance_id: str, limit: int = 25) -> list[int]:
        """first_seen_at - naive-as-UTC(modem_date_raw) for recent epoch-less rows."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT first_seen_at, "
                "CAST(strftime('%s', modem_date_raw) AS INTEGER) AS naive "
                "FROM messages WHERE instance_id=? AND modem_date_epoch IS NULL "
                "AND first_seen_at >= ? "
                "AND modem_date_raw GLOB "
                "'[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9] "
                "[0-9][0-9]:[0-9][0-9]:[0-9][0-9]*' "
                "ORDER BY first_seen_at DESC LIMIT ?",
                (instance_id, _now() - 172800, limit),
            ).fetchall()
        return [int(r["first_seen_at"]) - int(r["naive"]) for r in rows if r["naive"] is not None]

    def backfill_message_epochs(self, instance_id: str, tz_offset_seconds: int) -> int:
        """Fill modem_date_epoch for ISO-like naive modem dates (true epoch).

        epoch = naive-as-UTC(raw) - tz_offset. Rows that already carry an
        epoch (adapter-parsed) and non-ISO raw formats stay untouched.
        """
        with self._lock:
            cur = self._conn.execute(
                "UPDATE messages SET modem_date_epoch = "
                "CAST(strftime('%s', modem_date_raw) AS INTEGER) - ? "
                "WHERE instance_id=? AND modem_date_epoch IS NULL "
                "AND modem_date_raw GLOB "
                "'[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9] "
                "[0-9][0-9]:[0-9][0-9]:[0-9][0-9]*'",
                (int(tz_offset_seconds), instance_id),
            )
            self._conn.commit()
        return cur.rowcount

    def list_contacts(self, instance_id: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            if instance_id:
                rows = self._conn.execute(
                    "SELECT instance_id, number, name FROM contacts"
                    " WHERE instance_id=? ORDER BY name, number",
                    (instance_id,),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT instance_id, number, name FROM contacts"
                    " ORDER BY instance_id, name, number"
                ).fetchall()
        return [dict(r) for r in rows]

    def audit(
        self,
        actor: str,
        action: str,
        result: str,
        instance_id: str | None = None,
        target: str | None = None,
        detail: str | None = None,
    ) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO audit_events "
                "(ts, instance_id, actor, action, target, result, detail) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (_now(), instance_id, actor, action, target, result, detail),
            )
            self._conn.commit()

    # -- commands (poller queue, docs/04) ---------------------------------------
    def enqueue_command(
        self,
        instance_id: str,
        cmd_type: str,
        payload: dict[str, Any],
        idempotency_key: str | None = None,
        actor: str = "api",
    ) -> tuple[int, bool]:
        """Returns (command id, created). Idempotent replays return original."""
        ts = _now()
        with self._lock:
            if idempotency_key:
                row = self._conn.execute(
                    "SELECT id FROM commands WHERE instance_id=? AND idempotency_key=?",
                    (instance_id, idempotency_key),
                ).fetchone()
                if row:
                    return int(row["id"]), False
            cur = self._conn.execute(
                """
                INSERT INTO commands
                    (instance_id, type, payload_json, status, idempotency_key,
                     created_at, updated_at)
                VALUES (?, ?, ?, 'queued', ?, ?, ?)
                """,
                (instance_id, cmd_type, json.dumps(payload), idempotency_key, ts, ts),
            )
            self._conn.commit()
            return int(cur.lastrowid), True

    def get_command(self, command_id: int) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM commands WHERE id=?", (command_id,)
            ).fetchone()
        return dict(row) if row else None

    def next_queued_commands(
        self, instance_id: str, limit: int = 10
    ) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM commands WHERE instance_id=? AND status='queued' "
                "ORDER BY created_at ASC, id ASC LIMIT ?",
                (instance_id, limit),
            ).fetchall()
        return [dict(r) for r in rows]

    def update_command(
        self,
        command_id: int,
        status: str,
        result: dict[str, Any] | None = None,
        error_detail: str | None = None,
        run_id: int | None = None,
    ) -> None:
        with self._lock:
            self._conn.execute(
                """
                UPDATE commands SET status=?, result_json=?,
                    error_detail=?, run_id=COALESCE(?, run_id), updated_at=?
                WHERE id=?
                """,
                (
                    status,
                    json.dumps(result) if result is not None else None,
                    error_detail, run_id, _now(), command_id,
                ),
            )
            self._conn.commit()

    def command_counts(self, instance_id: str, cmd_type: str, status: str) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS n FROM commands WHERE instance_id=? "
                "AND type=? AND status=?",
                (instance_id, cmd_type, status),
            ).fetchone()
        return int(row["n"])

    # -- USSD runs ----------------------------------------------------------------
    def create_ussd_run(
        self, instance_id: str, code: str, source: str = "api", status: str = "running"
    ) -> int:
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO ussd_runs "
                "(instance_id, code, status, source, started_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (instance_id, code, status, source, _now()),
            )
            self._conn.commit()
            return int(cur.lastrowid)

    def get_ussd_run(self, run_id: int) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM ussd_runs WHERE id=?", (run_id,)
            ).fetchone()
        return dict(row) if row else None

    def running_ussd_run(self, instance_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM ussd_runs WHERE instance_id=? AND status='running' "
                "ORDER BY started_at ASC LIMIT 1",
                (instance_id,),
            ).fetchone()
        return dict(row) if row else None

    def latest_open_ussd_run(self, instance_id: str) -> dict[str, Any] | None:
        """Most recent run whose modem session may still be open."""
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM ussd_runs WHERE instance_id=? "
                "AND status IN ('running','success') ORDER BY id DESC LIMIT 1",
                (instance_id,),
            ).fetchone()
        return dict(row) if row else None

    def update_ussd_run(
        self,
        run_id: int,
        status: str | None = None,
        steps: list[dict[str, Any]] | None = None,
        final_text: str | None = None,
        error_detail: str | None = None,
        capture_ids: list[int] | None = None,
        finished: bool = False,
    ) -> None:
        assignments, params = [], []
        if status is not None:
            assignments.append("status=?")
            params.append(status)
        if steps is not None:
            assignments.append("steps_json=?")
            params.append(json.dumps(steps))
        if final_text is not None:
            assignments.append("final_text=?")
            params.append(final_text)
        if error_detail is not None:
            assignments.append("error_detail=?")
            params.append(error_detail)
        if capture_ids is not None:
            assignments.append("capture_ids=?")
            params.append(json.dumps(capture_ids))
        if finished:
            assignments.append("finished_at=?")
            params.append(_now())
        if not assignments:
            return
        with self._lock:
            self._conn.execute(
                f"UPDATE ussd_runs SET {', '.join(assignments)} WHERE id=?",
                (*params, run_id),
            )
            self._conn.commit()

    def list_ussd_runs(
        self, instance_id: str | None = None, limit: int = 20
    ) -> list[dict[str, Any]]:
        where = "WHERE instance_id=?" if instance_id else ""
        params = [instance_id] if instance_id else []
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM ussd_runs {where} ORDER BY started_at DESC LIMIT ?",
                (*params, limit),
            ).fetchall()
        return [dict(r) for r in rows]

    # -- STK runs -------------------------------------------------------------------
    def create_stk_run(
        self, instance_id: str, script: list[dict[str, Any]], source: str = "api"
    ) -> int:
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO stk_runs "
                "(instance_id, script_json, status, source, started_at) "
                "VALUES (?, ?, 'pending', ?, ?)",
                (instance_id, json.dumps(script), source, _now()),
            )
            self._conn.commit()
            return int(cur.lastrowid)

    def finish_stk_run(
        self, run_id: int, status: str, error_detail: str | None = None
    ) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE stk_runs SET status=?, error_detail=?, finished_at=? "
                "WHERE id=?",
                (status, error_detail, _now(), run_id),
            )
            self._conn.commit()

    def add_stk_step(
        self,
        run_id: int,
        seq: int,
        cmd_type: int | None,
        cmd_type_name: str | None,
        cmd_index: int | None,
        text: str | None,
        items: list[str] | None,
        response_sent: dict[str, Any] | None,
        capture: RawCapture | None,
        instance_id: str,
    ) -> int:
        cap_id = (
            self.store_capture(instance_id, capture) if capture is not None else None
        )
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT OR REPLACE INTO stk_steps
                    (run_id, seq, cmd_type, cmd_type_name, cmd_index, text,
                     items_json, response_sent_json, raw_capture_id, ts)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id, seq, cmd_type, cmd_type_name, cmd_index, text,
                    json.dumps(items) if items is not None else None,
                    json.dumps(response_sent) if response_sent is not None else None,
                    cap_id, _now(),
                ),
            )
            self._conn.commit()
            return int(cur.lastrowid)

    def get_stk_run(self, run_id: int) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM stk_runs WHERE id=?", (run_id,)
            ).fetchone()
            if not row:
                return None
            steps = self._conn.execute(
                "SELECT * FROM stk_steps WHERE run_id=? ORDER BY seq ASC", (run_id,)
            ).fetchall()
        run = dict(row)
        run["steps"] = [dict(s) for s in steps]
        return run

    def list_stk_runs(
        self, instance_id: str | None = None, limit: int = 20
    ) -> list[dict[str, Any]]:
        where = "WHERE instance_id=?" if instance_id else ""
        params = [instance_id] if instance_id else []
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM stk_runs {where} ORDER BY started_at DESC LIMIT ?",
                (*params, limit),
            ).fetchall()
        return [dict(r) for r in rows]

    # -- stateful STK sessions --------------------------------------------------
    # The live session state (depth, page, current items+values, back-stack,
    # pending prompt) is held by the owning poller and snapshotted into
    # state_json on every step for audit/UI resume. The modem-side proactive
    # session itself is volatile; after a poller restart the snapshot is only
    # a record (recovery = start a fresh session), never a live resume.

    def create_stk_session(self, instance_id: str) -> int:
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO stk_sessions "
                "(instance_id, status, state_json, started_at, updated_at) "
                "VALUES (?, 'active', '{}', ?, ?)",
                (instance_id, _now(), _now()),
            )
            self._conn.commit()
            return int(cur.lastrowid)

    def update_stk_session(
        self,
        session_id: int,
        *,
        status: str | None = None,
        state: dict[str, Any] | None = None,
        error_detail: str | None = None,
        finished: bool = False,
    ) -> None:
        parts: list[str] = ["updated_at=?"]
        params: list[Any] = [_now()]
        if status is not None:
            parts.append("status=?")
            params.append(status)
        if state is not None:
            parts.append("state_json=?")
            params.append(json.dumps(state))
        if error_detail is not None:
            parts.append("error_detail=?")
            params.append(error_detail)
        if finished:
            parts.append("finished_at=COALESCE(finished_at, ?)")
            params.append(_now())
        params.append(session_id)
        with self._lock:
            self._conn.execute(
                f"UPDATE stk_sessions SET {', '.join(parts)} WHERE id=?", params
            )
            self._conn.commit()

    def get_stk_session(self, session_id: int) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM stk_sessions WHERE id=?", (session_id,)
            ).fetchone()
        return dict(row) if row else None

    def latest_stk_session(self, instance_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM stk_sessions WHERE instance_id=? "
                "ORDER BY id DESC LIMIT 1",
                (instance_id,),
            ).fetchone()
        return dict(row) if row else None

    def active_stk_sessions(self, instance_id: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM stk_sessions WHERE instance_id=? AND status='active' "
                "ORDER BY id ASC",
                (instance_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    # -- counters for metrics ---------------------------------------------------------
    def count_rows(self, table: str, instance_id: str | None = None) -> int:
        allowed = {
            "messages", "ussd_runs", "stk_runs", "signal_samples",
            "raw_captures", "audit_events",
        }
        if table not in allowed:
            raise ValueError(f"table {table!r} not countable")
        with self._lock:
            if instance_id:
                row = self._conn.execute(
                    f"SELECT COUNT(*) AS n FROM {table} WHERE instance_id=?",
                    (instance_id,),
                ).fetchone()
            else:
                row = self._conn.execute(
                    f"SELECT COUNT(*) AS n FROM {table}"
                ).fetchone()
        return int(row["n"])

    def mark_conversation_read(
        self, instance_id: str, phone: str, up_to_message_id: int | None = None
    ) -> int:
        """Set the our-UI read overlay for a conversation.

        Effective read = user_read_at IS NOT NULL OR read=1 (modem flag).
        Sync upserts refresh the modem flag but never clear user_read_at,
        and the overlay survives the modem copy being deleted.

        ``up_to_message_id`` bounds the mark to rows with ``id`` <= it, so a
        message that arrived after the thread was opened stays unread until
        the conversation is re-opened.
        """
        with self._lock:
            cur = self._conn.execute(
                "UPDATE messages SET user_read_at=? "
                "WHERE instance_id=? AND phone=? AND user_read_at IS NULL "
                "AND (? IS NULL OR id <= ?)",
                (_now(), instance_id, phone, up_to_message_id, up_to_message_id),
            )
            self._conn.commit()
            return int(cur.rowcount)

    def conversations_unread_total(
        self,
        instance_id: str | None = None,
        q: str | None = None,
        phone: str | None = None,
    ) -> int:
        """Effective unread total across conversations (sum of the badges)."""
        where, params = self._conversation_where(instance_id, q, phone)
        with self._lock:
            row = self._conn.execute(
                "SELECT COALESCE(SUM(CASE WHEN read=0 AND user_read_at IS NULL "
                "THEN 1 ELSE 0 END), 0) AS n "
                f"FROM messages {where}",
                params,
            ).fetchone()
        return int(row["n"])

    def unread_inbox_count(self, instance_id: str) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS n FROM messages WHERE instance_id=? "
                "AND box='inbox' AND read=0 AND user_read_at IS NULL AND present_on_modem=1",
                (instance_id,),
            ).fetchone()
        return int(row["n"])

    def inbox_on_modem_count(self, instance_id: str) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS n FROM messages WHERE instance_id=? "
                "AND box='inbox' AND present_on_modem=1",
                (instance_id,),
            ).fetchone()
        return int(row["n"])

    def ussd_status_counts(self, instance_id: str) -> dict[str, int]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT status, COUNT(*) AS n FROM ussd_runs "
                "WHERE instance_id=? GROUP BY status",
                (instance_id,),
            ).fetchall()
        return {r["status"]: int(r["n"]) for r in rows}

    def stk_status_counts(self, instance_id: str) -> dict[str, int]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT status, COUNT(*) AS n FROM stk_runs "
                "WHERE instance_id=? GROUP BY status",
                (instance_id,),
            ).fetchall()
        return {r["status"]: int(r["n"]) for r in rows}

    def webhook_audit_totals(self) -> tuple[int, int, int]:
        """(firing seen, sends queued, resolved skipped) from webhook audits."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT detail FROM audit_events WHERE action='alertmanager_webhook'"
            ).fetchall()
        firing = queued = resolved = 0
        for row in rows:
            try:
                detail = json.loads(row["detail"] or "{}")
            except (TypeError, ValueError):
                continue
            firing += int(detail.get("firing") or 0)
            queued += int(detail.get("queued") or 0)
            resolved += int(detail.get("resolved_skipped") or 0)
        return firing, queued, resolved

    def backup_to(self, target: str | Path) -> None:
        """Consistent snapshot via VACUUM INTO (never copy a live DB file)."""
        target = Path(target)
        target.parent.mkdir(parents=True, exist_ok=True)
        escaped = str(target).replace("'", "''")
        with self._lock:
            self._conn.execute(f"VACUUM INTO '{escaped}'")
            self._conn.commit()
