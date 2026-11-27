"""Lock-serialized SQLite snapshot for agentlogs.db.

A bare `sqlite3 "$DB" ".backup '$out'"` does not acquire `AGENTLOGS_LOCK`: when
the launchd indexer commits mid-backup (every ~60s under WatchPaths), SQLite's
online backup API detects the source change counter increment and restarts the
copy from page 1, livelocking on a ~10 GB DB. In addition, `.backup` copies
WAL header bytes verbatim so subsequent read/integrity checks on the snapshot
create stray `.db-shm`/`.db-wal` sidecars next to the archive.

`snapshot_db` holds `AGENTLOGS_LOCK` across `src.backup(dst, pages=-1)` so no
writer restarts the cursor, writes directly with `journal_mode=OFF` /
`synchronous=OFF` for sequential SSD speed, and flips the finished snapshot to
`journal_mode=DELETE` so it is a standalone single-file archive.
"""

from __future__ import annotations

import contextlib
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from .locks import IndexerLockBusy, indexer_lock
from .paths import AGENTLOGS_LOCK


@dataclass(frozen=True)
class SnapshotResult:
    src_path: Path
    dst_path: Path
    bytes_written: int
    elapsed_s: float
    verified: bool = False
    verify_elapsed_s: float = 0.0


def _unlink_db_and_sidecars(path: Path) -> None:
    for suffix in ("", "-journal", "-wal", "-shm"):
        Path(f"{path}{suffix}").unlink(missing_ok=True)


def verify_sqlite_integrity(db_path: Path, *, cache_kb: int = 524_288) -> float:
    """Run PRAGMA integrity_check on `db_path` with a large RAM cache; raise if not ok."""
    t0 = time.monotonic()
    con = sqlite3.connect(str(db_path))
    try:
        con.execute(f"PRAGMA cache_size = -{int(cache_kb)}")
        con.execute("PRAGMA temp_store = MEMORY")
        row = con.execute("PRAGMA integrity_check").fetchone()
        ok = row[0] if row else None
    finally:
        con.close()
    if ok != "ok":
        raise RuntimeError(f"integrity_check failed on {db_path}: {ok}")
    return time.monotonic() - t0


def snapshot_db(
    src_path: Path,
    dst_path: Path,
    *,
    lock_path: Path | None = None,
    timeout_s: float = 1800.0,
    no_lock: bool = False,
    pages: int = -1,
    progress: Callable[[int, int, int], object] | None = None,
    verify: bool = False,
    verify_cache_kb: int = 524_288,
) -> SnapshotResult:
    """Copy `src_path` to `dst_path` under the single-writer indexer lock."""
    src_path = Path(src_path)
    dst_path = Path(dst_path)
    resolved_lock = AGENTLOGS_LOCK if lock_path is None else Path(lock_path)
    if not src_path.exists():
        raise FileNotFoundError(f"source database not found: {src_path}")

    lock_cm = (
        contextlib.nullcontext()
        if no_lock
        else indexer_lock(resolved_lock, timeout_s=timeout_s)
    )

    with lock_cm:
        t0 = time.monotonic()
        dst_path.parent.mkdir(parents=True, exist_ok=True)
        _unlink_db_and_sidecars(dst_path)
        src: sqlite3.Connection | None = None
        dst: sqlite3.Connection | None = None
        try:
            src = sqlite3.connect(str(src_path), timeout=60.0)
            src.execute("PRAGMA query_only=ON")
            dst = sqlite3.connect(str(dst_path))
            dst.execute("PRAGMA journal_mode=OFF")
            dst.execute("PRAGMA synchronous=OFF")
            src.backup(dst, pages=pages, progress=progress)
            # Strip inherited WAL mode bytes so integrity_check and readers do
            # not leave stray -shm/-wal sidecars alongside the archive.
            dst.execute("PRAGMA journal_mode=DELETE")
            dst.close()
            dst = None
            src.close()
            src = None
        except Exception:
            if dst is not None:
                try:
                    dst.close()
                except Exception:
                    pass
            if src is not None:
                try:
                    src.close()
                except Exception:
                    pass
            _unlink_db_and_sidecars(dst_path)
            raise

        elapsed_s = time.monotonic() - t0
        bytes_written = dst_path.stat().st_size

    # Verify AFTER releasing indexer_lock so live indexers aren't blocked.
    verify_elapsed_s = 0.0
    if verify:
        try:
            verify_elapsed_s = verify_sqlite_integrity(
                dst_path, cache_kb=verify_cache_kb
            )
        except Exception:
            _unlink_db_and_sidecars(dst_path)
            raise

    return SnapshotResult(
        src_path=src_path,
        dst_path=dst_path,
        bytes_written=bytes_written,
        elapsed_s=elapsed_s,
        verified=verify,
        verify_elapsed_s=verify_elapsed_s,
    )


__all__ = [
    "IndexerLockBusy",
    "SnapshotResult",
    "snapshot_db",
    "verify_sqlite_integrity",
]
