"""Backup snapshots + restore drill (docs/06, docs/07-backup-and-ops.md).

Snapshots are consistent VACUUM INTO copies (never live file copies)
with a JSON manifest sidecar (sha256, size, integrity, row counts).
Restore drills copy a snapshot to a scratch target and compare counts.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .store import Store

COUNT_TABLES = ("messages", "raw_captures", "signal_samples", "ussd_runs", "stk_runs")


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _inspect(path: Path) -> dict[str, Any]:
    uri = f"file:{path}?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    try:
        integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
        counts = {}
        for table in COUNT_TABLES:
            try:
                counts[table] = int(
                    conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                )
            except sqlite3.Error:
                counts[table] = None
        return {"integrity": integrity, "counts": counts}
    finally:
        conn.close()


def create_snapshot(
    db_path: str | Path,
    backup_dir: str | Path,
    retention_days: int = 30,
    now: int | None = None,
) -> dict[str, Any]:
    backup_dir = Path(backup_dir)
    backup_dir.mkdir(parents=True, exist_ok=True)
    now = now or int(time.time())
    stamp = datetime.fromtimestamp(now, tz=timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    target = backup_dir / f"modem_manager-{stamp}.db"
    suffix = 1
    while target.exists():
        suffix += 1
        target = backup_dir / f"modem_manager-{stamp}-{suffix}.db"
    store = Store(db_path)
    try:
        store.backup_to(target)
    finally:
        store.close()
    inspected = _inspect(target)
    manifest = {
        "file": target.name,
        "created_at": datetime.fromtimestamp(now, tz=timezone.utc).isoformat(),
        "size_bytes": target.stat().st_size,
        "sha256": _sha256(target),
        "integrity": inspected["integrity"],
        "counts": inspected["counts"],
    }
    sidecar = target.with_suffix(".manifest.json")
    sidecar.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    pruned = _prune_old(backup_dir, retention_days, now)
    manifest["pruned"] = pruned
    manifest["path"] = str(target)
    return manifest


def _prune_old(backup_dir: Path, retention_days: int, now: int) -> list[str]:
    cutoff = now - retention_days * 86400
    pruned: list[str] = []
    for db_file in sorted(backup_dir.glob("modem_manager-*.db")):
        if int(db_file.stat().st_mtime) < cutoff:
            db_file.unlink()
            sidecar = db_file.with_suffix(".manifest.json")
            if sidecar.exists():
                sidecar.unlink()
            pruned.append(db_file.name)
    return pruned


def verify_snapshot(path: str | Path) -> dict[str, Any]:
    path = Path(path)
    inspected = _inspect(path)
    result: dict[str, Any] = {
        "file": path.name,
        "integrity": inspected["integrity"],
        "counts": inspected["counts"],
        "sha256": _sha256(path),
        "size_bytes": path.stat().st_size,
    }
    sidecar = path.with_suffix(".manifest.json")
    if sidecar.is_file():
        manifest = json.loads(sidecar.read_text(encoding="utf-8"))
        result["manifest_sha256_match"] = manifest.get("sha256") == result["sha256"]
        result["manifest_counts_match"] = manifest.get("counts") == inspected["counts"]
    return result


def restore_snapshot(
    snapshot_path: str | Path, target_path: str | Path, force: bool = False
) -> dict[str, Any]:
    snapshot_path = Path(snapshot_path)
    target_path = Path(target_path)
    if target_path.exists() and not force:
        raise FileExistsError(f"target exists (use --force): {target_path}")
    target_path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(snapshot_path, target_path)
    before = _inspect(snapshot_path)
    after = _inspect(target_path)
    return {
        "restored_to": str(target_path),
        "integrity": after["integrity"],
        "counts": after["counts"],
        "counts_match": before["counts"] == after["counts"],
    }


def run_drill(db_path: str | Path, backup_dir: str | Path, scratch_dir: str | Path) -> dict[str, Any]:
    manifest = create_snapshot(db_path, backup_dir)
    scratch = Path(scratch_dir)
    scratch.mkdir(parents=True, exist_ok=True)
    target = scratch / "restore-drill.db"
    if target.exists():
        target.unlink()
    restored = restore_snapshot(manifest["path"], target)
    verified = verify_snapshot(manifest["path"])
    return {
        "snapshot": manifest["file"],
        "snapshot_sha256_16": manifest["sha256"][:16],
        "integrity": verified["integrity"],
        "manifest_sha256_match": verified.get("manifest_sha256_match"),
        "restore_counts_match": restored["counts_match"],
        "counts": restored["counts"],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="modem-manager backup tools")
    sub = parser.add_subparsers(dest="command", required=True)
    p_create = sub.add_parser("create")
    p_create.add_argument("--db", required=True)
    p_create.add_argument("--backup-dir", required=True)
    p_create.add_argument("--retention-days", type=int, default=30)
    p_verify = sub.add_parser("verify")
    p_verify.add_argument("snapshot")
    p_restore = sub.add_parser("restore")
    p_restore.add_argument("snapshot")
    p_restore.add_argument("target")
    p_restore.add_argument("--force", action="store_true")
    p_drill = sub.add_parser("drill")
    p_drill.add_argument("--db", required=True)
    p_drill.add_argument("--backup-dir", required=True)
    p_drill.add_argument("--scratch", required=True)
    args = parser.parse_args(argv)

    if args.command == "create":
        result = create_snapshot(args.db, args.backup_dir, args.retention_days)
    elif args.command == "verify":
        result = verify_snapshot(args.snapshot)
    elif args.command == "restore":
        result = restore_snapshot(args.snapshot, args.target, force=args.force)
    else:
        result = run_drill(args.db, args.backup_dir, args.scratch)
    print(json.dumps(result, indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
