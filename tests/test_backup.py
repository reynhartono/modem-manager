"""Backup snapshot / verify / restore-drill tests (Phase 2)."""

from __future__ import annotations

import pytest

from modem_manager.adapters.base import Message
from modem_manager.backup import (
    create_snapshot,
    restore_snapshot,
    run_drill,
    verify_snapshot,
)
from modem_manager.store import Store


def seed(db_path) -> None:
    store = Store(db_path)
    store.upsert_message(
        "modem-1",
        Message(
            modem_index="1", box="inbox", phone="+15550001001",
            content="seeded", modem_date_raw="2026-07-19 01:00:00",
            modem_date_epoch=None, read=False,
        ),
    )
    store.close()


def test_create_and_verify_snapshot(tmp_path) -> None:
    db = tmp_path / "live.db"
    seed(db)
    manifest = create_snapshot(db, tmp_path / "backups")
    assert manifest["integrity"] == "ok"
    assert manifest["counts"]["messages"] == 1
    verified = verify_snapshot(manifest["path"])
    assert verified["manifest_sha256_match"] is True
    assert verified["manifest_counts_match"] is True


def test_restore_refuses_overwrite(tmp_path) -> None:
    db = tmp_path / "live.db"
    seed(db)
    manifest = create_snapshot(db, tmp_path / "backups")
    target = tmp_path / "restored.db"
    restored = restore_snapshot(manifest["path"], target)
    assert restored["counts_match"] is True
    with pytest.raises(FileExistsError):
        restore_snapshot(manifest["path"], target)
    forced = restore_snapshot(manifest["path"], target, force=True)
    assert forced["integrity"] == "ok"


def test_drill_end_to_end(tmp_path) -> None:
    db = tmp_path / "live.db"
    seed(db)
    result = run_drill(db, tmp_path / "backups", tmp_path / "scratch")
    assert result["manifest_sha256_match"] is True
    assert result["restore_counts_match"] is True
    assert result["counts"]["messages"] == 1
