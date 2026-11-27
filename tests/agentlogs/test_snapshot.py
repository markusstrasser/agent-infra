"""Regression tests for lock-serialized agentlogs.db snapshots."""

from __future__ import annotations

import fcntl
import os
import sqlite3
from pathlib import Path

import pytest

from agentlogs import snapshot as snap
from agentlogs.cli import main as cli_main
from agentlogs.locks import IndexerLockBusy, indexer_lock


def _make_wal_db(path: Path) -> sqlite3.Connection:
    con = sqlite3.connect(path)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, val TEXT)")
    con.execute("INSERT INTO items (val) VALUES ('checkpointed')")
    con.commit()
    return con


def test_snapshot_captures_uncheckpointed_wal_and_leaves_no_sidecars(tmp_path: Path):
    src = tmp_path / "live.db"
    dst = tmp_path / "archive" / "snap.db"
    writer = _make_wal_db(src)
    # Hold a WAL read snapshot open so the next write stays uncheckpointed in -wal.
    reader = sqlite3.connect(src)
    reader.execute("BEGIN")
    assert reader.execute("SELECT val FROM items").fetchall() == [("checkpointed",)]
    writer.execute("INSERT INTO items (val) VALUES ('in_wal')")
    writer.commit()

    rc = cli_main(["--db", str(src), "snapshot", str(dst), "--no-lock"])
    reader.close()
    writer.close()

    assert rc == 0
    assert dst.exists()

    con = sqlite3.connect(dst)
    assert con.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert con.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
    assert con.execute("SELECT val FROM items ORDER BY id").fetchall() == [
        ("checkpointed",),
        ("in_wal",),
    ]
    con.close()

    # Neither snapshot creation nor subsequent integrity_check may leave WAL sidecars.
    created = sorted(p.name for p in dst.parent.iterdir())
    assert created == ["snap.db"]


def test_snapshot_refuses_when_indexer_lock_is_held(tmp_path: Path, monkeypatch, capsys):
    src = tmp_path / "live.db"
    dst = tmp_path / "snap.db"
    lock_file = tmp_path / "live.db.indexlock"
    _make_wal_db(src).close()

    monkeypatch.setattr(snap, "AGENTLOGS_LOCK", lock_file)
    # Hold the exclusive flock in a separate open file descriptor (same as a running indexer).
    fd = os.open(str(lock_file), os.O_RDWR | os.O_CREAT, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        rc = cli_main(
            ["--db", str(src), "snapshot", str(dst), "--wait-seconds", "0.1"]
        )
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)

    assert rc == 3
    assert "NOT snapshotted" in capsys.readouterr().err
    assert not dst.exists()


def test_snapshot_holds_indexer_lock_during_backup(tmp_path: Path):
    src = tmp_path / "live.db"
    dst = tmp_path / "snap.db"
    lock_file = tmp_path / "live.db.indexlock"
    con = _make_wal_db(src)
    con.executemany("INSERT INTO items (val) VALUES (?)", [(f"row-{i}",) for i in range(200)])
    con.commit()
    con.close()

    checked = []

    def _on_progress(_status: int, _remaining: int, _total: int) -> None:
        # While backup is mid-copy, a concurrent indexer must see the lock busy.
        with pytest.raises(IndexerLockBusy):
            with indexer_lock(lock_file, timeout_s=0.0):
                pass
        checked.append(True)

    res = snap.snapshot_db(src, dst, lock_path=lock_file, pages=1, progress=_on_progress)
    assert checked, "progress callback never fired"
    assert res.bytes_written > 0

    # Lock is released once snapshot returns.
    with indexer_lock(lock_file, timeout_s=0.0):
        pass


def test_snapshot_verify_passes_and_deletes_corrupt_target(tmp_path: Path, monkeypatch):
    src = tmp_path / "live.db"
    dst = tmp_path / "snap.db"
    _make_wal_db(src).close()

    rc = cli_main(["--db", str(src), "snapshot", str(dst), "--no-lock", "--verify"])
    assert rc == 0
    assert dst.exists()

    # Positive control: failed integrity_check raises AND removes the corrupt snapshot.
    def _fail_verify(db_path: Path, *, cache_kb: int = 524_288) -> float:
        raise RuntimeError(f"integrity_check failed on {db_path}: corrupt")

    monkeypatch.setattr(snap, "verify_sqlite_integrity", _fail_verify)
    bad_dst = tmp_path / "bad_snap.db"
    with pytest.raises(RuntimeError, match="integrity_check failed"):
        snap.snapshot_db(src, bad_dst, no_lock=True, verify=True)
    assert not bad_dst.exists()

